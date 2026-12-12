"""Gate: user journey + accessibility (spec §15). Drives the INSTALLED RELEASE WHEEL in Chromium.
Run with a Python that has playwright + its Chromium (the machine's python3.14 does):
    /opt/homebrew/opt/python@3.14/bin/python3.14 scripts/browser_suite.py dist/jma-0.1.0-py3-none-any.whl
Checks are labelled live (real app + browser) or fixture (a stored model answer inserted into the DB,
because a real answer costs money). No model is ever called. Prints JSON; exit 1 on any failure.
"""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


PORT = _free_port()  # never probe a stale server on a fixed port
BASE = f"http://127.0.0.1:{PORT}"
ROUTES = [("/", "Setup and sources"), ("/market", "Market overview"), ("/jobs", "Job explorer"),
          ("/ask", "Ask the analyst"), ("/study", "Study list"), ("/settings", "Settings")]
RESULTS: list[dict[str, Any]] = []


def check(name: str, ok: bool, label: str = "live", detail: str = "") -> None:
    RESULTS.append({"check": name, "pass": bool(ok), "label": label, "detail": detail})


def http(method: str, path: str, token: str | None = None, body: Any = None) -> tuple[int, Any]:
    req = urllib.request.Request(BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("X-JMA-Token", token)
        req.add_header("Origin", BASE)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


class App:
    def __init__(self, jma: str, env: dict[str, str]) -> None:
        self.jma, self.env, self.proc = jma, env, None

    def start(self) -> None:
        self.proc = subprocess.Popen([self.jma, "start", "--no-browser", "--port", str(PORT)],
                                     env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(150):
            if self.proc.poll() is not None:
                raise RuntimeError("app exited during start")
            try:
                if http("GET", "/api/v1/ready")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError("app did not become ready")

    def stop(self) -> None:
        if self.proc:  # only the process this suite started
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(timeout=20)
            self.proc = None

    def token(self) -> str:
        return str(http("GET", "/api/v1/session")[1]["token"])


def tab_to(page: Page, text: str, limit: int = 150) -> bool:
    """Reach a control using only the Tab key; match on label, aria-label or visible text."""
    js = """(t) => { const e = document.activeElement; if (!e) return false;
      const names = [e.getAttribute('aria-label'), e.labels && e.labels[0] && e.labels[0].textContent,
                     e.textContent, e.placeholder]; return names.some(n => n && (n.trim() === t || (t === 'Description' && n.trim().startsWith(t)))); }"""
    for _ in range(limit):
        if page.evaluate(js, text):
            return True
        page.keyboard.press("Tab")
    return False


def views(page: Page, tag: str) -> None:
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    for path, h1 in ROUTES:
        page.goto(BASE + path)
        page.wait_for_load_state("networkidle")
        check(f"{tag}: {path} shows its heading", page.get_by_role("heading", name=h1, level=1).count() > 0)
        w = page.evaluate("[document.documentElement.scrollWidth, window.innerWidth]")
        check(f"{tag}: {path} has no sideways scroll", w[0] <= w[1], detail=str(w))
    check(f"{tag}: no console errors across six views", not errors, detail="; ".join(errors[:3]))


def seed(tok: str, n: int = 24) -> None:
    for i in range(n):
        body = {"employer": f"Acme {i % 6:02d}", "title": f"Machine Learning Engineer {i}",
                "location": "Dubai, United Arab Emirates" if i % 4 != 3 else "Berlin, Germany",
                "text": ("About the role:\nBuild and ship machine learning systems with a small team.\n\n"
                         "Requirements:\n- Python is required.\n- Experience with Kubernetes and PyTorch.\n"
                         "- Prior RAG experience is not required.\n\nNice to have:\n- Terraform.\n"
                         "- SQL experience is preferred.\n")}
        _, pv = http("POST", "/api/v1/imports/preview", tok, body)
        s, out = http("POST", "/api/v1/imports", tok, {**body, "operation_id": f"suite-import-{i}",
                                                       "preview_hash": pv["preview_hash"]})
        assert s == 201, (s, out)


def fixture_answer(data: Path, tok: str) -> int:
    """FIXTURE: a stored answer built from real passages, inserted directly. No model was called."""
    _, ev = http("GET", "/api/v1/evidence?terms=Kubernetes&countries=AE", tok)
    p = ev["passages"][0]
    snap = http("GET", "/api/v1/snapshots", tok)[1]["items"][0]["id"]
    quote = p["text"].split("\n")[0][:160]
    pid = f"P{p['passage_id']}"
    res = {"intent": "study_plan", "snapshot_id": snap, "filters": {"countries": ["AE"]},
           "measured_demand": [{"id": "F1", "label": "Postings mentioning Kubernetes", "count": 18, "of": 18,
                                "share_pct": 100.0, "employers": 6, "period": "snapshot", "kind": "skill_share",
                                "job_ids": [p["job_id"]]}],
           "employer_quotes": [{"passage_id": pid, "job_id": p["job_id"], "version_id": p["version_id"],
                                "employer": p["employer"], "quote": quote, "wording": "asked for"}],
           "interpretation": [{"text": "Kubernetes appears in every Gulf posting in this sample.",
                               "fact_ids": ["F1"], "passage_ids": [pid]}],
           "study_actions": [{"skill": "Kubernetes", "exercise": "Deploy a small service to a local cluster.",
                              "completion_test": "The service survives a pod restart.",
                              "label": "Suggested practice (not employer-stated)", "fact_ids": ["F1"],
                              "passage_ids": [pid]}],
           "coverage_note": {"analyzable": 18, "in_scope": 18, "employers": 6}, "limitations": "Fixture answer.",
           "scope_notes": [], "unfinished": [], "agents": [], "calls_used": 0, "cost_micro": 0}
    now = datetime.now(UTC).isoformat(timespec="seconds")
    c = sqlite3.connect(data / "jma.sqlite3")
    cur = c.execute("""INSERT INTO ai_operations(kind,idem_key,body_hash,status,snapshot_id,question,request,
        result,created_at,updated_at) VALUES('question','suite-fixture','x','done',?,?,?,?,?,?)""",
                    (snap, "What should I study for Gulf ML roles?", "{}", json.dumps(res), now, now))
    c.commit()
    op = int(cur.lastrowid or 0)
    c.close()
    return op


def main() -> int:
    wheel = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        subprocess.run(["uv", "venv", "--python", "3.13", str(tmp / "venv")], check=True, capture_output=True)
        subprocess.run(["uv", "pip", "install", "--python", str(tmp / "venv" / "bin" / "python"), str(wheel)],
                       check=True, capture_output=True)
        env = {k: v for k, v in os.environ.items() if not re.search(r"KEY|TOKEN|SECRET|PASSWORD", k, re.IGNORECASE)}
        data = tmp / "data"
        env["JMA_DATA_DIR"] = str(data)
        app = App(str(tmp / "venv" / "bin" / "jma"), env)
        app.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get("JMA_CHROMIUM") or None)
                page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()

                for path, text, name in [("/jobs", "No listings match", "job explorer"),
                                         ("/study", "No saved tasks yet", "study list"),
                                         ("/market", "No tracked postings", "market")]:
                    page.goto(BASE + path); page.wait_for_load_state("networkidle")
                    check(f"empty: {name} says so", page.get_by_text(text).count() > 0)
                page.goto(BASE + "/settings"); page.wait_for_load_state("networkidle")
                body = page.inner_text("main").lower()
                check("no-key: settings mentions the missing key", "key" in body, detail=body[:120])

                views(page, "desktop")

                page.goto(BASE + "/"); page.wait_for_load_state("networkidle")
                page.locator("body").click(position={"x": 5, "y": 5})
                ok = True
                for label, text in [("Employer", "Keyboard Co"), ("Title", "Platform Engineer"),
                                    ("Location", "Doha, Qatar"), ("Source URL (optional)", ""),
                                    ("Description", "Requirements:\n- Python and Docker are required.\n")]:
                    ok = tab_to(page, label) and ok
                    if text:
                        page.keyboard.type(text)
                check("keyboard: reached every import field with Tab", ok)
                ok = tab_to(page, "Preview")
                page.keyboard.press("Enter")
                page.get_by_role("region", name="Import preview").wait_for(timeout=10000)
                ok = tab_to(page, "Confirm import") and ok
                page.keyboard.press("Enter")
                page.get_by_text("Open listing").wait_for(timeout=10000)
                check("keyboard: previewed and confirmed an import without a mouse", ok)

                tok = app.token()
                seed(tok)
                http("POST", "/api/v1/snapshots", tok, {})

                page.goto(BASE + "/market?countries=AE"); page.wait_for_load_state("networkidle")
                page.get_by_role("row").filter(has_text="Kubernetes").first.get_by_role("button").first.click()
                region = page.get_by_role("region", name="Postings behind Kubernetes")
                region.wait_for(timeout=10000)
                region.get_by_role("link").first.wait_for(timeout=10000)
                check("journey: a count opens its postings", region.get_by_role("link").count() > 0)
                region.get_by_role("link").first.click()
                page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="Kubernetes").first.click()
                marks = page.locator("mark.sel")
                check("journey: skill chip highlights its passage in the archived text",
                      marks.count() > 0 and "kubernetes" in marks.first.inner_text().lower())

                op = fixture_answer(data, tok)
                page.goto(f"{BASE}/ask/{op}"); page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="Save to study list").click()
                page.get_by_text("Saved to your study list").wait_for(timeout=10000)
                page.goto(BASE + "/study"); page.wait_for_load_state("networkidle")
                card = page.get_by_role("article", name="Kubernetes")
                card.get_by_text("Evidence kept with this task").click()
                before = card.locator(".quote").first.inner_text()
                card.get_by_role("button", name="In progress").click()
                page.wait_for_timeout(500)
                check("fixture: task saved from a stored answer, quote shown", len(before) > 10, "fixture")
                app.stop(); app.start()
                page.goto(BASE + "/study"); page.wait_for_load_state("networkidle")
                card = page.get_by_role("article", name="Kubernetes")
                card.get_by_text("Evidence kept with this task").click()
                check("restart: same task, same quote, status kept",
                      card.locator(".quote").first.inner_text() == before
                      and card.get_by_role("button", name="In progress").get_attribute("aria-pressed") == "true",
                      "fixture")
                card.get_by_role("link", name="posting").first.click()
                page.get_by_role("heading", name="Archived description").wait_for(timeout=10000)
                check("restart: the task's posting link opens the archived listing",
                      page.get_by_role("heading", name="Archived description").count() > 0)

                page.goto(BASE + "/"); page.wait_for_load_state("networkidle")
                app.stop()
                page.get_by_role("link", name="Study list").click()
                page.wait_for_timeout(1500)
                txt = page.inner_text("body").lower()
                check("offline: an open page says it cannot reach the service",
                      "cannot reach the local service" in txt, detail=txt[-160:])
                app.start()

                narrow = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
                views(narrow, "narrow")
                browser.close()
        finally:
            app.stop()
    failed = [r for r in RESULTS if not r["pass"]]
    print(json.dumps({"date": datetime.now(UTC).isoformat(timespec="seconds"),
                      "passed": len(RESULTS) - len(failed), "failed": len(failed), "checks": RESULTS}, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
