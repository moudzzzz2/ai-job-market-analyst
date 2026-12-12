"""Slice 4: settings, atomic spend ledger, provider gateway, OpenRouter adapter."""
import threading

import httpx
import pytest
from ai_fixtures import MODEL, NOW, ProviderError, ScriptedProvider, enable_ai, reply
from pydantic import BaseModel

from jma import ai_ledger as ledger
from jma import db
from jma.ai_gateway import (
    Gateway,
    GatewayError,
    OpenRouterProvider,
    ProviderRequest,
    parse_catalog,
    store_catalog,
)


class Out(BaseModel):
    answer: str


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "t.sqlite3"
    c = db.connect(p)
    db.migrate(c, p, tmp_path / "bk")
    c.execute("INSERT INTO ai_operations(kind,idem_key,body_hash,status,request,created_at,updated_at) "
              "VALUES('question','k','h','running','{}',?,?)", (NOW, NOW))
    return c


def gw(conn, provider):
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    return Gateway(lambda: db.connect(path), provider, lambda: NOW)


def call(g, step="s1", max_calls=8):
    return g.call(1, step, "system", {"q": "x"}, Out, max_calls)


def states(conn):
    return [r["state"] for r in conn.execute("SELECT state FROM ai_reservations ORDER BY id")]


def test_ai_is_off_until_limit_and_model_are_set(conn):
    assert ledger.get_settings(conn)["enabled"] is False
    with pytest.raises(ledger.LedgerError, match="limit and a model"):
        ledger.update_settings(conn, 1, {"enabled": True}, NOW)
    with pytest.raises(ledger.LedgerError, match="catalog"):
        ledger.update_settings(conn, 1, {"model_id": "nope/x"}, NOW)
    with pytest.raises(GatewayError) as e:
        call(gw(conn, ScriptedProvider()))
    assert e.value.kind == "ai_disabled" and states(conn) == []


def test_settings_use_revisions_and_validate_timezone(conn):
    enable_ai(conn)
    rev = ledger.get_settings(conn)["revision"]
    with pytest.raises(ledger.LedgerError) as e:
        ledger.update_settings(conn, rev - 1, {"daily_limit_micro": 1}, NOW)
    assert e.value.code == "stale_revision"
    with pytest.raises(ledger.LedgerError, match="timezone"):
        ledger.update_settings(conn, rev, {"timezone": "Mars/Base"}, NOW)


def test_reported_cost_settles_the_reservation(conn):
    enable_ai(conn)
    p = ScriptedProvider({"Out": [reply({"answer": "hi"}, cost=1234)]})
    c = call(gw(conn, p))
    assert c.parsed.answer == "hi" and c.cost_micro == 1234 and c.cost_status == "reported"
    assert states(conn) == ["settled"]
    assert ledger.balance(conn, "2026-12-12") == {"spent": 1234, "held": 0, "unresolved": 0}


def test_missing_cost_falls_back_to_priced_tokens(conn):
    enable_ai(conn)
    c = call(gw(conn, ScriptedProvider({"Out": [reply({"answer": "x"}, cost=None, tin=1000, tout=500)]})))
    assert c.cost_status == "estimated" and c.cost_micro == 2000 + 4000


def test_budget_is_checked_before_dispatch_and_never_overspent(conn):
    enable_ai(conn, limit_micro=500)
    p = ScriptedProvider({"Out": [reply({"answer": "x"})]})
    with pytest.raises(GatewayError) as e:
        call(gw(conn, p))
    assert e.value.kind == "budget_exhausted" and p.requests == []


def test_concurrent_questions_cannot_both_take_the_last_allowance(conn):
    enable_ai(conn, limit_micro=26_000)  # one worst-case call (~24k at the 3,000-token cap) fits, two do not
    p = ScriptedProvider({"Out": [reply({"answer": "x"}, cost=100)] * 4})
    results = []
    g = gw(conn, p)  # built once: the fixture connection is not shared across threads

    def worker(i):
        try:
            g.call(1, f"s{i}", "system", {"q": "x"}, Out, 8)
            results.append("ok")
        except GatewayError as e:
            results.append(e.kind)
        except Exception as e:  # noqa: BLE001
            results.append(repr(e))

    hold = threading.Event()
    p.gate = lambda req: hold.wait(5)  # the winner stays in flight while the others try to reserve
    ts = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    for _ in range(100):
        if len(results) == 3:
            break
        threading.Event().wait(0.05)
    hold.set()
    [t.join() for t in ts]
    assert results.count("ok") == 1 and results.count("budget_exhausted") == 3
    assert len(p.requests) == 1


