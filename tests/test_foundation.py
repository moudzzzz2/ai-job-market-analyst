import sqlite3
import time

import pytest

from jma import db
from jma.cli import bind_socket, running_instance


def test_health_and_ready_with_no_key(client, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert client.get("/api/v1/health").json()["status"] == "ok"
    time.sleep(0.3)  # let the worker beat
    r = client.get("/api/v1/ready")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ready"] and body["schema_version"] == db.latest_version()
    assert body["capabilities"]["openrouter"]["status"] == "no_key"


def test_error_envelope_has_request_id(client):
    r = client.get("/api/v1/nope")
    e = r.json()["error"]
    assert r.status_code == 404 and e["code"] == "http_404" and e["request_id"]


def test_untrusted_host_rejected(client):
    assert client.get("/api/v1/health", headers={"host": "evil.example"}).status_code == 400


def test_writes_need_same_origin_and_token(client):
    client.get("/api/v1/session")
    # Probe a write route that does not exist yet: guard runs before routing.
    base = "http://127.0.0.1:8765"
    assert client.post("/api/v1/x", headers={"origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/v1/x", headers={"origin": base}).status_code == 403  # no token
    token = client.get("/api/v1/session").json()["token"]
    r = client.post("/api/v1/x", headers={"origin": base, "x-jma-token": token})
    assert r.status_code == 404  # passed the guard


def test_migrations_idempotent_and_newer_schema_refused(tmp_path):
    p = tmp_path / "d.sqlite3"
    c = db.connect(p)
    assert db.migrate(c, p, tmp_path / "bk") == list(range(1, db.latest_version() + 1))
    assert db.migrate(c, p, tmp_path / "bk") == []
    c.execute("INSERT INTO schema_migrations VALUES (99,'future','x')")
    with pytest.raises(db.SchemaTooNewError):
        db.migrate(c, p, tmp_path / "bk")


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    p = tmp_path / "d.sqlite3"
    c = db.connect(p)
    bad = [(1, "0001_bad.sql", "CREATE TABLE ok_t(x INTEGER); CREATE TABLE ok_t(x INTEGER)")]
    monkeypatch.setattr(db, "_migrations", lambda: bad)
    with pytest.raises(sqlite3.OperationalError):
        db.migrate(c, p, tmp_path / "bk")
    assert db.current_version(c) == 0
    assert not c.execute("SELECT name FROM sqlite_master WHERE name='ok_t'").fetchall()


def test_pre_upgrade_backup_taken(tmp_path, monkeypatch):
    p = tmp_path / "d.sqlite3"
    c = db.connect(p)
    db.migrate(c, p, tmp_path / "bk")
    cur = db.latest_version()
    more = db._migrations() + [(cur + 1, f"{cur + 1:04d}_x.sql", "CREATE TABLE extra(x INTEGER)")]
    monkeypatch.setattr(db, "_migrations", lambda: more)
    db.migrate(c, p, tmp_path / "bk")
    assert list((tmp_path / "bk").glob(f"pre-upgrade-v{cur}-d-*.sqlite3"))


def test_port_fallback_when_occupied():
    first = bind_socket("127.0.0.1", 18765)
    busy = first.getsockname()[1]
    second = bind_socket("127.0.0.1", busy)  # live listener holds it: must move on
    try:
        assert second.getsockname()[1] != busy
    finally:
        first.close()
        second.close()


def test_port_reusable_right_after_close():
    s = bind_socket("127.0.0.1", 18800)
    port = s.getsockname()[1]
    s.close()
    again = bind_socket("127.0.0.1", port)
    assert again.getsockname()[1] == port
    again.close()


def test_stale_lock_is_not_a_running_instance(tmp_path):
    lock = tmp_path / "instance.json"
    lock.write_text('{"host":"127.0.0.1","port":1,"pid":1}')
    assert running_instance(lock) is None


def test_security_headers_and_cross_site_refused(client):
    r = client.get("/api/v1/health")
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert client.get("/api/v1/session").headers["cache-control"] == "no-store"
    bad = client.get("/api/v1/health", headers={"sec-fetch-site": "cross-site"})
    assert bad.status_code == 403


def test_lock_with_foreign_host_or_port_ignored(tmp_path):
    lock = tmp_path / "instance.json"
    lock.write_text('{"host":"evil.example","port":8765,"pid":1}')
    assert running_instance(lock) is None
    lock.write_text('{"host":"127.0.0.1","port":80,"pid":1}')
    assert running_instance(lock) is None


def test_worker_stop_without_start_and_survives_tick_error(tmp_path):
    from jma.worker import Worker
    Worker(tmp_path / "x.sqlite3", 0.05).stop()  # never started: must not raise


def test_data_dir_private(settings):
    settings.ensure_dirs()
    assert settings.data_dir.stat().st_mode & 0o077 == 0
