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
        return {
            "diorama_id": diorama_id,
            "name": row["name"],
            "created_at": row["created_at"],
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
