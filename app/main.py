"""HTTP surface of the diorama lamp-panel maintenance service."""

from __future__ import annotations

import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .db import Database
from .models import BrokenPanelsIn, DioramaCreate, ReportIn
from .service import DioramaService, ServiceError

DB_PATH = os.environ.get("DIORAMA_DB", "data/diorama.db")


def create_app(db_path: str | None = None) -> FastAPI:
    app = FastAPI(
        title="微缩景观灯片检修接口",
        description=(
            "登记景观的灯片、罩件与无环遮挡关系，登记待换灯片，逐步下发"
            "取罩 / 换片 / 装回指令，按指令号幂等报工。"
            "追加坏灯片时会保留已报的实物状态，撤销未做指令并按现状重排。"
        ),
        version="1.0.0",
    )
    service = DioramaService(Database(db_path or DB_PATH))
    app.state.service = service

    @app.exception_handler(ServiceError)
    async def service_error_handler(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code, content={"detail": exc.detail}
        )

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.post(
        "/dioramas", status_code=201, summary="录入景观（灯片、罩件、无环遮挡关系）"
    )
    def create_diorama(payload: DioramaCreate) -> dict:
        return service.create_diorama(payload.model_dump())

    @app.get("/dioramas/{diorama_id}", summary="查看景观当前实物状态与进度")
    def get_diorama(diorama_id: int) -> dict:
        return service.get_diorama(diorama_id)

    @app.post(
        "/dioramas/{diorama_id}/broken-panels",
        summary="登记待换灯片；开工后亦可追加（会撤销未做指令并按现状重排）",
    )
    def register_broken_panels(diorama_id: int, payload: BrokenPanelsIn) -> dict:
        return service.register_broken_panels(diorama_id, payload.panels)

    @app.post(
        "/dioramas/{diorama_id}/replan",
        summary="不追加坏片，仅按当前实物状态撤销未做指令并重排",
    )
    def replan(diorama_id: int) -> dict:
        return service.replan(diorama_id)

    @app.get(
        "/dioramas/{diorama_id}/instructions", summary="全部指令（含已撤销与结果）"
    )
    def list_instructions(diorama_id: int) -> dict:
        return service.list_instructions(diorama_id)

    @app.get("/dioramas/{diorama_id}/next", summary="下一条待做指令")
    def next_instruction(diorama_id: int) -> dict:
        return service.next_instruction(diorama_id)

    @app.post(
        "/dioramas/{diorama_id}/instructions/{seq}/report",
        summary="按指令号报工（重复报工返回原结果；已撤销指令的报工退回）",
    )
    def report(diorama_id: int, seq: int, payload: ReportIn | None = None) -> dict:
        body = payload.model_dump() if payload else {}
        return service.report(diorama_id, seq, body)

    return app


app = create_app()
