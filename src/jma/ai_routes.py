"""HTTP surface for the AI runtime: settings and allowance, model catalog, questions, enrichment."""
import logging
from collections.abc import Iterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import ai_enrich, ai_gateway, ai_ledger, ai_service, db, study
from .ai_service import Executor
from .config import Settings
from .services import Deps

log = logging.getLogger("jma.ai")


class TaskIn(BaseModel):
    operation_id: int = Field(ge=1, le=2**62)
    action_index: int = Field(default=0, ge=0, le=20)


class TaskPatch(BaseModel):
    status: Literal["todo", "doing", "done"] | None = None
    note: str | None = Field(default=None, max_length=2000)


class SettingsIn(BaseModel):
    revision: int = Field(ge=1)
    enabled: bool | None = None
    daily_limit_micro: int | None = Field(default=None, ge=0, le=1_000_000_000)
    timezone: str | None = Field(default=None, max_length=60)
    model_id: str | None = Field(default=None, max_length=200)


class QuestionIn(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    filters: dict[str, Any] = Field(default_factory=dict)
    snapshot_id: int | None = Field(default=None, ge=1)
    intent: str | None = Field(default=None, max_length=30)
    job_id: int | None = Field(default=None, ge=1)
    compare_snapshot_id: int | None = Field(default=None, ge=1)
    idempotency_key: str = Field(min_length=8, max_length=80)


class ClarifyIn(BaseModel):
    answer: str = Field(min_length=1, max_length=300)


class ResolveIn(BaseModel):
    charged: bool
    actual_micro: int | None = Field(default=None, ge=0, le=1_000_000_000)


class EnrichIn(BaseModel):
    fields: list[str] = Field(min_length=1, max_length=2)
    limit: int = Field(default=10, ge=1, le=ai_enrich.MAX_BATCH)
    snapshot_id: int | None = Field(default=None, ge=1)
    idempotency_key: str = Field(min_length=8, max_length=80)


def make_ai_router(settings: Settings, deps: Deps, executor: Executor, provider: ai_gateway.Provider) -> APIRouter:
    r = APIRouter()

    def conn_dep() -> Iterator[Any]:
        c = db.connect(settings.db_path)
        try:
            yield c
        finally:
            c.close()

    Conn = Annotated[Any, Depends(conn_dep)]

    def accepted(op: dict[str, Any], created: bool) -> JSONResponse:
        if op["status"] in ("queued", "running"):
            executor.submit(op["operation_id"])
        return JSONResponse(op, status_code=202 if created else 200)

    # --- settings, allowance, catalog --------------------------------------------------
    @r.get("/ai/settings")
    def get_settings(c: Conn) -> dict[str, Any]:
        s = ai_ledger.get_settings(c)
        day = ai_ledger.day_for(deps.now(), s["timezone"])
        m = c.execute("SELECT * FROM ai_models WHERE id=?", (s["model_id"],)).fetchone()
        cat = c.execute("SELECT COUNT(*) n, MAX(fetched_at) at FROM ai_models").fetchone()
        return {**s, "model": dict(m) if m else None, "day": day, "allowance": ai_ledger.balance(c, day),
                "unresolved_charges": ai_ledger.unresolved(c), "openrouter": {"key_configured": provider.available()},
                "catalog": {"models": cat["n"], "fetched_at": cat["at"]}, "max_calls_per_question": ai_service.MAX_CALLS}

    @r.put("/ai/settings")
    def put_settings(body: SettingsIn, c: Conn) -> dict[str, Any]:
        changes = body.model_dump(exclude={"revision"}, exclude_unset=True)
        before = ai_ledger.get_settings(c)
        ai_ledger.update_settings(c, body.revision, changes, deps.now())
        log.info("ai settings changed: %s", {k: (before[k], v) for k, v in changes.items()})
        return get_settings(c)

    @r.post("/ai/models/refresh")
    def refresh_models(c: Conn) -> dict[str, Any]:
        n = ai_gateway.store_catalog(c, ai_gateway.fetch_catalog(deps.http), deps.now())
        return {"models": n, "fetched_at": deps.now()}

    @r.get("/ai/models")
    def models(c: Conn, q: str = Query("", max_length=60), limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
        rows = c.execute("""SELECT * FROM ai_models WHERE structured=1 AND prompt_umtok IS NOT NULL
            AND completion_umtok IS NOT NULL AND (id LIKE ? OR name LIKE ?) ORDER BY prompt_umtok, id LIMIT ?""",
                         (f"%{q}%", f"%{q}%", limit)).fetchall()
        return {"items": [dict(x) for x in rows]}

    @r.post("/ai/charges/{rid}/resolve")
    def resolve(rid: int, body: ResolveIn, c: Conn) -> dict[str, Any]:
        ai_service.resolve_charge(c, rid, body.charged, body.actual_micro, deps.now())
        log.info("ai charge %s resolved by user: charged=%s actual=%s", rid, body.charged, body.actual_micro)
        return {"unresolved_charges": ai_ledger.unresolved(c)}

    # --- questions ---------------------------------------------------------------------
    @r.post("/questions", status_code=202)
    def ask(body: QuestionIn, c: Conn) -> JSONResponse:
        return accepted(*ai_service.create_question(c, body.model_dump(), deps.now()))

    @r.get("/questions")
    def list_questions(c: Conn, limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
        rows = c.execute("SELECT id FROM ai_operations WHERE kind='question' ORDER BY id DESC LIMIT ?", (limit,))
        return {"items": [ai_service.get_operation(c, x[0]) for x in rows]}

    @r.get("/questions/{op_id}")
    def get_question(op_id: int, c: Conn) -> dict[str, Any]:
        return ai_service.get_operation(c, op_id, "question")

    @r.post("/questions/{op_id}/clarify", status_code=202)
    def clarify(op_id: int, body: ClarifyIn, c: Conn) -> JSONResponse:
        return accepted(ai_service.clarify(c, op_id, body.answer, deps.now()), True)

    @r.post("/questions/{op_id}/cancel")
    def cancel(op_id: int, c: Conn) -> dict[str, Any]:
        return ai_service.cancel(c, op_id, deps.now())

    @r.post("/questions/{op_id}/resume", status_code=202)
    def resume(op_id: int, c: Conn) -> JSONResponse:
        return accepted(ai_service.resume(c, op_id, deps.now()), True)

    # --- enrichment --------------------------------------------------------------------
    @r.post("/enrichment", status_code=202)
    def enrich(body: EnrichIn, c: Conn) -> JSONResponse:
        return accepted(*ai_enrich.create_enrichment(c, body.model_dump(), deps.now()))

    @r.get("/enrichment/suggestions")
    def suggestions(c: Conn, status: str = Query("proposed", pattern="^(proposed|accepted|rejected)$"),
                    limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
        return {"items": ai_enrich.list_suggestions(c, status, limit)}

    @r.post("/enrichment/suggestions/{sid}/{decision}")
    def decide(sid: int, decision: str, c: Conn) -> dict[str, Any]:
        if decision not in ("accept", "reject"):
            raise ai_service.AiError(404, "not_found", "Unknown decision")
        return ai_enrich.decide(c, sid, decision == "accept", deps.now())

    @r.get("/enrichment/{op_id}")
    def get_enrichment(op_id: int, c: Conn) -> dict[str, Any]:
        return ai_service.get_operation(c, op_id, "enrich")

    @r.post("/enrichment/{op_id}/cancel")
    def cancel_enrichment(op_id: int, c: Conn) -> dict[str, Any]:
        return ai_service.cancel(c, op_id, deps.now())

    @r.post("/study-tasks")
    def save_task(body: TaskIn, c: Conn) -> JSONResponse:
        task, created = study.save(c, body.operation_id, body.action_index, deps.now())
        return JSONResponse(task, status_code=201 if created else 200)

    @r.get("/study-tasks")
    def list_tasks(c: Conn) -> dict[str, Any]:
        return {"items": study.listing(c)}

    @r.patch("/study-tasks/{task_id}")
    def patch_task(task_id: Annotated[int, Path(ge=1, le=2**62)], body: TaskPatch, c: Conn) -> dict[str, Any]:
        return study.update(c, task_id, body.status, body.note, deps.now())

    return r