def test_call_ceiling_counts_every_attempt(conn):
    enable_ai(conn)
    p = ScriptedProvider({"Out": [reply({"answer": "x"}, cost=10)] * 3})
    g = gw(conn, p)
    call(g, "a", 2)
    call(g, "b", 2)
    with pytest.raises(GatewayError) as e:
        call(g, "c", 2)
    assert e.value.kind == "call_limit" and len(p.requests) == 2


@pytest.mark.parametrize("kind", ["auth", "quota", "rate", "unsupported", "connect"])
def test_definite_failures_release_the_hold_and_do_not_count_as_calls(conn, kind):
    enable_ai(conn)
    p = ScriptedProvider({"Out": [ProviderError(kind, "no", True)]})
    with pytest.raises(GatewayError) as e:
        call(gw(conn, p))
    assert e.value.kind == kind and states(conn) == ["unsent"]
    assert ledger.balance(conn, "2026-12-12")["held"] == 0 and ledger.calls_used(conn, 1) == 0


def test_ambiguous_failure_keeps_the_hold_and_blocks_redispatch_until_the_user_decides(conn):
    enable_ai(conn)
    p = ScriptedProvider({"Out": [ProviderError("ambiguous", "lost", False), reply({"answer": "again"})]})
    g = gw(conn, p)
    with pytest.raises(GatewayError) as e:
        call(g)
    assert e.value.kind == "ambiguous" and states(conn) == ["unknown"]
    assert ledger.balance(conn, "2026-12-12")["unresolved"] > 0
    with pytest.raises(GatewayError) as e2:
        call(g)  # same step: not re-issued automatically
    assert e2.value.kind == "needs_decision" and len(p.requests) == 1
    rid = ledger.unresolved(conn)[0]["id"]
    ledger.resolve(conn, rid, charged=False, actual_micro=None, now=NOW)
    assert call(g).parsed.answer == "again" and states(conn) == ["unsent", "settled"]


def test_user_can_record_that_an_uncertain_call_was_charged(conn):
    enable_ai(conn)
    p = ScriptedProvider({"Out": [ProviderError("ambiguous", "lost", False)]})
    with pytest.raises(GatewayError):
        call(gw(conn, p))
    ledger.resolve(conn, ledger.unresolved(conn)[0]["id"], charged=True, actual_micro=777, now=NOW)
    assert ledger.balance(conn, "2026-12-12") == {"spent": 777, "held": 0, "unresolved": 0}


def test_malformed_and_refused_answers_are_still_charged(conn):
    enable_ai(conn)
    p = ScriptedProvider({"Out": [reply("not json", cost=300), reply({"answer": "x"}, cost=300)]})
    p.script["Out"][1].refusal = "no"
    g = gw(conn, p)
    with pytest.raises(GatewayError) as e:
        call(g, "a")
    assert e.value.kind == "malformed" and e.value.call.cost_micro == 300
    with pytest.raises(GatewayError) as e2:
        call(g, "b")
    assert e2.value.kind == "refusal"
    assert ledger.balance(conn, "2026-12-12")["spent"] == 600


@pytest.mark.parametrize("row", [{"prompt_umtok": None}, {"structured": 0}])
def test_unknown_pricing_or_no_structured_output_disables_paid_calls(conn, row):
    enable_ai(conn)
    for k, v in row.items():
        conn.execute(f"UPDATE ai_models SET {k}=? WHERE id=?", (v, MODEL))
    ok, why = gw(conn, ScriptedProvider()).usable()
    assert not ok and why == "unknown_pricing"
    with pytest.raises(GatewayError) as e:
        call(gw(conn, ScriptedProvider()))
    assert e.value.kind == "unknown_pricing" and states(conn) == []


def test_no_key_does_not_touch_the_ledger(conn):
    enable_ai(conn)
    with pytest.raises(GatewayError) as e:
        call(gw(conn, ScriptedProvider(key=False)))
    assert e.value.kind == "no_key" and states(conn) == []


