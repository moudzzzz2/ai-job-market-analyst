"""Thin HTTP handlers over services. Same filter/validation models are used at runtime and in OpenAPI."""

from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Path, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import db, services
from .config import Settings


class BoardIn(BaseModel):
    url: str = Field(min_length=1, max_length=500)
    employer: str | None = Field(default=None, max_length=120)


class TestIn(BaseModel):
    url: str = Field(min_length=1, max_length=500)


class MergeDecisionIn(BaseModel):
    action: str = Field(max_length=20)


class SplitIn(BaseModel):
    source_posting_id: int = Field(ge=0, le=2**62)


class RefreshIn(BaseModel):
    board_ids: list[int] | None = Field(default=None, max_length=200)


class ImportIn(BaseModel):
    employer: str = Field(max_length=200)
    title: str = Field(max_length=300)
    location: str = Field(default="", max_length=200)
    text: str = Field(max_length=200_000)
    url: str = Field(default="", max_length=500)


class ImportConfirmIn(ImportIn):
    operation_id: str = Field(min_length=8, max_length=80)
    preview_hash: str


def make_router(settings: Settings, deps: services.Deps) -> APIRouter:
    r = APIRouter()

    def conn_dep() -> Iterator[Any]:
        c = db.connect(settings.db_path)  # one connection per request: no shared transactions
        try:
            yield c
        finally:
            c.close()

    Conn = Annotated[Any, Depends(conn_dep)]

    @r.get("/boards")
    def boards(c: Conn) -> dict[str, Any]:
        return {"items": services.list_boards(c)}

    @r.post("/boards", status_code=201)
    def add_board(body: BoardIn, c: Conn) -> dict[str, Any]:
        return services.add_board(c, body.url, body.employer, deps.now())

    @r.post("/boards/test")
    def test_board(body: TestIn) -> dict[str, Any]:
        return services.test_connection(body.url, deps)

    @r.get("/merge-candidates")
    def merge_candidates(c: Conn) -> dict[str, Any]:
        return {"items": services.list_merge_candidates(c)}

    @r.post("/merge-candidates/{cand_id}")
    def merge_decision(cand_id: Annotated[int, Path(ge=0, le=2**62)], body: MergeDecisionIn,
                       c: Conn) -> dict[str, Any]:
        return services.decide_merge(c, cand_id, body.action, deps.now())

    @r.post("/jobs/{job_id}/split")
    def split(job_id: Annotated[int, Path(ge=0, le=2**62)], body: SplitIn,
              c: Conn) -> dict[str, Any]:
        return services.split_source(c, job_id, body.source_posting_id, deps.now())

    @r.post("/refresh", status_code=202)
    def refresh(body: RefreshIn, c: Conn,
                idempotency_key: Annotated[str | None, Header()] = None) -> dict[str, Any]:
        out = services.start_refresh(c, body.board_ids, idempotency_key, deps.now())
        rid = out["run_id"]
        return {"operation_id": f"run_{rid}", "run_id": rid, "status_url": f"/api/v1/runs/{rid}",
                "joined_existing": out["joined"]}

    @r.get("/runs/{run_id}")
    def run(run_id: Annotated[int, Path(ge=0, le=2**62)], c: Conn) -> dict[str, Any]:
        return services.get_run(c, run_id)

    @r.post("/imports/preview")
    def import_preview(body: ImportIn, c: Conn) -> dict[str, Any]:
        return services.preview_import(c, body.model_dump())

    @r.post("/imports", status_code=201)
    def import_confirm(body: ImportConfirmIn, c: Conn) -> JSONResponse:
        out = services.confirm_import(c, body.model_dump(), deps.now())
        return JSONResponse(out, status_code=201 if out["created"] else 200)

    @r.get("/jobs")
    def jobs(c: Conn, cursor: Annotated[int | None, Query(ge=0, le=2**62)] = None,
             limit: Annotated[int, Query(ge=1, le=100)] = 25,
             q: Annotated[str | None, Query(max_length=200)] = None,
             board_id: Annotated[int | None, Query(ge=0, le=2**62)] = None,
             skill: Annotated[str | None, Query(max_length=100)] = None) -> dict[str, Any]:
        return services.list_jobs(c, cursor, limit, q, board_id, skill)

    @r.get("/jobs/{job_id}")
    def job(job_id: Annotated[int, Path(ge=0, le=2**62)], c: Conn) -> dict[str, Any]:
        return services.get_job(c, job_id)

    return r
