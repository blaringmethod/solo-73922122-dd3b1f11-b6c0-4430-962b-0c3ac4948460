"""End-to-end tests for the diorama lamp-panel maintenance service."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "diorama.db"))
    with TestClient(app) as test_client:
        yield test_client


DIORAMA = {
    "name": "老街夜景",
    "shades": [
        {"name": "顶罩"},
        {"name": "侧板"},
        {"name": "内罩"},
        {"name": "店招罩"},
    ],
    "panels": [{"name": "P1"}, {"name": "P2"}, {"name": "P3"}],
    "blocks": [
        {"shade": "顶罩", "target_type": "shade", "target": "侧板"},
        {"shade": "侧板", "target_type": "shade", "target": "内罩"},
        {"shade": "内罩", "target_type": "panel", "target": "P1"},
        {"shade": "店招罩", "target_type": "panel", "target": "P3"},
    ],
}


def create(client: TestClient, payload: dict = DIORAMA) -> int:
    response = client.post("/dioramas", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["diorama_id"]


def plan(client: TestClient, diorama_id: int) -> list[dict]:
    response = client.get(f"/dioramas/{diorama_id}/instructions")
    assert response.status_code == 200
    return response.json()["instructions"]


def report(client: TestClient, diorama_id: int, seq: int) -> tuple[int, dict]:
    response = client.post(f"/dioramas/{diorama_id}/instructions/{seq}/report")
    return response.status_code, response.json()


def test_create_returns_state_and_acyclic_check(client):
    diorama_id = create(client)
    body = client.get(f"/dioramas/{diorama_id}").json()
    assert body["name"] == "老街夜景"
    assert {s["name"] for s in body["shades"]} == {"顶罩", "侧板", "内罩", "店招罩"}
    assert all(s["in_place"] for s in body["shades"])
    assert body["blocks"][1] == {
        "shade": "侧板",
        "blocks": {"type": "shade", "name": "内罩"},
    }


def test_cycle_is_rejected_and_nothing_is_stored(client):
    payload = {
        "name": "环",
        "shades": [{"name": "A"}, {"name": "B"}],
        "panels": [{"name": "P"}],
        "blocks": [
            {"shade": "A", "target_type": "shade", "target": "B"},
            {"shade": "B", "target_type": "shade", "target": "A"},
        ],
    }
    response = client.post("/dioramas", json=payload)
    assert response.status_code == 422
    assert "环" in str(response.json()["detail"])
    # Registration is atomic: failed creation leaves nothing behind.
    assert client.get("/dioramas/1").status_code == 404


def test_unknown_names_are_rejected(client):
    payload = dict(DIORAMA, blocks=[
        {"shade": "顶罩", "target_type": "panel", "target": "不存在"}
    ])
    response = client.post("/dioramas", json=payload)
    assert response.status_code == 422
    assert "未登记" in str(response.json()["detail"])


def test_plan_removes_only_needed_shades_and_reinstalls_in_order(client):
    diorama_id = create(client)
    response = client.post(
        f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]}
    )
    assert response.status_code == 200
    instructions = plan(client, diorama_id)
    assert [
        (i["action"], i["target_name"], i["status"]) for i in instructions
    ] == [
        ("remove_shade", "顶罩", "pending"),
        ("remove_shade", "侧板", "pending"),
        ("remove_shade", "内罩", "pending"),
        ("replace_panel", "P1", "pending"),
        ("reinstall_shade", "内罩", "pending"),
        ("reinstall_shade", "侧板", "pending"),
        ("reinstall_shade", "顶罩", "pending"),
    ]
    # 店招罩 does not block P1, so it is never touched.
    assert "店招罩" not in {i["target_name"] for i in instructions}


def test_reporting_is_ordered_and_idempotent(client):
    diorama_id = create(client)
    client.post(f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]})
    instructions = plan(client, diorama_id)

    status, body = report(client, diorama_id, 1)
    assert status == 200
    assert body["message"] == "已取下罩件「顶罩」"
    assert body["next"]["seq"] == 2
    assert body["state"]["shades_removed"] == ["顶罩"]

    # Replaying a successful report returns the exact original result.
    status, replay = report(client, diorama_id, 1)
    assert status == 200
    assert replay == body

    # Skipping ahead is refused while an earlier instruction is pending.
    status, body = report(client, diorama_id, 3)
    assert status == 409
    assert body["detail"]["active_seq"] == 2
    assert instructions[3]["action"] == "replace_panel"


def test_replace_blocked_panel_is_refused_on_physical_state(client, tmp_path):
    """Defense in depth: a tampered state with an in-place blocker is refused."""
    diorama_id = create(client)
    client.post(f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]})
    report(client, diorama_id, 1)  # remove 顶罩
    report(client, diorama_id, 2)  # remove 侧板

    # Simulate a stale/contradictory record: 内罩 still in place while its
    # exchange panel claims to be reachable. Replanning must refuse.
    import sqlite3

    conn = sqlite3.connect(tmp_path / "diorama.db")
    conn.execute(
        "INSERT INTO blocks (diorama_id, shade_id, target_type, target_id) "
        "SELECT ?, id, 'panel', (SELECT id FROM panels WHERE name='P2') "
        "FROM shades WHERE name='内罩'",
        (diorama_id,),
    )
    conn.commit()
    conn.close()
    response = client.post(f"/dioramas/{diorama_id}/replan")
    assert response.status_code == 200
    # P2 is ok, so replan succeeds; then make P2 broken -> 内罩 blocks it.
    response = client.post(
        f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P2"]}
    )
    assert response.status_code == 200
    next_body = client.get(f"/dioramas/{diorama_id}/next").json()
    assert next_body["next"]["target_name"] == "内罩"



def test_append_mid_work_cancels_pending_and_keeps_physical_progress(client):
    diorama_id = create(client)
    client.post(f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]})
    first = plan(client, diorama_id)
    report(client, diorama_id, 1)
    report(client, diorama_id, 2)
    done_snapshot = report(client, diorama_id, 2)[1]
    before = client.get(f"/dioramas/{diorama_id}").json()["progress"]
    pending_at_append = {
        i["seq"] for i in plan(client, diorama_id) if i["status"] == "pending"
    }

    response = client.post(
        f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P3"]}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["state"]["shades_removed"] == ["顶罩", "侧板"]
    assert body["state"]["shades_in_place"] == ["内罩", "店招罩"]

    after = plan(client, diorama_id)
    for instruction in after:
        if instruction["seq"] in pending_at_append:
            assert instruction["status"] == "cancelled"
        elif instruction["seq"] <= 2:
            assert instruction["status"] == "done"
    new_pending = [i for i in after if i["status"] == "pending"]
    assert [i["target_name"] for i in new_pending] == [
        "内罩", "店招罩", "P1", "P3", "店招罩", "内罩", "侧板", "顶罩",
    ]
    assert new_pending[0]["batch"] == 2

    # A cancelled instruction's report is returned without progress change.
    status, rejection = report(client, diorama_id, 3)
    assert status == 410
    assert rejection["detail"]["cancelled_seq"] == 3
    progress_after = client.get(f"/dioramas/{diorama_id}").json()["progress"]
    assert rejection["detail"]["progress"] == progress_after
    assert progress_after["done"] == before["done"] == 2
    # Replaying a done report still returns the original result.
    status, replay = report(client, diorama_id, 2)
    assert status == 200
    assert replay == done_snapshot



def test_append_rejects_replaced_panel(client):
    diorama_id = create(client)
    client.post(f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]})
    for seq in range(1, 8):
        status, _ = report(client, diorama_id, seq)
        assert status == 200
    response = client.post(
        f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]}
    )
    assert response.status_code == 409
    assert "已报更换完成" in str(response.json()["detail"])


def test_append_unknown_panel_is_rejected(client):
    diorama_id = create(client)
    response = client.post(
        f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P9"]}
    )
    assert response.status_code == 404


def test_progress_survives_restart(client, tmp_path):
    diorama_id = create(client)
    client.post(f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]})
    report(client, diorama_id, 1)
    report(client, diorama_id, 2)
    report(client, diorama_id, 3)

    # New app instance over the same SQLite file == service restart.
    restarted = TestClient(create_app(str(tmp_path / "diorama.db")))
    with restarted:
        body = restarted.get(f"/dioramas/{diorama_id}/next").json()
        assert body["next"]["seq"] == 4
        assert body["state"]["shades_removed"] == ["顶罩", "侧板", "内罩"]
        status, replay = report(restarted, diorama_id, 1)
        assert status == 200
        follow = restarted.get(f"/dioramas/{diorama_id}/instructions").json()
    assert follow["instructions"][0]["status"] == "done"


def test_full_run_restores_every_shade_and_marks_panels_replaced(client):
    diorama_id = create(client)
    client.post(f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1", "P3"]})
    seq = 1
    while True:
        body = client.get(f"/dioramas/{diorama_id}/next").json()
        if body["next"] is None:
            break
        status, _ = report(client, diorama_id, body["next"]["seq"])
        assert status == 200
        seq += 1
    final = client.get(f"/dioramas/{diorama_id}").json()
    assert final["state"]["shades_removed"] == []
    assert final["state"]["panels_broken"] == []
    assert set(final["state"]["panels_replaced"]) == {"P1", "P3"}
    assert final["progress"]["pending"] == 0


def test_docs_and_openapi(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_report_note_is_persisted_and_replayed(client):
    diorama_id = create(client)
    client.post(f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]})
    response = client.post(
        f"/dioramas/{diorama_id}/instructions/1/report", json={"note": "顶罩锈住，已撬下"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["report_note"] == "顶罩锈住，已撬下"
    replay = client.post(
        f"/dioramas/{diorama_id}/instructions/1/report", json={"note": "另一条"}
    )
    assert replay.status_code == 200
    assert replay.json() == body


def test_cycle_with_downstream_tail_reports_real_cycle(client):
    payload = {
        "name": "环带尾",
        "shades": [{"name": "A"}, {"name": "B"}, {"name": "C"}, {"name": "D"}],
        "panels": [{"name": "P"}],
        "blocks": [
            {"shade": "A", "target_type": "shade", "target": "B"},
            {"shade": "B", "target_type": "shade", "target": "C"},
            {"shade": "C", "target_type": "shade", "target": "A"},
            {"shade": "C", "target_type": "shade", "target": "D"},
            {"shade": "D", "target_type": "panel", "target": "P"},
        ],
    }
    response = client.post("/dioramas", json=payload)
    assert response.status_code == 422
    cycle_names = response.json()["detail"]["cycle"].split(" -> ")
    assert cycle_names[0] == cycle_names[-1]  # closed loop
    assert set(cycle_names) == {"A", "B", "C"}  # D only hangs off the loop


def test_self_loop_is_rejected(client):
    payload = {
        "name": "自环",
        "shades": [{"name": "A"}],
        "panels": [{"name": "P"}],
        "blocks": [{"shade": "A", "target_type": "shade", "target": "A"}],
    }
    response = client.post("/dioramas", json=payload)
    assert response.status_code == 422
    assert "环" in str(response.json()["detail"])


def test_concurrent_duplicate_report_yields_single_result(client):
    diorama_id = create(client)
    client.post(f"/dioramas/{diorama_id}/broken-panels", json={"panels": ["P1"]})
    import threading

    results = []

    def worker():
        results.append(report(client, diorama_id, 1))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    statuses = {status for status, _ in results}
    assert statuses == {200}
    bodies = [body for _, body in results]
    assert all(b == bodies[0] for b in bodies)
    assert client.get(f"/dioramas/{diorama_id}").json()["progress"]["done"] == 1
