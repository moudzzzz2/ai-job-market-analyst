"""Slice 6: backup, restore, upgrade safety, index repair, diagnostics."""
import json
import os
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_ai_api import (
    analyst_reply,
    ask,
    big_market,
    planner_reply,
    research_reply,
    review_reply,
    turn_on,
    wait,
)

from jma import cli, db, ops
from jma.app import create_app
from jma.config import Settings

NOW = "2026-12-12T10:00:00+00:00"
BASE = "http://127.0.0.1:8765"


def seeded(c, s, prov):
    """A saved question, a saved task and a market, all through the real routes."""
    conn = db.connect(s.db_path)
    big_market(conn)
    turn_on(c)
    prov.script = {"AnalystOut": [analyst_reply], "ResearchOut": [research_reply], "PlannerOut": [planner_reply],
                   "ReviewOut": [review_reply()]}
    op = wait(c, ask(c, "ops-key-0001").json()["status_url"])
    task = c.post("/api/v1/study-tasks", json={"operation_id": op["operation_id"]}).json()
    conn.close()
    return op, task


def test_backup_is_one_verified_file_with_a_manifest_and_retry_returns_the_same(env):
    c, s, prov = env
    seeded(c, s, prov)
    r = c.post("/api/v1/backup", json={"operation_id": "backup-op-0001"})
    assert r.status_code == 201
    m = r.json()
    again = c.post("/api/v1/backup", json={"operation_id": "backup-op-0001"})
    assert again.status_code == 200 and again.json()["file"] == m["file"]
    assert len(ops.list_backups(s.backup_dir)) == 1
    files = sorted(p.name for p in s.backup_dir.iterdir())
    assert not any(n.endswith((".partial", "-wal", "-shm")) for n in files)
    assert m["counts"]["study_tasks"] == 1 and m["schema_version"] == db.latest_version()
    rep = ops.verify_backup(s.backup_dir / m["file"])
    assert rep["ok"] and all(rep["checks"].values())
    assert "operation_id" not in c.get("/api/v1/backups").json()["items"][0]
    assert TestClient(c.app, base_url=BASE, headers={"origin": BASE}).post("/api/v1/backup", json={"operation_id": "x" * 9}).status_code == 403


def test_backup_taken_while_writing_is_consistent(env):
    c, s, prov = env
    seeded(c, s, prov)
    conn = db.connect(s.db_path)
    stop = threading.Event()

    def writer():
        w = db.connect(s.db_path)
        while not stop.is_set():
            w.execute("INSERT INTO app_events(kind, detail) VALUES('noise','x')")
        w.close()
    t = threading.Thread(target=writer)
    t.start()
    try:
        ms = [ops.create_backup(conn, s.backup_dir, f"2026-12-12T10:00:0{i}+00:00")[0] for i in range(3)]
    finally:
        stop.set()
        t.join()
    assert all(ops.verify_backup(s.backup_dir / m["file"])["ok"] for m in ms)


def test_restore_reproduces_saved_question_task_and_evidence_and_keeps_the_previous_data(env, tmp_path):
    c, s, prov = env
    op, task = seeded(c, s, prov)
    m, _ = ops.create_backup(db.connect(s.db_path), s.backup_dir, NOW)
    conn = db.connect(s.db_path)
    conn.execute("DELETE FROM study_tasks")  # the user later loses their task
    conn.execute("UPDATE ai_operations SET result=NULL")
    conn.close()
    out = ops.restore(s.backup_dir / m["file"], s.data_dir, "2026-12-13T09:00:00+00:00", instance_running=False)
    assert Path(out["previous_dir"]).is_dir() and (Path(out["previous_dir"]) / "jma.sqlite3").exists()
    r = db.connect(s.db_path)
    got = r.execute("SELECT * FROM study_tasks").fetchone()
    assert got["skill"] == task["skill"] and json.loads(got["quotes"]) == task["quotes"]
    saved = json.loads(r.execute("SELECT result FROM ai_operations WHERE id=?", (op["operation_id"],)).fetchone()[0])
    assert saved == op["result"]
    assert ops.check(r)["ok"] and r.execute("SELECT 1 FROM sections_fts WHERE sections_fts MATCH 'rag'").fetchone()
    assert any((s.backup_dir / n).exists() for n in os.listdir(s.backup_dir))  # history carried forward
    assert ops.last_drill(s.data_dir)["kind"] == "restore"
    # reopening the saved answer through a freshly started app gives the same result
    with TestClient(create_app(Settings(data_dir=s.data_dir, worker_enabled=False)), base_url=BASE) as c2:
        assert c2.get(f"/api/v1/questions/{op['operation_id']}").json()["result"] == op["result"]
        assert c2.get("/api/v1/study-tasks").json()["items"][0]["quotes"] == task["quotes"]