def test_restart_recovery_never_redispatches_a_sent_call(conn):
    enable_ai(conn)
    a = ledger.reserve(conn, 1, "a", MODEL, 100, NOW, 8)
    b = ledger.reserve(conn, 1, "b", MODEL, 100, NOW, 8)
    ledger.mark_dispatched(conn, b["id"], NOW)
    assert ledger.recover(conn, NOW) == 2
    st = {r["id"]: r["state"] for r in conn.execute("SELECT id,state FROM ai_reservations")}
    assert st[a["id"]] == "unsent" and st[b["id"]] == "unknown"


def test_allowance_day_follows_the_configured_timezone(conn):
    assert ledger.day_for("2026-12-12T23:30:00+00:00", "UTC") == "2026-12-12"
    assert ledger.day_for("2026-12-12T23:30:00+00:00", "Asia/Dubai") == "2026-12-13"


def test_catalog_prices_and_capabilities():
    rows = {m["id"]: m for m in parse_catalog({"data": [
        {"id": "a/b", "name": "AB", "pricing": {"prompt": "0.0000025", "completion": "0.00001"},
         "supported_parameters": ["structured_outputs", "tools"], "context_length": 1000},
        {"id": "x/auto", "pricing": {"prompt": "-1", "completion": "-1"}, "supported_parameters": []}]})}
    assert rows["a/b"]["prompt_umtok"] == 2_500_000 and rows["a/b"]["completion_umtok"] == 10_000_000
    assert rows["a/b"]["structured"] == 1 and rows["a/b"]["tools"] == 1
    assert rows["x/auto"]["prompt_umtok"] is None and rows["x/auto"]["structured"] == 0


def test_openrouter_adapter_maps_wire_outcomes_and_never_leaks_the_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-SECRET")
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = request.content.decode()
        return seen["resp"](request)

    def prov(resp):
        seen["resp"] = resp
        return OpenRouterProvider(lambda: httpx.Client(transport=httpx.MockTransport(handler)))

    req = ProviderRequest(MODEL, [{"role": "user", "content": "hi"}], "Out", {"type": "object"}, 100)
    ok = prov(lambda r: httpx.Response(200, json={"id": "gen-1", "choices": [{"message": {"content": "{}"}}],
                                                   "usage": {"prompt_tokens": 5, "completion_tokens": 2, "cost": 0.00042}}))
    res = ok.complete(req)
    assert res.cost_micro == 420 and res.ref == "gen-1" and seen["auth"] == "Bearer sk-or-SECRET"
    assert '"strict": true' in seen["body"] and '"usage": {"include": true}' in seen["body"]
    for status, kind, definite in [(401, "auth", True), (402, "quota", True), (429, "rate", True),
                                   (400, "unsupported", True), (503, "ambiguous", False)]:
        with pytest.raises(ProviderError) as e:
            prov(lambda r, s=status: httpx.Response(s, text="oops")).complete(req)
        assert (e.value.kind, e.value.definite) == (kind, definite)
        assert "SECRET" not in str(e.value)

    def boom(exc):
        def h(r):
            raise exc
        return h
    for exc, kind, definite in [(httpx.ConnectError("x"), "connect", True),
                                (httpx.ReadTimeout("x"), "ambiguous", False)]:
        with pytest.raises(ProviderError) as e:
            prov(boom(exc)).complete(req)
        assert (e.value.kind, e.value.definite) == (kind, definite)
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(ProviderError) as e:
        prov(lambda r: httpx.Response(200)).complete(req)
    assert e.value.kind == "auth"


def test_store_catalog_replaces_rows(conn):
    store_catalog(conn, [{"id": "m/1", "name": "n", "prompt_umtok": 1, "completion_umtok": 2,
                          "context_length": 3, "structured": 1, "tools": 0}], NOW)
    assert conn.execute("SELECT COUNT(*) FROM ai_models").fetchone()[0] == 1


def test_refusal_text_survives_odd_error_shapes() -> None:
    import httpx
    import pytest

    from jma.ai_gateway import OpenRouterProvider, ProviderError
    for body, tail in (({"error": "bad"}, ": bad"), ({"error": {"message": "no \x00 endpoints\n found"}}, ": no endpoints found"),
                       ({"error": {}}, ")")):
        with pytest.raises(ProviderError) as e:
            OpenRouterProvider._parse(httpx.Response(404, json=body))
        assert str(e.value).endswith(tail), str(e.value)
