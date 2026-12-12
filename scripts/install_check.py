"""Gate: distribution (spec §15). Inspect the wheel, install it into a clean venv, launch it on an empty
data dir, prove the UI and API answer, run backup + check + restore drill with the installed binary.
Usage: uv run python scripts/install_check.py dist/jma-*.whl   (prints JSON; exit 1 on any failure)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


PORT = _free_port()  # never probe a stale server on a fixed port
SECRET = re.compile(rb"sk-[A-Za-z0-9_-]{16,}|OPENROUTER_API_KEY\s*=\s*\S{8,}|Bearer\s+[A-Za-z0-9._-]{20,}")
REQUIRED = ["jma/web/index.html", "jma/migrations/0001_foundation.sql", "jma/migrations/0008_study_tasks.sql", "jma/data/skills.v1.json",
            "jma/data/roles.v1.json", "jma/data/geo.v1.json", "jma/data/starter_boards.json"]


def get(path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def inspect(wheel: Path) -> dict[str, Any]:
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        hits = [n for n in names if SECRET.search(z.read(n))]
    return {"files": len(names), "missing": [r for r in REQUIRED if r not in names],
            "secret_hits": hits,
            "forbidden_files": [n for n in names if n.endswith((".sqlite3", ".env"))],
            "migrations": sorted(n.rsplit("/", 1)[1] for n in names
                                 if n.startswith("jma/migrations/") and n.endswith(".sql"))}


def run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300, check=False)


def launch_and_probe(jma: str, env: dict[str, str], cwd: Path) -> dict[str, Any]:
    proc = subprocess.Popen([jma, "start", "--no-browser", "--port", str(PORT)], env=env, cwd=cwd,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ready: dict[str, Any] = {}
        for _ in range(150):
            if proc.poll() is not None:
                break  # the app died: report not ready instead of probing something else
            try:
                code, body = get("/api/v1/ready")
                if code == 200:
                    ready = json.loads(body)
                    break
            except OSError:
                pass
            time.sleep(0.2)
        page_code, page = get("/")
        diag_code, diag = get("/api/v1/diagnostics")
        res = {"ready": bool(ready.get("ready")), "schema": ready.get("schema_version"),
               "index_html": page_code == 200 and b'id="root"' in page,
               "diagnostics": diag_code == 200, "key_in_diagnostics": bool(SECRET.search(diag))}
    finally:
        proc.send_signal(signal.SIGTERM)  # the process this script started, by its own handle
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    return res


def main() -> int:
    wheel = Path(sys.argv[1]).resolve()
    out: dict[str, Any] = {"wheel": wheel.name, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                           "inspect": inspect(wheel)}
    i = out["inspect"]
    ok = not (i["missing"] or i["secret_hits"] or i["forbidden_files"])
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        env = {k: v for k, v in os.environ.items() if not re.search(r"KEY|TOKEN|SECRET|PASSWORD", k, re.IGNORECASE)}
        env.update(JMA_DATA_DIR=str(tmp / "data"), PATH=f"{tmp / 'venv' / 'bin'}:{os.environ['PATH']}")
        subprocess.run(["uv", "venv", "--python", "3.13", str(tmp / "venv")], check=True,
                       capture_output=True)
        inst = subprocess.run(["uv", "pip", "install", "--python", str(tmp / "venv" / "bin" / "python"),
                               str(wheel)], capture_output=True, text=True, check=False)
        out["install"] = "ok" if inst.returncode == 0 else inst.stderr[-400:]
        if inst.returncode != 0:
            ok = False
        else:
            jma = str(tmp / "venv" / "bin" / "jma")
            out["launch"] = launch_and_probe(jma, env, tmp)
            out["clean_shutdown"] = not (tmp / "data" / "instance.json").exists()
            bk, chk = run([jma, "backup"], env), run([jma, "check"], env)
            backups = sorted((tmp / "data" / "backups").glob("*.sqlite3"))
            drill = run([jma, "restore", str(backups[-1]), "--drill"], env) if backups else None
            out["ops"] = {"backup": bk.returncode == 0, "check": chk.returncode == 0,
                          "restore_drill": drill is not None and drill.returncode == 0,
                          "drill_output": drill.stdout[-300:] if drill else "no backup file"}
            lv = out["launch"]
            ok = (ok and lv["ready"] and lv["index_html"] and lv["diagnostics"]
                  and not lv["key_in_diagnostics"] and out["clean_shutdown"]
                  and out["ops"]["backup"] and out["ops"]["check"] and out["ops"]["restore_drill"])
    out["pass"] = bool(ok)
    print(json.dumps(out, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
