"""Backup, diagnostics and integrity endpoints. Restore is a CLI action: it needs the app stopped."""
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from . import db, ops
from .config import Settings
from .services import Deps


class BackupIn(BaseModel):
    operation_id: str = Field(min_length=8, max_length=80)


def make_ops_router(settings: Settings, deps: Deps) -> APIRouter:
    r = APIRouter()

    def conn_dep() -> Iterator[Any]:
        c = db.connect(settings.db_path)
        try:
            yield c
        finally:
            c.close()

    Conn = Annotated[Any, Depends(conn_dep)]

    @r.post("/backup", status_code=201)
    def backup(body: BackupIn, c: Conn) -> Any:
        from fastapi.responses import JSONResponse
        m, created = ops.create_backup(c, settings.backup_dir, deps.now(), "manual", body.operation_id)
        m = {k: v for k, v in m.items() if k != "operation_id"}
        return JSONResponse({**m, "path": str(settings.backup_dir / m["file"])}, status_code=201 if created else 200)

    @r.get("/backups")
    def backups() -> dict[str, Any]:
        return {"items": [{k: v for k, v in m.items() if k != "operation_id"} for m in ops.list_backups(settings.backup_dir)],
                "directory": str(settings.backup_dir), "last_restore_drill": ops.last_drill(settings.data_dir)}

    @r.get("/diagnostics")
    def diag(c: Conn, full: bool = False) -> dict[str, Any]:
        return ops.diagnostics(c, settings, deps.now(), deep=full)  # full = the slow, write-locking check, on request only

    @r.post("/diagnostics/export")
    def export(c: Conn) -> dict[str, str]:
        return {"path": str(ops.export_diagnostics(c, settings, deps.now()))}

    @r.post("/maintenance/rebuild-index")
    def rebuild(c: Conn) -> dict[str, Any]:
        return ops.rebuild_fts(c)

    return r