def test_a_bad_backup_is_refused_and_the_active_profile_stays_usable(env):
    c, s, prov = env
    seeded(c, s, prov)
    m, _ = ops.create_backup(db.connect(s.db_path), s.backup_dir, NOW)
    bad = s.backup_dir / m["file"]
    with bad.open("r+b") as f:  # flip one byte
        f.seek(5000)
        b = f.read(1)
        f.seek(5000)
        f.write(bytes([b[0] ^ 0xFF]))
    before = db.connect(s.db_path).execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    with pytest.raises(ops.OpsError) as e:
        ops.restore(bad, s.data_dir, NOW, instance_running=False)
    assert e.value.code == "restore_rejected"
    assert db.connect(s.db_path).execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before
    assert not [p for p in s.data_dir.parent.iterdir() if ".restore-" in p.name or ".previous-" in p.name]
    with pytest.raises(ops.OpsError) as e2:
        ops.restore(bad, s.data_dir, NOW, instance_running=True)
    assert e2.value.code == "instance_running"


def test_a_backup_from_a_newer_release_is_rejected(env):
    _c, s, _prov = env
    m, _ = ops.create_backup(db.connect(s.db_path), s.backup_dir, NOW)
    f = s.backup_dir / m["file"]
    x = sqlite3.connect(f)
    x.execute("INSERT INTO schema_migrations VALUES(999,'future','now')")
    x.commit()
    x.close()
    manifest = f.with_name(f.name.replace(".sqlite3", ".manifest.json"))
    mj = json.loads(manifest.read_text())
    mj["sha256"] = ops._sha(f)
    manifest.write_text(json.dumps(mj))
    rep = ops.verify_backup(f)
    assert not rep["ok"] and any("newer" in p for p in rep["problems"])


def test_an_older_backup_is_upgraded_in_staging_then_switched(tmp_path, monkeypatch):
    full = db._migrations()
    monkeypatch.setattr(db, "_migrations", lambda: [m for m in full if m[0] <= 6])
    old = Settings(data_dir=tmp_path / "d", worker_enabled=False)
    old.ensure_dirs()
    conn = db.connect(old.db_path)
    db.migrate(conn, old.db_path, old.backup_dir)
    m, _ = ops.create_backup(conn, old.backup_dir, NOW)
    conn.close()
    assert m["schema_version"] == 6
    monkeypatch.setattr(db, "_migrations", lambda: full)
    out = ops.restore(old.backup_dir / m["file"], old.data_dir, NOW, instance_running=False)
    assert out["upgraded_through"] == [7, 8] and out["schema_version"] == db.latest_version()


def test_restore_drill_records_the_result_without_touching_active_data(env):
    c, s, prov = env
    seeded(c, s, prov)
    m, _ = ops.create_backup(db.connect(s.db_path), s.backup_dir, NOW)
    r = ops.restore_drill(s.backup_dir / m["file"], s.data_dir, NOW)
    assert r["ok"] and r["counts"]["study_tasks"] == 1
    last = c.get("/api/v1/backups").json()["last_restore_drill"]
    assert last["ok"] and last["kind"] == "drill" and last["at"] == NOW
    assert not list(s.data_dir.glob("jma-drill-*"))


