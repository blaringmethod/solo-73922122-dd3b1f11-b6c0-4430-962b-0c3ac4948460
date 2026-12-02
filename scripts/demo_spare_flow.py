#!/usr/bin/env python3
"""End-to-end demo for the spare-parts allocation feature.

Walks the exact story from the task:

  * one diorama with four lamp panels;
  * a spare table that starts with one universal part ``A``;
  * incremental broken-panel registration + 申领;
  * repeated 缺料 (shortage) with the original pairing kept;
  * 逐枚补登 dedicated spares and explicit 调件, each moving exactly one
    old pair along a relay (multi-step reassignment, minimal changes);
  * claiming with a STALE old serial number -> 409 with current pairing;
  * correct 领件, idempotent replay, locked pairs never move;
  * 换片报工 picking up the 领件记录 for every panel.

Run against the in-process TestClient (default, isolated temp DB):

    python3 scripts/demo_spare_flow.py

Or against a service started with Docker Compose / uvicorn:

    python3 scripts/demo_spare_flow.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

# Allow ``python3 scripts/demo_spare_flow.py`` from the repository root.
sys_path_root = str(Path(__file__).resolve().parent.parent)
import sys

if sys_path_root not in sys.path:
    sys.path.insert(0, sys_path_root)

EXPECTED_FINAL = {"P1": "B", "P2": "C", "P3": "D", "P4": "A"}


class DemoRunner:
    def __init__(self, base_url: str | None, db_path: str | None) -> None:
        self.base_url = base_url
        self._client = None
        self._temp_db = None
        if base_url:
            import httpx

            self._client = httpx.Client(base_url=base_url, timeout=10)
        else:
            from fastapi.testclient import TestClient

            from app.main import create_app

            if db_path is None:
                self._temp_db = tempfile.NamedTemporaryFile(
                    prefix="spare-demo-", suffix=".db", delete=False
                )
                db_path = self._temp_db.name
            self._app = create_app(db_path)
            self._client = TestClient(self._app)
            self._client.__enter__()
        self.failures: list[str] = []

    def close(self) -> None:
        if self.base_url:
            self._client.close()
        else:
            self._client.__exit__(None, None, None)
            if self._temp_db is not None:
                Path(self._temp_db.name).unlink(missing_ok=True)

    def call(self, method: str, path: str, body: dict | None = None):
        label = f"{method} {path}"
        if body is not None:
            import json

            label += "  " + json.dumps(body, ensure_ascii=False)
        print(f"\n→ {label}")
        resp = self._client.request(method, path, json=body)
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text}
        print(f"← {resp.status_code}")
        return resp.status_code, data

    def check(self, condition: bool, message: str) -> None:
        mark = "PASS" if condition else "FAIL"
        print(f"  [{mark}] {message}")
        if not condition:
            self.failures.append(message)

    def pairing_map(self, data: dict) -> dict[str, str]:
        items = data.get("pairing") or data.get("current_pairing") or []
        return {item["panel"]: item["part_no"] for item in items}

    def run(self) -> int:
        c = self.call
        check = self.check

        print("=" * 78)
        print("备件配发全流程演示：多步调件 + 拿旧号领件 + 报工查领件")
        print("=" * 78)

        status, body = c("POST", "/dioramas", {
            "name": "备件演练·多步调件",
            "shades": [{"name": "检修台罩"}],
            "panels": [{"name": n} for n in ("P1", "P2", "P3", "P4")],
            "blocks": [],
        })
        check(status == 201, "录入景观（4 片灯片、无遮挡）")
        did = body["diorama_id"]
        check(body["spare_table_enabled"] is False, "新景观默认未启用备件表")

        # 1) Register the spare table with a single universal flexible part A.
        status, body = c("POST", f"/dioramas/{did}/spare-table", {
            "parts": [{"part_no": "A", "panels": ["P1", "P2", "P3", "P4"]}],
        })
        check(status == 201, "登记备件表：A 可替换 P1-P4")
        check(body["summary"]["parts"] == 1, "备件表含 1 枚备件")

        # 2) P1 breaks and is 申领 -> A is preconfigured.
        c("POST", f"/dioramas/{did}/broken-panels", {"panels": ["P1"]})
        status, body = c("POST", f"/dioramas/{did}/spare-allocations", {"panel": "P1"})
        check(status == 200 and body["part_no"] == "A", "申领 P1 返回预配备件号 A")
        check(body["changed_count"] == 0, "首次配对无需改动旧配对")

        # 3) P2 breaks; 申领 P2 with only A -> shortage, old pairing kept.
        c("POST", f"/dioramas/{did}/broken-panels", {"panels": ["P2"]})
        status, body = c("POST", f"/dioramas/{did}/spare-allocations", {"panel": "P2"})
        detail = body.get("detail", {})
        check(status == 409 and detail.get("error") == "shortage", "P2 申领配不齐 -> 409 缺料")
        check(detail.get("missing_panels") == ["P2"], "缺料明细指出 P2")
        check(self.pairing_map(detail) == {"P1": "A"}, "原配对照留：当前配对仍是 P1-A")

        # 4) Register dedicated B for P1, then explicit 调件 -> relay step 1.
        status, _ = c("POST", f"/dioramas/{did}/spare-parts",
                      {"part_no": "B", "panel": "P1"})
        check(status == 201, "逐枚补登专用备件 B（兼容 P1）")
        status, body = c("POST", f"/dioramas/{did}/spare-reassign", {
            "note": "给追加的 P2 腾 A"})
        check(status == 200, "调件 #1 成功")
        check(body["changed_count"] == 1, "调件 #1 只改动 1 对旧配对（最小）")
        moved = [(x["panel"], x["old_part_no"], x["new_part_no"]) for x in body["reassigned"]]
        check(moved == [("P1", "A", "B")], f"调件 #1 变动为 P1: A→B（实际 {moved}）")
        check(self.pairing_map(body) == {"P1": "B", "P2": "A"},
              "调件 #1 后配对 P1-B / P2-A（A 腾给 P2）")

        # 5) P3 chain: shortage again, add C(P2), reassign -> relay step 2.
        c("POST", f"/dioramas/{did}/broken-panels", {"panels": ["P3"]})
        status, body = c("POST", f"/dioramas/{did}/spare-allocations", {"panel": "P3"})
        check(status == 409 and body["detail"].get("missing_panels") == ["P3"],
              "P3 申领缺料（A 已配 P2，P2 无替代）")
        status, _ = c("POST", f"/dioramas/{did}/spare-parts",
                      {"part_no": "C", "panel": "P2"})
        check(status == 201, "逐枚补登专用备件 C（兼容 P2）")
        status, body = c("POST", f"/dioramas/{did}/spare-reassign", {})
        check(body["changed_count"] == 1, "调件 #2 只改动 1 对旧配对")
        moved = [(x["panel"], x["old_part_no"], x["new_part_no"]) for x in body["reassigned"]]
        check(moved == [("P2", "A", "C")], f"调件 #2 变动为 P2: A→C（实际 {moved}）")
        check(self.pairing_map(body) == {"P1": "B", "P2": "C", "P3": "A"},
              "调件 #2 后配对 P1-B / P2-C / P3-A")

        # 6) P4 chain: shortage, add D(P3), reassign -> relay step 3.
        c("POST", f"/dioramas/{did}/broken-panels", {"panels": ["P4"]})
        status, body = c("POST", f"/dioramas/{did}/spare-allocations", {"panel": "P4"})
        check(status == 409 and body["detail"].get("missing_panels") == ["P4"],
              "P4 申领缺料（A 已配 P3，P3 无替代）")
        status, _ = c("POST", f"/dioramas/{did}/spare-parts",
                      {"part_no": "D", "panel": "P3"})
        check(status == 201, "逐枚补登专用备件 D（兼容 P3）")
        status, body = c("POST", f"/dioramas/{did}/spare-reassign", {})
        check(body["changed_count"] == 1, "调件 #3 只改动 1 对旧配对")
        moved = [(x["panel"], x["old_part_no"], x["new_part_no"]) for x in body["reassigned"]]
        check(moved == [("P3", "A", "D")], f"调件 #3 变动为 P3: A→D（实际 {moved}）")
        final_pairing = self.pairing_map(body)
        check(final_pairing == EXPECTED_FINAL, f"三步调件后最终配对 {EXPECTED_FINAL}（实际 {final_pairing}）")

        # 7) Claim with the OLD serial A for P3 (P3 now pairs D) -> rejected.
        status, body = c("POST", f"/dioramas/{did}/spare-claims",
                          {"panel": "P3", "part_no": "A", "note": "按旧号来领"})
        check(status == 409 and body["detail"]["error"] == "pair_mismatch",
              "拿旧号 A 领 P3 被退回 409")
        d = body["detail"]
        check(d["panel_pairing"]["part_no"] == "D", "退回响应给出 P3 当前配对 D")
        check(self.pairing_map(d) == EXPECTED_FINAL, "退回响应携带完整当前配对")

        # 8) Correct claims (interleaved order deliberately P3,P4,P1,P2).
        for panel, part in [("P3", "D"), ("P4", "A"), ("P1", "B"), ("P2", "C")]:
            status, body = c("POST", f"/dioramas/{did}/spare-claims",
                             {"panel": panel, "part_no": part})
            check(status == 200 and body["claim"]["part_no"] == part,
                  f"领件 {panel}+{part} 成功并生成领件记录 seq={body['claim']['seq']}")

        # 9) Reassign after all claims: every pair is locked -> zero moves.
        status, body = c("POST", f"/dioramas/{did}/spare-reassign", {})
        check(status == 200 and body["changed_count"] == 0,
              "全部领走后再调件：0 变动（已领件锁定给原灯片）")
        check(all(item["status"] == "claimed" for item in body["pairing"]),
              "所有配对状态均为 claimed")

        # 10) Another stale number: P1 with its very first serial A -> reject.
        status, body = c("POST", f"/dioramas/{did}/spare-claims",
                          {"panel": "P1", "part_no": "A"})
        check(status == 409 and body["detail"]["panel_pairing"]["part_no"] == "B",
              "P1 拿最早旧号 A 领件仍被退回，并提示当前配对 B")

        # 11) Duplicate correct claim replays the original record.
        status, first = c("POST", f"/dioramas/{did}/spare-claims",
                          {"panel": "P1", "part_no": "B"})
        check(status == 200 and first["idempotent"] is True, "重复领件幂等返回原记录")
        status, table = c("GET", f"/dioramas/{did}/spare-table")
        check(status == 200 and table["summary"]["claim_records"] == 4,
              "备件表视图中恰有 4 条领件记录（重复领件不新增）")
        seqs = [e["seq"] for e in table["ledger"]]
        check(seqs == sorted(seqs) and len(seqs) == len(set(seqs)),
              f"入账流水 seq 单调唯一：{seqs}")

        # 12) Work reports: every replace_panel instruction finds its claim.
        reported = {}
        while True:
            status, body = c("GET", f"/dioramas/{did}/next")
            nxt = body["next"]
            if nxt is None:
                break
            status, report = c("POST",
                               f"/dioramas/{did}/instructions/{nxt['seq']}/report")
            claim = report.get("spare_claim")
            reported[nxt["target_name"]] = (
                status, claim["part_no"] if claim else None,
                report.get("spare_table_enabled"),
            )
        for panel, part in EXPECTED_FINAL.items():
            check(reported.get(panel) == (200, part, True),
                  f"换片报工 {panel} 查到领件记录 {part}（实际 {reported.get(panel)}）")

        status, final = c("GET", f"/dioramas/{did}")
        check(set(final["state"]["panels_replaced"]) == set(EXPECTED_FINAL),
              "四片灯片全部报更换完成")
        check(final["spare_table_enabled"] is True, "景观详情标记备件表已启用")

        print("\n" + "=" * 78)
        if self.failures:
            print(f"DEMO FAILED: {len(self.failures)} check(s) failed")
            for msg in self.failures:
                print(f"  - {msg}")
            return 1
        print("DEMO OK: 多步调件 / 缺料留原配 / 旧号退回 / 锁定 / 报工查领件 全部验证通过")
        print("=" * 78)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=None,
                        help="Live service base URL, e.g. http://127.0.0.1:8000")
    parser.add_argument("--db", default=None, help="SQLite path for TestClient mode")
    args = parser.parse_args()
    runner = DemoRunner(args.base_url, args.db)
    try:
        return runner.run()
    finally:
        runner.close()


if __name__ == "__main__":
    raise SystemExit(main())
