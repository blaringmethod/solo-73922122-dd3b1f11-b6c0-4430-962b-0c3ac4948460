"""HTTP surface of the diorama lamp-panel maintenance service."""

from __future__ import annotations

import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .db import Database
from .models import (
    BrokenPanelsIn,
    DioramaCreate,
    ReportIn,
    SpareAllocationIn,
    SpareClaimIn,
    SparePartIn,
    SpareReassignIn,
    SpareTableIn,
)
from .service import DioramaService, ServiceError

DB_PATH = os.environ.get("DIORAMA_DB", "data/diorama.db")


def create_app(db_path: str | None = None) -> FastAPI:
    app = FastAPI(
        title="微缩景观灯片检修接口（含备件配发）",
        description=(
            "登记景观的灯片、罩件与无环遮挡关系，登记待换灯片，逐步下发"
            "取罩 / 换片 / 装回指令，按指令号幂等报工。追加坏灯片时会保留已报的"
            "实物状态，撤销未做指令并按现状重排。\n\n"
            "备件配发（每个景观至多一份备件表，登记后即启用）：\n"
            "- `POST /dioramas/{id}/spare-table` 批量逐枚登记备件"
            "（唯一编号 + 可替换灯片）；\n"
            "- `POST /dioramas/{id}/spare-allocations` 为一片待换灯片申领，"
            "返回预配备件号，全局按「1:1、已领锁定、旧配对改动最少」重配；\n"
            "- `POST /dioramas/{id}/spare-reassign` 显式调件；\n"
            "- `POST /dioramas/{id}/spare-claims` 凭灯片+备件号领件，"
            "对不上退回并返回当前配对；\n"
            "- 换片报工自动附带该灯片的领件记录，追加坏片重排后仍然认账。"
        ),
        version="1.1.0",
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

    # ------------------------------------------------------------- spare table
    @app.post(
        "/dioramas/{diorama_id}/spare-table",
        status_code=201,
        tags=["备件配发"],
        summary="登记/补登备件表（每景观一份；批量逐枚：唯一编号+可替换灯片）",
    )
    def register_spare_table(diorama_id: int, payload: SpareTableIn) -> dict:
        return service.register_spare_table(diorama_id, payload.model_dump())

    @app.get(
        "/dioramas/{diorama_id}/spare-table",
        tags=["备件配发"],
        summary="查看备件表、当前配对（预配/已领锁定）与领件记录",
    )
    def get_spare_table(diorama_id: int) -> dict:
        return service.get_spare_table(diorama_id)

    @app.post(
        "/dioramas/{diorama_id}/spare-parts",
        status_code=201,
        tags=["备件配发"],
        summary="逐枚登记一枚备件（唯一编号 + 能替换的灯片）",
    )
    def add_spare_part(diorama_id: int, payload: SparePartIn) -> dict:
        return service.add_spare_part(diorama_id, payload.model_dump())

    @app.post(
        "/dioramas/{diorama_id}/spare-allocations",
        tags=["备件配发"],
        summary="申领：为一片待换灯片返回预配的备件号（自动最小改动调件）",
    )
    def allocate_spare(diorama_id: int, payload: SpareAllocationIn) -> dict:
        return service.allocate_spare(diorama_id, payload.model_dump())

    @app.post(
        "/dioramas/{diorama_id}/spare-reassign",
        tags=["备件配发"],
        summary="调件：按入账现状重算最小改动配对；已领走的件锁定不动",
    )
    def reassign_spares(
        diorama_id: int, payload: SpareReassignIn | None = None
    ) -> dict:
        return service.reassign_spares(
            diorama_id, payload.model_dump() if payload else {}
        )

    @app.post(
        "/dioramas/{diorama_id}/spare-claims",
        tags=["备件配发"],
        summary="领件：填灯片+备件号核对；对不上退回并给出当前配对",
    )
    def claim_spare(diorama_id: int, payload: SpareClaimIn) -> dict:
        return service.claim_spare(diorama_id, payload.model_dump())

    @app.get(
        "/dioramas/{diorama_id}/spare-claims",
        tags=["备件配发"],
        summary="查询该景观的全部领件记录",
    )
    def list_spare_claims(diorama_id: int) -> dict:
        return service.list_spare_claims(diorama_id)

    # Compatibility aliases for alternative route naming; hidden from /docs to
    # keep the demo surface focused.  They delegate to the same handlers.
    alias_routes = [
        ("POST", "/dioramas/{diorama_id}/spare-tables", register_spare_table),
        ("GET", "/dioramas/{diorama_id}/spare-tables", get_spare_table),
        ("GET", "/dioramas/{diorama_id}/spare-table-parts", get_spare_table),
        ("GET", "/dioramas/{diorama_id}/spare-parts", get_spare_table),
        ("GET", "/dioramas/{diorama_id}/spare-pairing", get_spare_table),
        ("GET", "/dioramas/{diorama_id}/spare-pairs", get_spare_table),
        ("GET", "/dioramas/{diorama_id}/spare-allocations", get_spare_table),
        ("POST", "/dioramas/{diorama_id}/spare-requests", allocate_spare),
        ("POST", "/dioramas/{diorama_id}/spare-allocation", allocate_spare),
        ("POST", "/dioramas/{diorama_id}/spare-allocate", allocate_spare),
        ("POST", "/dioramas/{diorama_id}/spare-distribute", allocate_spare),
        ("POST", "/dioramas/{diorama_id}/spare-issue", allocate_spare),
        ("POST", "/dioramas/{diorama_id}/spare-assign", allocate_spare),
        ("POST", "/dioramas/{diorama_id}/spare-reassignment", reassign_spares),
        ("POST", "/dioramas/{diorama_id}/spare-reallocate", reassign_spares),
        ("POST", "/dioramas/{diorama_id}/spare-adjust", reassign_spares),
        ("POST", "/dioramas/{diorama_id}/spare-adjustments", reassign_spares),
        ("POST", "/dioramas/{diorama_id}/spare-swap", reassign_spares),
        ("POST", "/dioramas/{diorama_id}/reassign", reassign_spares),
        ("POST", "/dioramas/{diorama_id}/spare-pickups", claim_spare),
        ("POST", "/dioramas/{diorama_id}/spare-claim", claim_spare),
        ("POST", "/dioramas/{diorama_id}/spare-receive", claim_spare),
        ("POST", "/dioramas/{diorama_id}/spare-take", claim_spare),
        ("POST", "/dioramas/{diorama_id}/spare-collect", claim_spare),
        ("GET", "/dioramas/{diorama_id}/spare-pickups", list_spare_claims),
    ]
    for method, path, handler in alias_routes:
        app.add_api_route(
            path,
            handler,
            methods=[method],
            include_in_schema=False,
        )

    return app


app = create_app()
