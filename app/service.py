"""Business rules: registration, replanning, instruction issuing and reporting."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

from .db import Database
from .planner import (
    Graph,
    Panel,
    PlanningError,
    Shade,
    build_plan,
    find_cycle,
)
from .spare import MatchingImpossible, minimum_change_matching

ACTION_LABELS = {
    "remove_shade": "取下罩件",
    "replace_panel": "更换灯片",
    "reinstall_shade": "装回罩件",
}


class ServiceError(Exception):
    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class DioramaService:
    def __init__(self, database: Database) -> None:
        self.db = database

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _rows_to_graph(conn: sqlite3.Connection, diorama_id: int) -> Graph:
        shades = [
            Shade(id=row["id"], name=row["name"], in_place=bool(row["in_place"]))
            for row in conn.execute(
                "SELECT id, name, in_place FROM shades WHERE diorama_id = ?",
                (diorama_id,),
            )
        ]
        panels = [
            Panel(id=row["id"], name=row["name"], status=row["status"])
            for row in conn.execute(
                "SELECT id, name, status FROM panels WHERE diorama_id = ?",
                (diorama_id,),
            )
        ]
        blocks = [
            (row["shade_id"], row["target_type"], row["target_id"])
            for row in conn.execute(
                "SELECT shade_id, target_type, target_id FROM blocks "
                "WHERE diorama_id = ?",
                (diorama_id,),
            )
        ]
        return Graph.build(shades, panels, blocks)

    @staticmethod
    def _instruction_row(conn: sqlite3.Connection, diorama_id: int, seq: int):
        return conn.execute(
            """
            SELECT i.*, COALESCE(s.name, p.name) AS target_name
            FROM instructions i
            LEFT JOIN shades s ON i.target_type = 'shade' AND s.id = i.target_id
            LEFT JOIN panels p ON i.target_type = 'panel' AND p.id = i.target_id
            WHERE i.diorama_id = ? AND i.seq = ?
            """,
            (diorama_id, seq),
        ).fetchone()

    @staticmethod
    def _instruction_dict(row: sqlite3.Row, include_result: bool = False) -> dict:
        item = {
            "seq": row["seq"],
            "batch": row["batch"],
            "action": row["action"],
            "action_label": ACTION_LABELS[row["action"]],
            "target_type": row["target_type"],
            "target_id": row["target_id"],
            "target_name": row["target_name"],
            "status": row["status"],
            "created_at": row["created_at"],
            "done_at": row["done_at"],
            "cancelled_at": row["cancelled_at"],
            "note": row["note"],
            "report_note": row["report_note"],
        }
        if include_result and row["result_json"]:
            item["result"] = json.loads(row["result_json"])
        return item

    @staticmethod
    def _state_snapshot(conn: sqlite3.Connection, diorama_id: int) -> dict:
        in_place = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM shades WHERE diorama_id = ? AND in_place = 1 "
                "ORDER BY id",
                (diorama_id,),
            )
        ]
        removed = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM shades WHERE diorama_id = ? AND in_place = 0 "
                "ORDER BY id",
                (diorama_id,),
            )
        ]
        broken = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM panels WHERE diorama_id = ? AND status = 'broken' "
                "ORDER BY id",
                (diorama_id,),
            )
        ]
        replaced = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM panels WHERE diorama_id = ? AND status = 'replaced' "
                "ORDER BY id",
                (diorama_id,),
            )
        ]
        ok = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM panels WHERE diorama_id = ? AND status = 'ok' "
                "ORDER BY id",
                (diorama_id,),
            )
        ]
        return {
            "shades_in_place": in_place,
            "shades_removed": removed,
            "panels_broken": broken,
            "panels_replaced": replaced,
            "panels_ok": ok,
        }

    @staticmethod
    def _require_diorama(conn: sqlite3.Connection, diorama_id: int) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM dioramas WHERE id = ?", (diorama_id,)
        ).fetchone()
        if row is None:
            raise ServiceError(404, f"景观 id={diorama_id} 不存在")
        return row

    # ------------------------------------------------------------- registration
    def create_diorama(self, payload: dict) -> dict:
        name = (payload.get("name") or "").strip()
        if not name:
            raise ServiceError(422, "景观名称不能为空")

        shade_names = [item["name"].strip() for item in payload.get("shades", [])]
        panel_names = [item["name"].strip() for item in payload.get("panels", [])]
        if not shade_names:
            raise ServiceError(422, "至少需要一个罩件")
        if not panel_names:
            raise ServiceError(422, "至少需要一个灯片")
        if any(not n for n in shade_names + panel_names):
            raise ServiceError(422, "名称不能为空")
        if len(set(shade_names)) != len(shade_names):
            raise ServiceError(422, "罩件名称不能重复")
        if len(set(panel_names)) != len(panel_names):
            raise ServiceError(422, "灯片名称不能重复")
        overlap = set(shade_names) & set(panel_names)
        if overlap:
            raise ServiceError(422, f"罩件与灯片名称冲突: {sorted(overlap)}")

        with self.db.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM dioramas WHERE name = ?", (name,)
            ).fetchone():
                raise ServiceError(409, f"景观名称「{name}」已存在")
            conn.execute(
                "INSERT INTO dioramas (name, created_at) VALUES (?, ?)",
                (name, _now()),
            )
            diorama_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            shade_ids = {}
            for shade_name in shade_names:
                conn.execute(
                    "INSERT INTO shades (diorama_id, name, in_place) VALUES (?, ?, 1)",
                    (diorama_id, shade_name),
                )
                shade_ids[shade_name] = conn.execute(
                    "SELECT last_insert_rowid()"
                ).fetchone()[0]
            panel_ids = {}
            for panel_name in panel_names:
                conn.execute(
                    "INSERT INTO panels (diorama_id, name, status) VALUES (?, ?, 'ok')",
                    (diorama_id, panel_name),
                )
                panel_ids[panel_name] = conn.execute(
                    "SELECT last_insert_rowid()"
                ).fetchone()[0]

            edges: list[tuple[int, str, int]] = []
            for edge in payload.get("blocks", []):
                shade_name = edge["shade"]
                target_type = edge["target_type"]
                target_name = edge["target"]
                if shade_name not in shade_ids:
                    raise ServiceError(422, f"遮挡关系里的罩件「{shade_name}」未登记")
                if target_type == "shade":
                    if target_name not in shade_ids:
                        raise ServiceError(
                            422, f"遮挡关系里的罩件「{target_name}」未登记"
                        )
                    edge_tuple = (
                        shade_ids[shade_name],
                        "shade",
                        shade_ids[target_name],
                    )
                elif target_type == "panel":
                    if target_name not in panel_ids:
                        raise ServiceError(
                            422, f"遮挡关系里的灯片「{target_name}」未登记"
                        )
                    edge_tuple = (
                        shade_ids[shade_name],
                        "panel",
                        panel_ids[target_name],
                    )
                else:
                    raise ServiceError(
                        422, "target_type 只能是 'shade' 或 'panel'"
                    )
                if edge_tuple not in edges:
                    edges.append(edge_tuple)
            for shade_id, target_type, target_id in edges:
                conn.execute(
                    "INSERT INTO blocks (diorama_id, shade_id, target_type, target_id) "
                    "VALUES (?, ?, ?, ?)",
                    (diorama_id, shade_id, target_type, target_id),
                )

            graph = self._rows_to_graph(conn, diorama_id)
            cycle = find_cycle(graph)
            if cycle is not None:
                cycle_names = [graph.shades[sid].name for sid in cycle]
                raise ServiceError(
                    422,
                    {
                        "message": "遮挡关系存在环，必须是无环图",
                        "cycle": " -> ".join(cycle_names),
                    },
                )

            return self._diorama_detail(conn, diorama_id)

    def register_broken_panels(self, diorama_id: int, panel_names: Iterable[str]) -> dict:
        names = [str(n).strip() for n in panel_names]
        if not names:
            raise ServiceError(422, "至少登记一个待换灯片")
        if any(not n for n in names):
            raise ServiceError(422, "灯片名称不能为空")

        with self.db.transaction() as conn:
            self._require_diorama(conn, diorama_id)
            panels = {
                row["name"]: row
                for row in conn.execute(
                    "SELECT id, name, status FROM panels WHERE diorama_id = ?",
                    (diorama_id,),
                )
            }
            unknown = [n for n in names if n not in panels]
            if unknown:
                raise ServiceError(
                    404, f"灯片未在该景观登记: {unknown}；不能凭空追加"
                )

            changed = False
            now = _now()
            for panel_name in names:
                panel = panels[panel_name]
                if panel["status"] == "replaced":
                    raise ServiceError(
                        409,
                        f"灯片「{panel_name}」已报更换完成，不能重新登记为坏片"
                        "（已报的实物状态不会被改写）",
                    )
                if panel["status"] != "broken":
                    conn.execute(
                        "UPDATE panels SET status = 'broken' WHERE id = ?",
                        (panel["id"],),
                    )
                    changed = True
            if changed:
                self._replan(conn, diorama_id, now)
            result = self._diorama_detail(conn, diorama_id)
            result["broken_panels_added"] = changed
            result["pending_instructions"] = [
                self._instruction_dict(row)
                for row in conn.execute(
                    """
                    SELECT i.*, COALESCE(s.name, p.name) AS target_name
                    FROM instructions i
                    LEFT JOIN shades s ON i.target_type = 'shade' AND s.id = i.target_id
                    LEFT JOIN panels p ON i.target_type = 'panel' AND p.id = i.target_id
                    WHERE i.diorama_id = ? AND i.status = 'pending'
                    ORDER BY i.seq
                    """,
                    (diorama_id,),
                )
            ]
            return result

    # ------------------------------------------------------------- replanning
    def _replan(self, conn: sqlite3.Connection, diorama_id: int, now: str) -> None:
        """Cancel all pending work and issue a fresh plan from physical state.

        Done instructions and their recorded physical effects are untouched.
        """
        conn.execute(
            "UPDATE instructions SET status = 'cancelled', cancelled_at = ? "
            "WHERE diorama_id = ? AND status = 'pending'",
            (now, diorama_id),
        )
        graph = self._rows_to_graph(conn, diorama_id)
        try:
            plan = build_plan(graph)
        except PlanningError as exc:
            raise ServiceError(409, str(exc)) from exc

        batch = conn.execute(
            "SELECT COALESCE(MAX(batch), 0) + 1 FROM instructions WHERE diorama_id = ?",
            (diorama_id,),
        ).fetchone()[0]
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM instructions WHERE diorama_id = ?",
            (diorama_id,),
        ).fetchone()[0]
        names = {sid: shade.name for sid, shade in graph.shades.items()} | {
            pid: panel.name for pid, panel in graph.panels.items()
        }
        for planned in plan:
            seq += 1
            note = (
                f"{ACTION_LABELS[planned.action]}"
                f"「{names[planned.target_id]}」"
            )
            conn.execute(
                """
                INSERT INTO instructions
                    (diorama_id, seq, batch, action, target_type, target_id,
                     status, created_at, note)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    diorama_id,
                    seq,
                    batch,
                    planned.action,
                    planned.target_type,
                    planned.target_id,
                    now,
                    note,
                ),
            )

    def replan(self, diorama_id: int) -> dict:
        """Recompute work from physical state without registering new damage."""
        with self.db.transaction() as conn:
            self._require_diorama(conn, diorama_id)
            self._replan(conn, diorama_id, _now())
            return self._diorama_detail(conn, diorama_id)

    # ------------------------------------------------------------- read models
    def get_diorama(self, diorama_id: int) -> dict:
        with self.db.reader() as conn:
            return self._diorama_detail(conn, diorama_id)

    def _diorama_detail(self, conn: sqlite3.Connection, diorama_id: int) -> dict:
        row = self._require_diorama(conn, diorama_id)
        shades = [
            {"id": r["id"], "name": r["name"], "in_place": bool(r["in_place"])}
            for r in conn.execute(
                "SELECT id, name, in_place FROM shades WHERE diorama_id = ? "
                "ORDER BY id",
                (diorama_id,),
            )
        ]
        panels = [
            {"id": r["id"], "name": r["name"], "status": r["status"]}
            for r in conn.execute(
                "SELECT id, name, status FROM panels WHERE diorama_id = ? ORDER BY id",
                (diorama_id,),
            )
        ]
        shade_names = {item["id"]: item["name"] for item in shades}
        panel_names = {item["id"]: item["name"] for item in panels}
        blocks = [
            {
                "shade": shade_names[r["shade_id"]],
                "blocks": {
                    "type": r["target_type"],
                    "name": (
                        shade_names[r["target_id"]]
                        if r["target_type"] == "shade"
                        else panel_names[r["target_id"]]
                    ),
                },
            }
            for r in conn.execute(
                "SELECT shade_id, target_type, target_id FROM blocks "
                "WHERE diorama_id = ? ORDER BY id",
                (diorama_id,),
            )
        ]
        spare_enabled = conn.execute(
            "SELECT 1 FROM spare_tables WHERE diorama_id = ?", (diorama_id,)
        ).fetchone() is not None
        return {
            "diorama_id": diorama_id,
            "name": row["name"],
            "created_at": row["created_at"],
            "spare_table_enabled": spare_enabled,
            "shades": shades,
            "panels": panels,
            "blocks": blocks,
            "state": self._state_snapshot(conn, diorama_id),
            "progress": self._progress(conn, diorama_id),
        }

    def _progress(self, conn: sqlite3.Connection, diorama_id: int) -> dict:
        counts = {"pending": 0, "done": 0, "cancelled": 0}
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM instructions WHERE diorama_id = ? "
            "GROUP BY status",
            (diorama_id,),
        ):
            counts[row["status"]] = row["n"]
        active = conn.execute(
            "SELECT seq FROM instructions WHERE diorama_id = ? AND status = 'pending' "
            "ORDER BY seq LIMIT 1",
            (diorama_id,),
        ).fetchone()
        return {
            **counts,
            "active_seq": active["seq"] if active else None,
        }

    def list_instructions(self, diorama_id: int) -> dict:
        with self.db.reader() as conn:
            self._require_diorama(conn, diorama_id)
            rows = conn.execute(
                """
                SELECT i.*, COALESCE(s.name, p.name) AS target_name
                FROM instructions i
                LEFT JOIN shades s ON i.target_type = 'shade' AND s.id = i.target_id
                LEFT JOIN panels p ON i.target_type = 'panel' AND p.id = i.target_id
                WHERE i.diorama_id = ?
                ORDER BY i.seq
                """,
                (diorama_id,),
            ).fetchall()
            return {
                "diorama_id": diorama_id,
                "instructions": [
                    self._instruction_dict(row, include_result=True) for row in rows
                ],
            }

    def next_instruction(self, diorama_id: int) -> dict:
        with self.db.reader() as conn:
            self._require_diorama(conn, diorama_id)
            row = conn.execute(
                """
                SELECT i.*, COALESCE(s.name, p.name) AS target_name
                FROM instructions i
                LEFT JOIN shades s ON i.target_type = 'shade' AND s.id = i.target_id
                LEFT JOIN panels p ON i.target_type = 'panel' AND p.id = i.target_id
                WHERE i.diorama_id = ? AND i.status = 'pending'
                ORDER BY i.seq LIMIT 1
                """,
                (diorama_id,),
            ).fetchone()
            return {
                "diorama_id": diorama_id,
                "next": self._instruction_dict(row) if row else None,
                "progress": self._progress(conn, diorama_id),
                "state": self._state_snapshot(conn, diorama_id),
            }

    # ---------------------------------------------------------------- reporting
    def report(self, diorama_id: int, seq: int, payload: dict) -> dict:
        with self.db.transaction() as conn:
            self._require_diorama(conn, diorama_id)
            row = self._instruction_row(conn, diorama_id, seq)
            if row is None:
                raise ServiceError(404, f"指令号 {seq} 不存在")

            # Duplicate successful report: replay the original stored result.
            if row["status"] == "done":
                return json.loads(row["result_json"])

            if row["status"] == "cancelled":
                active = conn.execute(
                    "SELECT seq FROM instructions WHERE diorama_id = ? "
                    "AND status = 'pending' ORDER BY seq LIMIT 1",
                    (diorama_id,),
                ).fetchone()
                raise ServiceError(
                    410,
                    {
                        "message": (
                            f"指令 {seq} 已在追加坏灯片时撤销，报工被退回；"
                            "进度照旧，请按当前有效指令操作"
                        ),
                        "cancelled_seq": seq,
                        "cancelled_at": row["cancelled_at"],
                        "active_seq": active["seq"] if active else None,
                        "progress": self._progress(conn, diorama_id),
                    },
                )

            # Only the earliest pending instruction may execute, which also
            # guarantees every blocker was physically removed beforehand.
            active = conn.execute(
                "SELECT seq FROM instructions WHERE diorama_id = ? "
                "AND status = 'pending' ORDER BY seq LIMIT 1",
                (diorama_id,),
            ).fetchone()
            if active["seq"] != seq:
                raise ServiceError(
                    409,
                    {
                        "message": (
                            f"指令 {seq} 尚不能执行：请先完成指令 "
                            f"{active['seq']}"
                        ),
                        "active_seq": active["seq"],
                    },
                )

            self._check_physical_precondition(conn, diorama_id, row)
            now = _now()
            report_note = payload.get("note")

            if row["action"] == "remove_shade":
                conn.execute(
                    "UPDATE shades SET in_place = 0 WHERE id = ?",
                    (row["target_id"],),
                )
                message = f"已取下罩件「{row['target_name']}」"
            elif row["action"] == "replace_panel":
                conn.execute(
                    "UPDATE panels SET status = 'replaced' WHERE id = ?",
                    (row["target_id"],),
                )
                message = f"已更换灯片「{row['target_name']}」"
            else:  # reinstall_shade
                conn.execute(
                    "UPDATE shades SET in_place = 1 WHERE id = ?",
                    (row["target_id"],),
                )
                message = f"已装回罩件「{row['target_name']}」"

            following = conn.execute(
                """
                SELECT i.seq, i.action, COALESCE(s.name, p.name) AS target_name
                FROM instructions i
                LEFT JOIN shades s ON i.target_type = 'shade' AND s.id = i.target_id
                LEFT JOIN panels p ON i.target_type = 'panel' AND p.id = i.target_id
                WHERE i.diorama_id = ? AND i.status = 'pending' AND i.seq > ?
                ORDER BY i.seq LIMIT 1
                """,
                (diorama_id, seq),
            ).fetchone()
            spare_enabled = conn.execute(
                "SELECT 1 FROM spare_tables WHERE diorama_id = ?",
                (diorama_id,),
            ).fetchone() is not None
            # After the spare table is enabled, a 换片报工 must surface the
            # 领件 record for that panel.  The claim is keyed by panel id, so
            # cancelling/replanning instructions (new seq) never orphans it.
            spare_claim = None
            if row["action"] == "replace_panel" and spare_enabled:
                claim_row = conn.execute(
                    """
                    SELECT c.*, p.name AS panel_name, sp.part_no AS part_no
                    FROM spare_claims c
                    JOIN panels p ON p.id = c.panel_id
                    JOIN spare_parts sp ON sp.id = c.part_id
                    WHERE c.diorama_id = ? AND c.panel_id = ?
                    ORDER BY c.seq DESC, c.id DESC LIMIT 1
                    """,
                    (diorama_id, row["target_id"]),
                ).fetchone()
                if claim_row is not None:
                    spare_claim = self._claim_dict(claim_row)
            result = {
                "seq": seq,
                "action": row["action"],
                "action_label": ACTION_LABELS[row["action"]],
                "target_type": row["target_type"],
                "target_id": row["target_id"],
                "target_name": row["target_name"],
                "status": "done",
                "reported_at": now,
                "report_note": report_note,
                "message": message,
                "spare_table_enabled": spare_enabled,
                "spare_claim": spare_claim,
                "next": (
                    {
                        "seq": following["seq"],
                        "action": following["action"],
                        "target_name": following["target_name"],
                    }
                    if following
                    else None
                ),
                "state": self._state_snapshot(conn, diorama_id),
                "progress": self._progress(conn, diorama_id),
            }
            result_json = json.dumps(result, ensure_ascii=False)
            conn.execute(
                "UPDATE instructions SET status = 'done', done_at = ?, "
                "result_json = ?, report_note = ? WHERE id = ?",
                (now, result_json, report_note, row["id"]),
            )
            return result

    def _check_physical_precondition(
        self,
        conn: sqlite3.Connection,
        diorama_id: int,
        instruction: sqlite3.Row,
    ) -> None:
        graph = self._rows_to_graph(conn, diorama_id)
        action = instruction["action"]
        if action == "replace_panel":
            panel = graph.panels[instruction["target_id"]]
            if panel.status != "broken":
                raise ServiceError(
                    409, f"灯片「{panel.name}」不处于待换状态，无法换片"
                )
            blockers = graph.panel_blockers[panel.id]
        else:
            shade = graph.shades[instruction["target_id"]]
            blockers = graph.shade_blockers[shade.id]
            if action == "remove_shade" and not shade.in_place:
                raise ServiceError(409, f"罩件「{shade.name}」已不在位，不能重复取下")
            if action == "reinstall_shade" and shade.in_place:
                raise ServiceError(409, f"罩件「{shade.name}」已装回，不能重复装回")
            if action == "reinstall_shade":
                for child_id in graph.shade_children[shade.id]:
                    if not graph.shades[child_id].in_place:
                        raise ServiceError(
                            409,
                            f"无法装回「{shade.name}」：它挡着的罩件"
                            f"「{graph.shades[child_id].name}」还未装回",
                        )
        for blocker_id in blockers:
            blocker = graph.shades[blocker_id]
            if blocker.in_place:
                raise ServiceError(
                    409,
                    {
                        "message": (
                            f"挡着「{instruction['target_name']}」的罩件"
                            f"「{blocker.name}」仍在位，必须先取下"
                        ),
                        "blocking_shade": blocker.name,
                    },
                )

    # ============================================================ spare parts
    # The spare flow is opt-in per diorama: a row in ``spare_tables`` means
    # the landscape has a registered 备件表 and the allocation/claim API
    # below is active.  Dioramas without that row keep the original process.

    @staticmethod
    def _next_spare_seq(conn: sqlite3.Connection, diorama_id: int) -> int:
        return conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM spare_ledger "
            "WHERE diorama_id = ?",
            (diorama_id,),
        ).fetchone()[0]

    @staticmethod
    def _claim_dict(row: sqlite3.Row) -> dict:
        return {
            "claim_id": row["id"],
            "seq": row["seq"],
            "panel_id": row["panel_id"],
            "panel": row["panel_name"] if "panel_name" in row.keys() else None,
            "part_id": row["part_id"],
            "part_no": row["part_no"],
            "note": row["note"],
            "claimed_at": row["created_at"],
        }

    @staticmethod
    def _pairing_dict(row: sqlite3.Row) -> dict:
        return {
            "pairing_id": row["id"],
            "panel_id": row["panel_id"],
            "panel": row["panel_name"],
            "part_id": row["part_id"],
            "part_no": row["part_no"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "claimed_at": row["claimed_at"],
        }

    def _pairing_list(self, conn: sqlite3.Connection, diorama_id: int) -> list[dict]:
        rows = conn.execute(
            """
            SELECT sp.*, p.name AS panel_name, s.part_no AS part_no
            FROM spare_pairings sp
            JOIN panels p ON p.id = sp.panel_id
            JOIN spare_parts s ON s.id = sp.part_id
            WHERE sp.diorama_id = ?
            ORDER BY p.id
            """,
            (diorama_id,),
        ).fetchall()
        return [self._pairing_dict(row) for row in rows]

    def _claim_list(self, conn: sqlite3.Connection, diorama_id: int) -> list[dict]:
        rows = conn.execute(
            """
            SELECT c.*, p.name AS panel_name
            FROM spare_claims c
            JOIN panels p ON p.id = c.panel_id
            WHERE c.diorama_id = ?
            ORDER BY c.seq, c.id
            """,
            (diorama_id,),
        ).fetchall()
        return [self._claim_dict(row) for row in rows]

    def _spare_view(self, conn: sqlite3.Connection, diorama_id: int) -> dict:
        table = conn.execute(
            "SELECT * FROM spare_tables WHERE diorama_id = ?", (diorama_id,)
        ).fetchone()
        parts = []
        for row in conn.execute(
            "SELECT * FROM spare_parts WHERE diorama_id = ? ORDER BY id",
            (diorama_id,),
        ):
            compatible = [
                name
                for (name,) in conn.execute(
                    """
                    SELECT p.name FROM spare_part_panels e
                    JOIN panels p ON p.id = e.panel_id
                    WHERE e.part_id = ? ORDER BY p.id
                    """,
                    (row["id"],),
                )
            ]
            parts.append(
                {
                    "part_id": row["id"],
                    "part_no": row["part_no"],
                    "compatible_panels": compatible,
                    "created_at": row["created_at"],
                }
            )
        ledger = [
            {
                "seq": row["seq"],
                "kind": row["kind"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in conn.execute(
                "SELECT * FROM spare_ledger WHERE diorama_id = ? ORDER BY seq",
                (diorama_id,),
            )
        ]
        pairing = self._pairing_list(conn, diorama_id)
        claims = self._claim_list(conn, diorama_id)
        requests = [
            {
                "seq": row["seq"],
                "panel_id": row["panel_id"],
                "panel": row["panel_name"],
                "note": row["note"],
                "created_at": row["created_at"],
            }
            for row in conn.execute(
                """
                SELECT r.*, p.name AS panel_name
                FROM spare_requests r
                JOIN panels p ON p.id = r.panel_id
                WHERE r.diorama_id = ?
                ORDER BY r.seq, r.id
                """,
                (diorama_id,),
            )
        ]
        return {
            "diorama_id": diorama_id,
            "enabled": table is not None,
            "table_id": table["id"] if table else None,
            "created_at": table["created_at"] if table else None,
            "parts": parts,
            "pairing": pairing,
            "requests": requests,
            "claims": claims,
            "ledger": ledger,
            "summary": {
                "parts": len(parts),
                "requests": len(requests),
                "paired_panels": len(pairing),
                "claimed_parts": sum(1 for item in pairing if item["status"] == "claimed"),
                "claim_records": len(claims),
                "ledger_entries": len(ledger),
            },
        }

    @staticmethod
    def _parse_part_items(payload_items: Any) -> list[tuple[str, list[str]]]:
        if not isinstance(payload_items, list) or not payload_items:
            raise ServiceError(422, "备件表至少登记一枚备件（parts 非空）")
        parsed: list[tuple[str, list[str]]] = []
        seen: set[str] = set()
        for item in payload_items:
            if not isinstance(item, dict):
                raise ServiceError(422, "每枚备件必须是对象：{part_no, panel|panels}")
            part_no = str(item.get("part_no") or "").strip()
            if not part_no:
                raise ServiceError(422, "备件唯一编号 part_no 不能为空")
            if len(part_no) > 120:
                raise ServiceError(422, f"备件编号「{part_no}」过长")
            if part_no in seen:
                raise ServiceError(422, f"同一批登记中备件编号重复: {part_no}")
            seen.add(part_no)
            names: list[str] = []
            single = item.get("panel")
            if single:
                names.append(str(single).strip())
            raw_panels = item.get("panels")
            if isinstance(raw_panels, str):
                raw_panels = [raw_panels]
            if isinstance(raw_panels, list):
                for name in raw_panels:
                    if name:
                        names.append(str(name).strip())
            names = [n for n in dict.fromkeys(names) if n]
            if not names:
                raise ServiceError(
                    422,
                    f"备件「{part_no}」必须填写能替换的灯片（panel 或 panels）",
                )
            parsed.append((part_no, names))
        return parsed

    def _register_items(
        self, conn: sqlite3.Connection, diorama_id: int, items: list[tuple[str, list[str]]]
    ) -> dict:
        """Insert spare pieces + compatibility edges; call inside a txn."""
        now = _now()
        table = conn.execute(
            "SELECT * FROM spare_tables WHERE diorama_id = ?", (diorama_id,)
        ).fetchone()
        if table is None:
            table_id = conn.execute(
                "INSERT INTO spare_tables (diorama_id, created_at) VALUES (?, ?)",
                (diorama_id, now),
            ).lastrowid
        else:
            table_id = table["id"]

        panels_by_name = {
            row["name"]: row
            for row in conn.execute(
                "SELECT id, name, status FROM panels WHERE diorama_id = ?",
                (diorama_id,),
            )
        }
        # Validate everything before inserting any part (atomic registration).
        for part_no, panel_names in items:
            if conn.execute(
                "SELECT 1 FROM spare_parts WHERE diorama_id = ? AND part_no = ?",
                (diorama_id, part_no),
            ).fetchone():
                raise ServiceError(
                    409,
                    f"备件编号「{part_no}」已在备件表中：每枚备件的唯一编号不可重复",
                )
            unknown = [name for name in panel_names if name not in panels_by_name]
            if unknown:
                raise ServiceError(
                    422,
                    f"备件「{part_no}」标注可替换的灯片未在该景观登记: {unknown}",
                )

        added: list[str] = []
        for part_no, panel_names in items:
            part_id = conn.execute(
                "INSERT INTO spare_parts (diorama_id, table_id, part_no, created_at) "
                "VALUES (?, ?, ?, ?)",
                (diorama_id, table_id, part_no, now),
            ).lastrowid
            for name in panel_names:
                conn.execute(
                    "INSERT OR IGNORE INTO spare_part_panels (part_id, panel_id) "
                    "VALUES (?, ?)",
                    (part_id, panels_by_name[name]["id"]),
                )
            added.append(part_no)

        seq = self._next_spare_seq(conn, diorama_id)
        conn.execute(
            "INSERT INTO spare_ledger (diorama_id, seq, kind, detail_json, created_at) "
            "VALUES (?, ?, 'register', ?, ?)",
            (
                diorama_id,
                seq,
                json.dumps({"added": added, "count": len(added)}, ensure_ascii=False),
                now,
            ),
        )
        return self._spare_view(conn, diorama_id)

    def register_spare_table(self, diorama_id: int, payload: dict) -> dict:
        """登记一份备件表（可重复调用以逐枚补登；编号冲突整体拒绝）。"""
        items = self._parse_part_items(payload.get("parts"))
        with self.db.transaction() as conn:
            self._require_diorama(conn, diorama_id)
            view = self._register_items(conn, diorama_id, items)
            view["entry_seq"] = view["ledger"][-1]["seq"] if view["ledger"] else None
            view["message"] = f"备件表已登记，本次录入 {len(items)} 枚备件"
            return view

    def add_spare_part(self, diorama_id: int, payload: dict) -> dict:
        """逐枚登记一枚备件（POST /spare-parts）。"""
        item = {
            "part_no": payload.get("part_no"),
            "panel": payload.get("panel"),
            "panels": payload.get("panels"),
        }
        items = self._parse_part_items([item])
        with self.db.transaction() as conn:
            self._require_diorama(conn, diorama_id)
            view = self._register_items(conn, diorama_id, items)
            view["entry_seq"] = view["ledger"][-1]["seq"] if view["ledger"] else None
            view["message"] = f"备件「{items[0][0]}」已逐枚登记"
            return view

    def get_spare_table(self, diorama_id: int) -> dict:
        with self.db.reader() as conn:
            self._require_diorama(conn, diorama_id)
            if conn.execute(
                "SELECT 1 FROM spare_tables WHERE diorama_id = ?", (diorama_id,)
            ).fetchone() is None:
                raise ServiceError(
                    404,
                    {
                        "message": "该景观尚未登记备件表，备件配发流程未启用；"
                        "换片仍按原指令流程进行",
                        "spare_table_enabled": False,
                    },
                )
            return self._spare_view(conn, diorama_id)

    def list_spare_claims(self, diorama_id: int) -> dict:
        with self.db.reader() as conn:
            self._require_diorama(conn, diorama_id)
            return {
                "diorama_id": diorama_id,
                "spare_table_enabled": conn.execute(
                    "SELECT 1 FROM spare_tables WHERE diorama_id = ?", (diorama_id,)
                ).fetchone()
                is not None,
                "claims": self._claim_list(conn, diorama_id),
            }

    # ------------------------------------------------------- matching / rematch
    def _spare_matching_context(self, conn: sqlite3.Connection, diorama_id: int):
        panel_rows = {
            row["id"]: row
            for row in conn.execute(
                "SELECT id, name, status FROM panels WHERE diorama_id = ? ORDER BY id",
                (diorama_id,),
            )
        }
        part_rows = conn.execute(
            "SELECT id, part_no FROM spare_parts WHERE diorama_id = ? ORDER BY id",
            (diorama_id,),
        ).fetchall()
        part_ids = [row["id"] for row in part_rows]
        part_no = {row["id"]: row["part_no"] for row in part_rows}
        compatible: dict[int, set[int]] = {pid: set() for pid in panel_rows}
        for row in conn.execute(
            """
            SELECT e.panel_id AS panel_id, e.part_id AS part_id
            FROM spare_part_panels e
            JOIN spare_parts sp ON sp.id = e.part_id
            WHERE sp.diorama_id = ?
            """,
            (diorama_id,),
        ):
            compatible.setdefault(row["panel_id"], set()).add(row["part_id"])
        pair_rows = conn.execute(
            "SELECT * FROM spare_pairings WHERE diorama_id = ?", (diorama_id,)
        ).fetchall()
        current = {row["panel_id"]: row["part_id"] for row in pair_rows}
        locked = {
            row["panel_id"]: row["part_id"]
            for row in pair_rows
            if row["status"] == "claimed"
        }
        requested = [
            row["panel_id"]
            for row in conn.execute(
                "SELECT DISTINCT panel_id FROM spare_requests "
                "WHERE diorama_id = ? ORDER BY panel_id",
                (diorama_id,),
            )
        ]
        return panel_rows, part_ids, part_no, compatible, current, locked, requested

    @staticmethod
    def _change_dicts(result, panel_names: dict[int, str], part_no: dict[int, str]):
        changes = []
        for change in result.changes:
            if change.kind == "kept":
                continue
            changes.append(
                {
                    "kind": change.kind,
                    "panel_id": change.panel_id,
                    "panel": panel_names[change.panel_id],
                    "old_part_no": (
                        part_no.get(change.old_part_id)
                        if change.old_part_id is not None
                        else None
                    ),
                    "new_part_no": part_no[change.new_part_id],
                }
            )
        return changes

    def _rematch(
        self,
        conn: sqlite3.Connection,
        diorama_id: int,
        include_panel_id: int | None = None,
    ):
        """Compute the optimal pairing and persist it (provisional rows only).

        Raises ``ServiceError(409, shortage)`` before any write when the full
        demand cannot be covered; the existing pairing is then left intact.
        """
        (
            panel_rows,
            part_ids,
            part_no,
            compatible,
            current,
            locked,
            requested,
        ) = self._spare_matching_context(conn, diorama_id)

        demand = {pid for pid in requested if panel_rows[pid]["status"] == "broken"}
        if include_panel_id is not None:
            demand.add(include_panel_id)
        demand = sorted(demand)

        try:
            result = minimum_change_matching(
                demand, compatible, part_ids, current, locked
            )
        except MatchingImpossible as exc:
            missing = [
                panel_rows[pid]["name"]
                for pid in exc.missing_panel_ids
                if pid in panel_rows
            ]
            raise ServiceError(
                409,
                {
                    "message": (
                        f"备件配不齐：灯片 {missing} 没有可覆盖全部申领的兼容备件；"
                        "本次调件/申领未生效，原配对照保持不变"
                    ),
                    "error": "shortage",
                    "missing_panels": missing,
                    "current_pairing": self._pairing_list(conn, diorama_id),
                    "compatible": {
                        panel_rows[pid]["name"]: sorted(
                            part_no[sid]
                            for sid in compatible.get(pid, set())
                            if sid in part_no
                        )
                        for pid in demand
                    },
                },
            ) from exc

        now = _now()
        # Only provisional pairs are movable.  Claimed rows (locks) stay.
        conn.execute(
            "DELETE FROM spare_pairings WHERE diorama_id = ? AND status = 'allocated'",
            (diorama_id,),
        )
        for panel_id, part_id in result.mapping.items():
            if panel_id in locked and locked[panel_id] == part_id:
                continue  # locked claimed row already represents this pair
            conn.execute(
                """
                INSERT INTO spare_pairings
                    (diorama_id, panel_id, part_id, status, created_at, updated_at)
                VALUES (?, ?, ?, 'allocated', ?, ?)
                """,
                (diorama_id, panel_id, part_id, now, now),
            )

        panel_names = {pid: row["name"] for pid, row in panel_rows.items()}
        changes = self._change_dicts(result, panel_names, part_no)
        return result, changes, panel_names, part_no

    def allocate_spare(self, diorama_id: int, payload: dict) -> dict:
        """申领：为一片待换灯片配发（预配）一枚备件号。

        The 申领 itself is always recorded (every request is retained and
        takes its 入账 seq).  The global minimal-change rematch runs as part
        of the allocation, so adding demand may move *unclaimed* old pairs;
        claimed pairs are locked.  If full coverage is impossible we report
        缺料 (409) and leave the current pairing untouched, but the pending
        request stays on file for a later 调件 / 补登.
        """
        panel_name = str(payload.get("panel") or "").strip()
        if not panel_name:
            raise ServiceError(422, "申领必须填写灯片名称 panel")
        note = payload.get("note")

        conn = self.db.connect()
        committed = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._require_diorama(conn, diorama_id)
            if conn.execute(
                "SELECT 1 FROM spare_tables WHERE diorama_id = ?", (diorama_id,)
            ).fetchone() is None:
                raise ServiceError(
                    404,
                    {
                        "message": "该景观尚未登记备件表，备件流程未启用；请先登记备件表",
                        "spare_table_enabled": False,
                    },
                )
            panel = conn.execute(
                "SELECT * FROM panels WHERE diorama_id = ? AND name = ?",
                (diorama_id, panel_name),
            ).fetchone()
            if panel is None:
                raise ServiceError(404, f"灯片「{panel_name}」未在该景观登记")
            if panel["status"] == "replaced":
                raise ServiceError(
                    409, f"灯片「{panel_name}」已报更换完成，无需再申领备件"
                )
            if panel["status"] != "broken":
                raise ServiceError(
                    409,
                    f"灯片「{panel_name}」当前不是待换（broken）状态；"
                    "请先通过 broken-panels 登记坏片再申领",
                )

            # The 申领 enters the ledger before the matching attempt so its
            # 入账 order is fixed relative to interleaved 调件/领件.
            seq = self._next_spare_seq(conn, diorama_id)
            now = _now()
            conn.execute(
                "INSERT INTO spare_requests (diorama_id, seq, panel_id, note, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (diorama_id, seq, panel["id"], note, now),
            )

            try:
                result, changes, panel_names, part_no = self._rematch(
                    conn, diorama_id, include_panel_id=panel["id"]
                )
            except ServiceError as exc:
                # 缺料: keep the recorded 申领 as pending demand and commit
                # the ledger entry; the pairing was never modified.
                conn.execute(
                    "INSERT INTO spare_ledger (diorama_id, seq, kind, detail_json, created_at)"
                    " VALUES (?, ?, 'allocate', ?, ?)",
                    (
                        diorama_id,
                        seq,
                        json.dumps(
                            {
                                "panel": panel_name,
                                "status": "shortage",
                                "shortage_detail": exc.detail,
                            },
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
                conn.execute("COMMIT")
                committed = True
                raise

            assigned_part_id = result.mapping[panel["id"]]
            assigned_part_no = part_no[assigned_part_id]
            moved = [item for item in changes if item["kind"] == "moved"]
            new_pairs = [item for item in changes if item["kind"] == "new"]
            pairing = self._pairing_list(conn, diorama_id)
            current_item = next(
                item for item in pairing if item["panel"] == panel_name
            )

            conn.execute(
                "INSERT INTO spare_ledger (diorama_id, seq, kind, detail_json, created_at)"
                " VALUES (?, ?, 'allocate', ?, ?)",
                (
                    diorama_id,
                    seq,
                    json.dumps(
                        {
                            "panel": panel_name,
                            "part_no": assigned_part_no,
                            "status": current_item["status"],
                            "changed_count": result.moved_count,
                            "moved": moved,
                            "new_pairs": new_pairs,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
            if moved:
                message = (
                    f"已为灯片「{panel_name}」预配备件「{assigned_part_no}」；"
                    f"本次配发按最小改动调件 {result.moved_count} 对旧配对"
                )
            elif current_item["status"] == "claimed":
                message = (
                    f"灯片「{panel_name}」的备件「{assigned_part_no}」已领走并锁定，"
                    "申领返回原预配对"
                )
            else:
                message = f"已为灯片「{panel_name}」预配备件「{assigned_part_no}」"
            payload_out = {
                "diorama_id": diorama_id,
                "entry_seq": seq,
                "panel": panel_name,
                "part_no": assigned_part_no,
                "allocation": current_item,
                "changed_count": result.moved_count,
                "reassigned": moved,
                "new_pairs": new_pairs,
                "pairing": pairing,
                "message": message,
            }
            conn.execute("COMMIT")
            committed = True
            return payload_out
        except Exception:
            if not committed:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def reassign_spares(self, diorama_id: int, payload: dict | None = None) -> dict:
        """调件：按当前全部申领重算最小改动配对（已领走的件不动）。"""
        note = (payload or {}).get("note")
        with self.db.transaction() as conn:
            self._require_diorama(conn, diorama_id)
            if conn.execute(
                "SELECT 1 FROM spare_tables WHERE diorama_id = ?", (diorama_id,)
            ).fetchone() is None:
                raise ServiceError(
                    404,
                    {
                        "message": "该景观尚未登记备件表，备件流程未启用",
                        "spare_table_enabled": False,
                    },
                )
            before = {
                item["panel"]: item["part_no"]
                for item in self._pairing_list(conn, diorama_id)
            }
            result, changes, _, _ = self._rematch(conn, diorama_id)
            moved = [item for item in changes if item["kind"] == "moved"]
            pairing = self._pairing_list(conn, diorama_id)
            after = {item["panel"]: item["part_no"] for item in pairing}
            seq = self._next_spare_seq(conn, diorama_id)
            now = _now()
            conn.execute(
                "INSERT INTO spare_ledger (diorama_id, seq, kind, detail_json, created_at)"
                " VALUES (?, ?, 'reassign', ?, ?)",
                (
                    diorama_id,
                    seq,
                    json.dumps(
                        {
                            "note": note,
                            "changed_count": result.moved_count,
                            "moved": moved,
                            "before": before,
                            "after": after,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
            if result.moved_count:
                message = (
                    f"调件完成：改动 {result.moved_count} 对旧配对"
                    "（仅移动尚未领走的件，已领锁定）"
                )
            else:
                message = "调件完成：当前配对已是最小改动方案，无旧配对变动"
            return {
                "diorama_id": diorama_id,
                "entry_seq": seq,
                "changed_count": result.moved_count,
                "reassigned": moved,
                "pairing": pairing,
                "message": message,
            }

    def claim_spare(self, diorama_id: int, payload: dict) -> dict:
        """领件：提交灯片名 + 备件号；与当前配对核对，不符则退回并给配对。"""
        panel_name = str(payload.get("panel") or "").strip()
        part_no = str(payload.get("part_no") or "").strip()
        note = payload.get("note")
        if not panel_name or not part_no:
            raise ServiceError(422, "领件必须同时填写灯片 panel 和备件号 part_no")

        with self.db.transaction() as conn:
            self._require_diorama(conn, diorama_id)
            if conn.execute(
                "SELECT 1 FROM spare_tables WHERE diorama_id = ?", (diorama_id,)
            ).fetchone() is None:
                raise ServiceError(
                    404,
                    {
                        "message": "该景观尚未登记备件表，备件流程未启用",
                        "spare_table_enabled": False,
                    },
                )
            panel = conn.execute(
                "SELECT * FROM panels WHERE diorama_id = ? AND name = ?",
                (diorama_id, panel_name),
            ).fetchone()
            if panel is None:
                raise ServiceError(404, f"灯片「{panel_name}」未在该景观登记")

            pairing = conn.execute(
                """
                SELECT sp.*, p.name AS panel_name, s.part_no AS part_no
                FROM spare_pairings sp
                JOIN panels p ON p.id = sp.panel_id
                JOIN spare_parts s ON s.id = sp.part_id
                WHERE sp.diorama_id = ? AND sp.panel_id = ?
                """,
                (diorama_id, panel["id"]),
            ).fetchone()
            current_pairing = self._pairing_list(conn, diorama_id)

            def reject(message: str) -> None:
                raise ServiceError(
                    409,
                    {
                        "message": message,
                        "error": "pair_mismatch",
                        "submitted": {"panel": panel_name, "part_no": part_no},
                        "current_pairing": current_pairing,
                        "panel_pairing": (
                            self._pairing_dict(pairing) if pairing is not None else None
                        ),
                    },
                )

            if pairing is None:
                reject(
                    f"领件退回：灯片「{panel_name}」当前没有预配备件，"
                    "请先对该待换灯片申领；当前配对见 current_pairing"
                )
            if pairing["part_no"] != part_no:
                reject(
                    f"领件退回：灯片「{panel_name}」的当前配对备件号是"
                    f"「{pairing['part_no']}」，提交的「{part_no}」对不上"
                    "（可能已被调件）；请按当前配对领件，当前配对见 current_pairing"
                )

            # Exact match.  A repeated pickup of the same locked pair replays
            # the original 领件记录 instead of creating a second one.
            if pairing["status"] == "claimed":
                existing = conn.execute(
                    """
                    SELECT c.*, p.name AS panel_name
                    FROM spare_claims c JOIN panels p ON p.id = c.panel_id
                    WHERE c.diorama_id = ? AND c.panel_id = ? AND c.part_id = ?
                    ORDER BY c.seq DESC, c.id DESC LIMIT 1
                    """,
                    (diorama_id, panel["id"], pairing["part_id"]),
                ).fetchone()
                claim = self._claim_dict(existing) if existing is not None else None
                return {
                    "diorama_id": diorama_id,
                    "idempotent": True,
                    "claim": claim,
                    "pairing": self._pairing_dict(pairing),
                    "current_pairing": current_pairing,
                    "message": f"备件「{part_no}」此前已领走，返回原领件记录",
                }

            now = _now()
            conn.execute(
                "UPDATE spare_pairings SET status = 'claimed', claimed_at = ?, "
                "updated_at = ? WHERE id = ?",
                (now, now, pairing["id"]),
            )
            seq = self._next_spare_seq(conn, diorama_id)
            claim_id = conn.execute(
                """
                INSERT INTO spare_claims
                    (diorama_id, seq, panel_id, part_id, part_no, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    diorama_id,
                    seq,
                    panel["id"],
                    pairing["part_id"],
                    part_no,
                    note,
                    now,
                ),
            ).lastrowid
            conn.execute(
                "INSERT INTO spare_ledger (diorama_id, seq, kind, detail_json, created_at)"
                " VALUES (?, ?, 'claim', ?, ?)",
                (
                    diorama_id,
                    seq,
                    json.dumps(
                        {
                            "panel": panel_name,
                            "part_no": part_no,
                            "claim_id": claim_id,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
            claim_row = conn.execute(
                """
                SELECT c.*, p.name AS panel_name
                FROM spare_claims c JOIN panels p ON p.id = c.panel_id
                WHERE c.id = ?
                """,
                (claim_id,),
            ).fetchone()
            return {
                "diorama_id": diorama_id,
                "entry_seq": seq,
                "idempotent": False,
                "claim": self._claim_dict(claim_row),
                "pairing": self._pairing_dict(
                    conn.execute(
                        """
                        SELECT sp.*, p.name AS panel_name, s.part_no AS part_no
                        FROM spare_pairings sp
                        JOIN panels p ON p.id = sp.panel_id
                        JOIN spare_parts s ON s.id = sp.part_id
                        WHERE sp.id = ?
                        """,
                        (pairing["id"],),
                    ).fetchone()
                ),
                "current_pairing": self._pairing_list(conn, diorama_id),
                "message": (
                    f"领件成功：备件「{part_no}」已领走并锁定给灯片「{panel_name}」，"
                    "后续调件不会再移动该件"
                ),
            }