def test_failed_migration_rolls_back_keeps_data_and_the_pre_upgrade_backup(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path / "d", worker_enabled=False)
    s.ensure_dirs()
    conn = db.connect(s.db_path)
    db.migrate(conn, s.db_path, s.backup_dir)
    conn.execute("INSERT INTO app_events(kind, detail) VALUES('keepme','x')")
    before = conn.execute("SELECT COUNT(*) FROM app_events").fetchone()[0]
    ver = db.latest_version()
    bad = (ver + 1, f"{ver + 1:04d}_bad.sql", "CREATE TABLE half_done(x INTEGER); INSERT INTO no_such_table VALUES(1);")
    monkeypatch.setattr(db, "_migrations", lambda: [*db._real(), bad])
    with pytest.raises(sqlite3.Error):
        db.migrate(conn, s.db_path, s.backup_dir)
    assert db.current_version(conn) == ver
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='half_done'").fetchone()
    assert conn.execute("SELECT COUNT(*) FROM app_events").fetchone()[0] == before
    assert list(s.backup_dir.glob("pre-upgrade-*.sqlite3"))


def test_launcher_exits_with_recovery_instructions_on_a_newer_schema_and_on_a_failed_start(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JMA_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setattr(cli, "_hold_lock", lambda p: 999)  # the real lock lives as long as the process
    s = Settings()
    s.ensure_dirs()
    conn = db.connect(s.db_path)
    db.migrate(conn, s.db_path, s.backup_dir)
    m, _ = ops.create_backup(conn, s.backup_dir, NOW)
    conn.execute("INSERT INTO schema_migrations VALUES(999,'future','now')")
    conn.close()
    assert cli.main(["start", "--no-browser", "--port", "18765"]) == 2
    out = capsys.readouterr().out
    assert "newer than this release" in out and "untouched" in out
    conn = db.connect(s.db_path)
    conn.execute("DELETE FROM schema_migrations WHERE version=999")
    conn.close()
    monkeypatch.setattr(db, "integrity_ok", lambda c: (_ for _ in ()).throw(sqlite3.DatabaseError("disk image is malformed")))
    assert cli.main(["start", "--no-browser", "--port", "18766"]) == 3
    out = capsys.readouterr().out
    assert "left as it was" in out and f"jma restore {s.backup_dir / m['file']}" in out


def test_search_index_that_disagrees_with_stored_text_is_rebuilt_at_startup(tmp_path):
    s = Settings(data_dir=tmp_path / "d", worker_enabled=False)
    with TestClient(create_app(s), base_url=BASE):
        big_market(db.connect(s.db_path))
    conn = db.connect(s.db_path)
    conn.execute("INSERT INTO sections_fts(sections_fts) VALUES('delete-all')")  # damage the derived index
    assert not ops.fts_consistent(conn)
    conn.close()
    with TestClient(create_app(s), base_url=BASE):
        pass
    conn = db.connect(s.db_path)
    assert ops.fts_consistent(conn) and conn.execute("SELECT 1 FROM sections_fts WHERE sections_fts MATCH 'rag'").fetchone()
    assert conn.execute("SELECT 1 FROM app_events WHERE kind='index_rebuilt'").fetchone()


def test_disk_full_refuses_before_changing_anything(env, monkeypatch):
    _c, s, _prov = env
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**9, 10**9 - 1, 100))
    with pytest.raises(ops.OpsError) as e:
        ops.create_backup(db.connect(s.db_path), s.backup_dir, NOW)
    assert e.value.code == "disk_full" and not list(s.backup_dir.glob("jma-backup-*"))


def test_diagnostics_and_export_contain_no_keys_or_posting_text(env, monkeypatch):
    c, s, _prov = env
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-SECRETSECRET123")
    conn = db.connect(s.db_path)
    big_market(conn)
    conn.execute("UPDATE sections SET text='ZZUNIQUEPOSTINGTEXT ' || text")
    ops.rebuild_fts(conn)  # the index follows the stored text, as after any real edit
    import logging
    logging.getLogger("jma").handlers.clear()  # one handler per process; start clean for this data dir
    ops.setup_logging(s.log_dir)
    logging.getLogger("jma.test").info("calling with Bearer sk-or-test-SECRETSECRET123 from %s", Path.home())
    for h in logging.getLogger("jma").handlers:
        h.flush()
    d = c.get("/api/v1/diagnostics").json()
    assert d["schema_version"] == db.latest_version() and d["integrity"]["ok"] and d["worker"]["enabled"] is False
    assert d["counts"]["jobs"] == 12 and d["retrieval_ms"] >= 0 and "unresolved_charges" in d
    path = Path(c.post("/api/v1/diagnostics/export").json()["path"])
    text = path.read_text() + (s.log_dir / "jma.log").read_text()
    assert "SECRETSECRET" not in text and "ZZUNIQUEPOSTINGTEXT" not in text and str(Path.home()) not in text
    assert "[redacted]" in text


