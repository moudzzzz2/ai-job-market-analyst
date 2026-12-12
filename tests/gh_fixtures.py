"""Synthetic Greenhouse-shaped payloads (no real employer text)."""
import html
import json

import httpx

from jma import services


def gh_job(i, title="AI Engineer", body="<p>Python is required.</p>", loc="Dubai, UAE", **kw):
    return {"id": i, "title": title, "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{i}",
            "location": {"name": loc}, "company_name": kw.get("company", "Acme"),
            "first_published": "2026-11-02T11:40:31-05:00", "requisition_id": f"R{i}",
            "content": html.escape(body), "offices": []}


def gh_payload(jobs, total=None):
    return {"jobs": jobs, "meta": {"total": len(jobs) if total is None else total}}


class FakeGH:
    """Mutable fake Greenhouse: set .payload / .status / .headers; counts calls."""

    def __init__(self, payload=None):
        self.payload = payload if payload is not None else gh_payload([])
        self.responses = []  # optional queue of (status, headers, body)
        self.calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        assert request.url.host == "boards-api.greenhouse.io"
        if self.responses:
            status, headers, body = self.responses.pop(0)
            return httpx.Response(status, headers=headers, content=body)
        return httpx.Response(200, content=json.dumps(self.payload))

    def deps(self, sleeps=None):
        sleeps = sleeps if sleeps is not None else []
        return services.Deps(sleep=sleeps.append,
                             http=lambda: httpx.Client(transport=httpx.MockTransport(self.handler)))


def drain(conn, deps):
    n = 0
    while (t := services.claim_next(conn, deps.now())) is not None:
        services.process_task(conn, t, deps)
        n += 1
    return n
