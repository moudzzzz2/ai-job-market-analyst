"""Synthetic Lever / Ashby / Greenhouse payloads and one fake server for all three."""
import html
import json
from urllib.parse import parse_qs

import httpx

from jma import services


def lv_job(i, title="AI Engineer", desc="<div>Python is required.</div>", loc="Dubai, UAE", **kw):
    return {"id": f"lv-{i}", "text": title, "hostedUrl": f"https://jobs.lever.co/acme/lv-{i}",
            "createdAt": 1_700_000_000_000 + i, "workplaceType": kw.get("wt", "onsite"),
            "country": kw.get("country", "AE"), "description": desc, "additional": "",
            "lists": kw.get("lists", []), "categories": {"location": loc, "allLocations": [loc], "team": "Eng"}}


def ab_job(i, title="AI Engineer", html_desc="<p>Python is required.</p>", loc="Dubai", **kw):
    return {"id": f"ab-{i}", "title": title, "location": loc, "secondaryLocations": kw.get("sec", []),
            "isListed": kw.get("listed", True), "isRemote": False, "workplaceType": "OnSite",
            "publishedAt": "2026-11-01T10:00:00.000+00:00", "descriptionHtml": html_desc,
            "jobUrl": f"https://jobs.ashbyhq.com/acme/ab-{i}", "department": "Eng", "team": "AI",
            "address": {"postalAddress": {"addressCountry": "United Arab Emirates"}}}


def gh_job(i, title="AI Engineer", body="<p>Python is required.</p>", loc="Dubai, UAE", **kw):
    return {"id": i, "title": title, "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{i}",
            "location": {"name": loc}, "company_name": kw.get("company", "Acme"),
            "first_published": "2026-11-02T11:40:31-05:00", "requisition_id": kw.get("req", f"R{i}"),
            "content": html.escape(body), "offices": []}


class FakeProviders:
    def __init__(self):
        self.gh, self.lever, self.ashby = [], [], []
        self.eu_lever = []
        self.calls = []
        self.lever_page_fail_at = None  # skip value at which to return 500
        self.lever_repeat = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        host = request.url.host
        q = parse_qs(request.url.query.decode())
        if host == "boards-api.greenhouse.io":
            return httpx.Response(200, content=json.dumps(
                {"jobs": self.gh, "meta": {"total": len(self.gh)}}))
        if host in ("api.lever.co", "api.eu.lever.co"):
            src = self.lever if host == "api.lever.co" else self.eu_lever
            skip, limit = int(q["skip"][0]), int(q["limit"][0])
            if self.lever_page_fail_at is not None and skip == self.lever_page_fail_at:
                return httpx.Response(500)
            if self.lever_repeat:
                skip = 0
            return httpx.Response(200, content=json.dumps(src[skip:skip + limit]))
        if host == "api.ashbyhq.com":
            return httpx.Response(200, content=json.dumps({"apiVersion": "1", "jobs": self.ashby}))
        return httpx.Response(404)

    def deps(self, sleeps=None):
        sleeps = sleeps if sleeps is not None else []
        return services.Deps(sleep=sleeps.append,
                             http=lambda: httpx.Client(transport=httpx.MockTransport(self.handler)))