def test_the_database_has_no_secret_to_back_up(env, monkeypatch):
    c, s, _prov = env
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-SECRETSECRET123")
    turn_on(c)
    _m, _ = ops.create_backup(db.connect(s.db_path), s.backup_dir, NOW)
    for p in s.backup_dir.iterdir():
        assert b"SECRETSECRET" not in p.read_bytes()


def test_refresh_and_dashboard_never_import_the_ops_or_ai_runtime():
    src = Path(__file__).parent.parent / "src" / "jma"
    for name in ("services.py", "worker.py", "analytics.py", "labels.py", "extract.py"):
        assert "import ops" not in (src / name).read_text() and "ops." not in (src / name).read_text().replace("jma.ops", ""), name


def test_backup_with_extra_trigger_or_garbage_is_refused_not_crashed(env):
    _c, s, _prov = env
    m, _ = ops.create_backup(db.connect(s.db_path), s.backup_dir, NOW)
    f = s.backup_dir / m["file"]
    x = sqlite3.connect(f)
    x.execute("CREATE TRIGGER sneaky AFTER INSERT ON app_events BEGIN SELECT 1; END")
    x.commit()
    x.close()
    manifest = f.with_name(f.name.replace(".sqlite3", ".manifest.json"))
    mj = json.loads(manifest.read_text())
    mj["sha256"] = ops._sha(f)
    manifest.write_text(json.dumps(mj))
    rep = ops.verify_backup(f)
    assert not rep["ok"] and rep["checks"]["schema_objects"] is False
    f.write_bytes(b"not a database" * 100)
    assert not ops.verify_backup(f)["ok"]


def test_log_tracebacks_are_redacted(tmp_path):
    import logging
    logging.getLogger("jma").handlers.clear()
    ops.setup_logging(tmp_path / "logs")
    try:
        raise RuntimeError("boom Bearer sk-or-test-SECRETSECRET123")
    except RuntimeError:
        logging.getLogger("jma.t").exception("failed")
    for h in logging.getLogger("jma").handlers:
        h.flush()
    assert "SECRETSECRET" not in (tmp_path / "logs" / "jma.log").read_text()


def test_restore_refuses_when_the_instance_lock_is_held_even_without_instance_json(env, capsys, monkeypatch):
    _c, s, _prov = env
    monkeypatch.setenv("JMA_DATA_DIR", str(s.data_dir))
    m, _ = ops.create_backup(db.connect(s.db_path), s.backup_dir, NOW)
    fd = cli._hold_lock(s.data_dir / "instance.lock")
    try:
        assert cli.main(["restore", str(s.backup_dir / m["file"])]) == 1
    finally:
        os.close(fd)
    assert "running app" in capsys.readouterr().out


def test_missing_backup_file_is_a_refusal_not_a_traceback(env, capsys, monkeypatch):
    _c, s, _prov = env
    monkeypatch.setenv("JMA_DATA_DIR", str(s.data_dir))
    assert cli.main(["restore", str(s.backup_dir / "typo.sqlite3")]) == 1
    assert "refused" in capsys.readouterr().out


def test_status_check_is_light_and_does_not_write(env):
    c, s, _prov = env
    conn = db.connect(s.db_path)
    before = conn.execute("PRAGMA data_version").fetchone()[0]
    assert ops.check(conn, deep=False)["ok"]
    assert conn.execute("PRAGMA data_version").fetchone()[0] == before
    assert c.get("/api/v1/diagnostics").json()["integrity"]["ok"]
    assert c.get("/api/v1/diagnostics?full=true").json()["integrity"]["ok"]
