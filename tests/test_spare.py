"""Tests for the spare-parts allocation subsystem (备件配发 / 调件 / 领件).

Covers every rule from the task:
  * one spare table per diorama with unique serials + compatible panels;
  * 申领 returns a preconfigured part number;
  * 1:1 matching, minimum number of changed old pairs (checked against a
    brute-force enumerator on random graphs);
  * shortage -> 409 缺料, original pairing untouched, request retained;
  * 领件 verifies panel+serial and returns the current pairing on mismatch;
  * claimed parts are locked and never moved by later 调件;
  * interleaved 申领 / 调件 / 领件 sequences keep all invariants and stay
    optimal relative to the pairing before each rematch;
  * replace-panel reports find the claim record, also after append+replan;
  * state survives restart; non-enabled dioramas keep the original flow.
"""

from __future__ import annotations

import random
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.spare import MatchingImpossible, minimum_change_matching


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "diorama.db"))
    with TestClient(app) as test_client:
        yield test_client


def create_diorama(
    client: TestClient,
    panels: list[str] | None = None,
    shades: list[str] | None = None,
    blocks: list[dict] | None = None,
    name: str = "备件测试景观",
) -> int:
    payload = {
        "name": name,
        "shades": [{"name": n} for n in (shades or ["罩A"])],
        "panels": [{"name": n} for n in (panels or ["P1", "P2", "P3"])],
        "blocks": blocks or [],
    }
    response = client.post("/dioramas", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["diorama_id"]


def table(client: TestClient, did: int) -> dict:
    response = client.get(f"/dioramas/{did}/spare-table")
    assert response.status_code == 200, response.text
    return response.json()


def pairing_map(view: dict) -> dict[str, str]:
    items = view.get("pairing") or view.get("current_pairing") or []
    return {item["panel"]: item["part_no"] for item in items}


def brute_min_moves(
    demand: list[str],
    compatible: dict[str, set[str]],
    all_parts: list[str],
    current: dict[str, str],
    locked: dict[str, str] | None = None,
) -> int | None:
    """Exact minimum number of moved old pairs over all 1:1 matchings."""
    locked = locked or {}
    free_panels = [p for p in demand if p not in locked]
    locked_parts = set(locked.values())
    free_parts = [s for s in all_parts if s not in locked_parts]
    best: int | None = None

    def backtrack(i: int, used: set[str], assignment: dict[str, str], moves: int) -> None:
        nonlocal best
        if best is not None and moves >= best:
            return
        if i == len(free_panels):
            best = moves
            return
        panel = free_panels[i]
        for part in sorted(compatible.get(panel, set())):
            if part not in free_parts or part in used:
                continue
            old = current.get(panel)
            added = 1 if old is not None and old != part else 0
            assignment[panel] = part
            backtrack(i + 1, used | {part}, assignment, moves + added)
            assignment.pop(panel, None)

    backtrack(0, set(), {}, 0)
    return best


# ----------------------------------------------------------------- engine unit
def test_engine_matches_bruteforce_on_random_graphs():
    rng = random.Random(20261202)
    for seed in range(40):
        r = random.Random(seed)
        n_panels = r.randint(1, 5)
        n_parts = r.randint(1, 7)
        panel_ids = list(range(1, n_panels + 1))
        part_ids = list(range(100, 100 + n_parts))
        compatible = {
            pid: {sid for sid in part_ids if r.random() < 0.45}
            for pid in panel_ids
        }
        # Give every panel a chance at at least one edge sometimes.
        for pid in panel_ids:
            if not compatible[pid] and part_ids:
                compatible[pid] = {r.choice(part_ids)}

        # A random current provisional pairing (partial, 1:1).
        current: dict[int, int] = {}
        chosen_parts: set[int] = set()
        for pid in panel_ids:
            if r.random() < 0.6:
                candidates = [s for s in compatible[pid] if s not in chosen_parts]
                if candidates:
                    sid = r.choice(candidates)
                    current[pid] = sid
                    chosen_parts.add(sid)
        # Random claimed locks among current pairs.
        locked = {
            pid: sid
            for pid, sid in current.items()
            if r.random() < 0.3
        }
        demand = panel_ids[:]
        try:
            result = minimum_change_matching(
                demand, compatible, part_ids, current, locked
            )
        except MatchingImpossible:
            # Brute force must also find no full matching.
            name_compat = {
                f"P{pid}": {f"S{sid}" for sid in edges}
                for pid, edges in compatible.items()
            }
            best = brute_min_moves(
                [f"P{pid}" for pid in demand],
                name_compat,
                [f"S{sid}" for sid in part_ids],
                {f"P{p}": f"S{s}" for p, s in current.items()},
                {f"P{p}": f"S{s}" for p, s in locked.items()},
            )
            assert best is None, f"seed {seed}: engine gave up but brute found one"
            continue

        # Invariants of the returned matching.
        assert set(result.mapping) == set(demand)
        used_parts = set(result.mapping.values())
        assert len(used_parts) == len(demand), "parts must be 1:1"
        for pid, sid in result.mapping.items():
            assert sid in compatible[pid], "pair must respect compatibility"
        for pid, sid in locked.items():
            if pid in demand:
                assert result.mapping[pid] == sid, "locked pair must be fixed"

        name_compat = {
            f"P{pid}": {f"S{sid}" for sid in edges}
            for pid, edges in compatible.items()
        }
        best = brute_min_moves(
            [f"P{pid}" for pid in demand],
            name_compat,
            [f"S{sid}" for sid in part_ids],
            {f"P{p}": f"S{s}" for p, s in current.items()},
            {f"P{p}": f"S{s}" for p, s in locked.items()},
        )
        assert best is not None
        assert result.moved_count == best, (
            f"seed {seed}: moved={result.moved_count} brute={best} "
            f"current={current} locked={locked} mapping={result.mapping}"
        )


def test_engine_forces_swap_for_relay_chain():
    # P1 initially holds universal A; P2 can only use A; new B serves P1.
    compatible = {1: {10, 11}, 2: {10}}
    current = {1: 10}
    result = minimum_change_matching([1, 2], compatible, [10, 11], current)
    assert result.mapping == {1: 11, 2: 10}
    assert result.moved_count == 1
    assert [c.panel_id for c in result.changes if c.kind == "moved"] == [1]


# ------------------------------------------------------------- registration
def test_register_spare_table_and_view(client):
    did = create_diorama(client, panels=["P1", "P2"])
    response = client.post(
        f"/dioramas/{did}/spare-table",
        json={"parts": [
            {"part_no": "BJ-01", "panel": "P1"},
            {"part_no": "BJ-02", "panels": ["P1", "P2"]},
        ]},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["summary"]["parts"] == 2
    assert body["ledger"][0]["kind"] == "register"

    view = table(client, did)
    assert {p["part_no"] for p in view["parts"]} == {"BJ-01", "BJ-02"}
    bj02 = next(p for p in view["parts"] if p["part_no"] == "BJ-02")
    assert set(bj02["compatible_panels"]) == {"P1", "P2"}
    assert view["enabled"] is True

    # Alternative route naming works too.
    assert client.get(f"/dioramas/{did}/spare-tables").status_code == 200


def test_duplicate_part_no_is_rejected_atomically(client):
    did = create_diorama(client)
    client.post(f"/dioramas/{did}/spare-table",
               json={"parts": [{"part_no": "DUP", "panel": "P1"}]})
    response = client.post(
        f"/dioramas/{did}/spare-table",
        json={"parts": [{"part_no": "DUP", "panel": "P2"}]},
    )
    assert response.status_code == 409
    assert "唯一编号" in str(response.json()["detail"])
    view = table(client, did)
    assert len(view["parts"]) == 1  # the rejected batch added nothing


def test_duplicate_part_in_same_batch_is_422(client):
    did = create_diorama(client)
    response = client.post(
        f"/dioramas/{did}/spare-table",
        json={"parts": [
            {"part_no": "X", "panel": "P1"},
            {"part_no": "X", "panel": "P2"},
        ]},
    )
    assert response.status_code == 422
    assert client.get(f"/dioramas/{did}/spare-table").status_code == 404


def test_unknown_compatible_panel_is_rejected(client):
    did = create_diorama(client, panels=["P1"])
    response = client.post(
        f"/dioramas/{did}/spare-table",
        json={"parts": [{"part_no": "X", "panel": "P9"}]},
    )
    assert response.status_code == 422
    assert "P9" in str(response.json()["detail"])
    assert client.get(f"/dioramas/{did}/spare-table").status_code == 404


def test_part_without_compatible_panel_is_rejected(client):
    did = create_diorama(client)
    response = client.post(
        f"/dioramas/{did}/spare-table", json={"parts": [{"part_no": "X"}]}
    )
    assert response.status_code == 422


def test_single_part_endpoint_adds_piece(client):
    did = create_diorama(client)
    response = client.post(
        f"/dioramas/{did}/spare-parts",
        json={"part_no": "ONE", "panel": "P1"},
    )
    assert response.status_code == 201
    assert table(client, did)["parts"][0]["part_no"] == "ONE"


def test_spare_endpoints_absent_for_disabled_diorama(client):
    did = create_diorama(client)
    assert client.get(f"/dioramas/{did}/spare-table").status_code == 404
    assert client.post(f"/dioramas/{did}/spare-allocations",
                       json={"panel": "P1"}).status_code == 404
    assert client.post(f"/dioramas/{did}/spare-reassign", json={}).status_code == 404
    assert client.post(f"/dioramas/{did}/spare-claims",
                       json={"panel": "P1", "part_no": "X"}).status_code == 404
    # The original flow is untouched.
    response = client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1"]})
    assert response.status_code == 200
    nxt = client.get(f"/dioramas/{did}/next").json()["next"]
    assert nxt["action"] == "replace_panel"
    assert client.get(f"/dioramas/{did}").json()["spare_table_enabled"] is False


# ------------------------------------------------------------- allocation
def test_allocate_returns_preconfigured_part(client):
    did = create_diorama(client, panels=["P1"])
    client.post(f"/dioramas/{did}/spare-table",
                json={"parts": [{"part_no": "SP-1", "panel": "P1"}]})
    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1"]})
    response = client.post(f"/dioramas/{did}/spare-allocations",
                           json={"panel": "P1"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["part_no"] == "SP-1"
    assert body["allocation"]["status"] == "allocated"
    assert body["entry_seq"] == 2  # register = seq 1, allocate = seq 2
    view = table(client, did)
    assert pairing_map(view) == {"P1": "SP-1"}
    assert len(view["requests"]) == 1


def test_allocate_requires_broken_panel(client):
    did = create_diorama(client, panels=["P1"])
    client.post(f"/dioramas/{did}/spare-table",
                json={"parts": [{"part_no": "SP-1", "panel": "P1"}]})
    response = client.post(f"/dioramas/{did}/spare-allocations",
                           json={"panel": "P1"})
    assert response.status_code == 409
    assert "待换" in str(response.json()["detail"])


def test_allocate_unknown_panel_404(client):
    did = create_diorama(client)
    client.post(f"/dioramas/{did}/spare-table",
                json={"parts": [{"part_no": "SP", "panel": "P1"}]})
    response = client.post(f"/dioramas/{did}/spare-allocations",
                           json={"panel": "NOPE"})
    assert response.status_code == 404


def test_shortage_keeps_original_pairing_and_pending_request_then_reassign(client):
    did = create_diorama(client, panels=["P1", "P2"])
    client.post(f"/dioramas/{did}/spare-table",
                json={"parts": [{"part_no": "A", "panels": ["P1", "P2"]}]})
    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1", "P2"]})

    # P1 takes the only universal part A.
    r = client.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P1"})
    assert r.status_code == 200 and r.json()["part_no"] == "A"

    # P2 cannot be covered: shortage, old pairing untouched.
    r = client.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P2"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "shortage"
    assert detail["missing_panels"] == ["P2"]
    assert pairing_map(detail) == {"P1": "A"}

    # The failed 申领 is still retained as a pending request.
    view = table(client, did)
    assert {req["panel"] for req in view["requests"]} == {"P1", "P2"}

    # Add a dedicated part for P1 and run 调件: minimal relay move.
    assert client.post(f"/dioramas/{did}/spare-parts",
                       json={"part_no": "B", "panel": "P1"}).status_code == 201
    r = client.post(f"/dioramas/{did}/spare-reassign", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["changed_count"] == 1
    assert [(x["panel"], x["old_part_no"], x["new_part_no"])
            for x in body["reassigned"]] == [("P1", "A", "B")]
    assert pairing_map(body) == {"P1": "B", "P2": "A"}


# ------------------------------------------------------------------- claims
def test_claim_mismatch_returns_current_pairing_and_then_succeeds(client):
    did = create_diorama(client, panels=["P1", "P2"])
    client.post(f"/dioramas/{did}/spare-table", json={"parts": [
        {"part_no": "A", "panels": ["P1", "P2"]},
        {"part_no": "B", "panel": "P1"},
    ]})
    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1", "P2"]})
    client.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P1"})
    client.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P2"})
    # Optimal: P1-B (dedicated), P2-A.
    view = table(client, did)
    assert pairing_map(view) == {"P1": "B", "P2": "A"}

    # Stale/wrong serial for P1 -> rejected with the current mapping.
    r = client.post(f"/dioramas/{did}/spare-claims",
                    json={"panel": "P1", "part_no": "A"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "pair_mismatch"
    assert detail["panel_pairing"]["part_no"] == "B"
    assert pairing_map(detail) == {"P1": "B", "P2": "A"}

    # Correct claim works and is recorded.
    r = client.post(f"/dioramas/{did}/spare-claims",
                    json={"panel": "P1", "part_no": "B", "note": "师傅领走"})
    assert r.status_code == 200, r.text
    claim = r.json()["claim"]
    assert claim["panel"] == "P1" and claim["part_no"] == "B"
    assert claim["note"] == "师傅领走"
    claims = client.get(f"/dioramas/{did}/spare-claims").json()["claims"]
    assert [c["part_no"] for c in claims] == ["B"]

    # Repeating the same claim replays the original record.
    r2 = client.post(f"/dioramas/{did}/spare-claims",
                     json={"panel": "P1", "part_no": "B"})
    assert r2.status_code == 200
    assert r2.json()["idempotent"] is True
    assert r2.json()["claim"]["claim_id"] == claim["claim_id"]
    assert len(client.get(f"/dioramas/{did}/spare-claims").json()["claims"]) == 1


def test_claimed_pair_is_locked_from_reassignment(client):
    did = create_diorama(client, panels=["P1", "P2"])
    client.post(f"/dioramas/{did}/spare-table", json={"parts": [
        {"part_no": "A", "panels": ["P1", "P2"]},
        {"part_no": "B", "panel": "P1"},
        {"part_no": "C", "panel": "P2"},
    ]})
    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1", "P2"]})
    client.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P1"})
    # P1 picks A (tie-break prefers the lowest-ranked part).
    assert pairing_map(table(client, did))["P1"] == "A"
    # Claim P1/A -> locked.
    r = client.post(f"/dioramas/{did}/spare-claims",
                    json={"panel": "P1", "part_no": "A"})
    assert r.status_code == 200

    # P2 allocation: A is locked to P1 and P2's only other compat is C, so
    # the rematch keeps P1-A and assigns P2-C without moving the lock.
    r = client.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P2"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["part_no"] == "C"
    assert all(x["panel"] != "P1" for x in body["reassigned"])
    view = table(client, did)
    p1 = next(p for p in view["pairing"] if p["panel"] == "P1")
    assert p1["part_no"] == "A" and p1["status"] == "claimed"

    # Trying to claim the locked P1 with a different serial is rejected.
    r = client.post(f"/dioramas/{did}/spare-claims",
                    json={"panel": "P1", "part_no": "B"})
    assert r.status_code == 409
    assert r.json()["detail"]["panel_pairing"]["status"] == "claimed"


# --------------------------------------------- interleaved property sequence
def _random_interleaving(seed: int, tmp_path) -> None:
    db = tmp_path / f"interleave-{seed}.db"
    app = create_app(str(db))
    client = TestClient(app)
    client.__enter__()
    try:
        rng = random.Random(seed)
        panels = ["P1", "P2", "P3", "P4", "P5"]
        did = create_diorama(client, panels=panels, name=f"交错-{seed}")

        # Part pool with random compatibility; registered on demand.
        part_pool = []
        for i in range(8):
            k = rng.randint(1, 3)
            compat = rng.sample(panels, k)
            part_pool.append((f"S{i}", compat))
        # The table must exist before any spare operation; seed it with S0.
        first_no, first_compat = part_pool[0]
        r = client.post(f"/dioramas/{did}/spare-table", json={
            "parts": [{"part_no": first_no, "panel": first_compat[0],
                       "panels": first_compat[1:]}]})
        assert r.status_code == 201, r.text
        registered: set[str] = {first_no}
        broken: set[str] = set()
        observed_moves = 0
        observed_rejects = 0
        observed_claims = 0

        def snapshot() -> dict:
            return table(client, did)

        def assert_invariants(view: dict) -> None:
            pairs = view["pairing"]
            panel_names = [p["panel"] for p in pairs]
            part_nos = [p["part_no"] for p in pairs]
            assert len(panel_names) == len(set(panel_names)), "panel paired twice"
            assert len(part_nos) == len(set(part_nos)), "part paired twice"
            compat_of = {
                p["part_no"]: set(p["compatible_panels"]) for p in view["parts"]
            }
            for item in pairs:
                assert item["panel"] in compat_of[item["part_no"]], (
                    f"incompatible pair {item['panel']}-{item['part_no']}"
                )
            # Every previously claimed lock survives unchanged.
            for panel_name, part_no in claimed_locks.items():
                current = next((p for p in pairs if p["panel"] == panel_name), None)
                assert current is not None and current["part_no"] == part_no, (
                    f"claimed lock {panel_name}-{part_no} was moved"
                )
                assert current["status"] == "claimed"
            seqs = [e["seq"] for e in view["ledger"]]
            assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))

        claimed_locks: dict[str, str] = {}

        for step in range(70):
            op = rng.choices(
                ["break", "register", "allocate", "reassign", "claim", "stale_claim"],
                weights=[2, 2, 3, 2, 2, 2],
                k=1,
            )[0]

            if op == "break":
                candidates = [p for p in panels if p not in broken]
                if not candidates:
                    continue
                panel = rng.choice(candidates)
                r = client.post(f"/dioramas/{did}/broken-panels",
                                json={"panels": [panel]})
                assert r.status_code == 200, r.text
                broken.add(panel)

            elif op == "register":
                candidates = [p for p in part_pool if p[0] not in registered]
                if not candidates:
                    continue
                part_no, compat = rng.choice(candidates)
                r = client.post(f"/dioramas/{did}/spare-parts",
                                json={"part_no": part_no,
                                      "panel": compat[0],
                                      "panels": compat[1:]})
                assert r.status_code == 201, r.text
                registered.add(part_no)

            elif op in ("allocate", "reassign"):
                if op == "allocate":
                    candidates = sorted(broken)
                    if not candidates:
                        continue
                    panel = rng.choice(candidates)
                    before = snapshot()
                    r = client.post(f"/dioramas/{did}/spare-allocations",
                                    json={"panel": panel})
                else:
                    before = snapshot()
                    r = client.post(f"/dioramas/{did}/spare-reassign", json={})

                if r.status_code == 409:
                    detail = r.json()["detail"]
                    assert detail["error"] == "shortage"
                    # A failed rematch leaves the snapshot pairing intact.
                    assert pairing_map(detail) == pairing_map(before)
                    view = snapshot()
                    assert_invariants(view)
                    continue
                assert r.status_code == 200, r.text
                body = r.json()
                view = snapshot()
                assert_invariants(view)

                # Optimality vs the pairing that existed before this rematch.
                demand = sorted({req["panel"] for req in view["requests"]} & broken)
                compat: dict[str, set[str]] = {}
                for part in view["parts"]:
                    for name in part["compatible_panels"]:
                        compat.setdefault(name, set()).add(part["part_no"])
                current = pairing_map(before)
                locked = {
                    p["panel"]: p["part_no"]
                    for p in before["pairing"] if p["status"] == "claimed"
                }
                all_parts = [p["part_no"] for p in view["parts"]]
                best = brute_min_moves(demand, compat, all_parts, current, locked)
                assert best is not None, "service produced a match brute says impossible"
                assert body["changed_count"] == best, (
                    f"seed {seed} step {step} op {op}: "
                    f"changed={body['changed_count']} optimal={best}\n"
                    f"before={current} locked={locked} demand={demand}\n"
                    f"response={[(x['panel'], x['old_part_no'], x['new_part_no']) for x in body['reassigned']]}"
                )
                observed_moves += body["changed_count"]

            elif op == "claim":
                view = snapshot()
                open_pairs = [p for p in view["pairing"] if p["status"] == "allocated"]
                if not open_pairs:
                    continue
                pair = rng.choice(open_pairs)
                r = client.post(f"/dioramas/{did}/spare-claims",
                                json={"panel": pair["panel"], "part_no": pair["part_no"]})
                assert r.status_code == 200, r.text
                assert r.json()["idempotent"] is False
                claimed_locks[pair["panel"]] = pair["part_no"]
                observed_claims += 1
                assert_invariants(snapshot())

            elif op == "stale_claim":
                view = snapshot()
                if not view["pairing"] or not registered:
                    continue
                pair = rng.choice(view["pairing"])
                wrong = rng.choice(sorted(registered))
                if wrong == pair["part_no"]:
                    continue
                r = client.post(f"/dioramas/{did}/spare-claims",
                                json={"panel": pair["panel"], "part_no": wrong})
                assert r.status_code == 409
                detail = r.json()["detail"]
                assert detail["error"] == "pair_mismatch"
                assert pairing_map(detail) == pairing_map(view)
                observed_rejects += 1

        # Final global invariants (activity coverage is asserted across seeds).
        assert_invariants(snapshot())
        # Expose counters via attributes for the aggregate test.
        _random_interleaving.stats = getattr(_random_interleaving, "stats", {})
        stats = _random_interleaving.stats.setdefault(
            seed, {"moves": 0, "claims": 0, "rejects": 0}
        )
        stats.update(moves=observed_moves, claims=observed_claims,
                     rejects=observed_rejects)
    finally:
        client.__exit__(None, None, None)


def test_interleaved_reassign_and_claim_random_sequences(tmp_path):
    for seed in range(12):
        _random_interleaving(seed, tmp_path)
    stats = getattr(_random_interleaving, "stats", {})
    total_moves = sum(s["moves"] for s in stats.values())
    total_claims = sum(s["claims"] for s in stats.values())
    total_rejects = sum(s["rejects"] for s in stats.values())
    # The mesh interleaves 申领 / 调件 / 领件 / stale attempts and checks
    # every rematch against the brute-force optimum.  Congestion-driven moves
    # are guaranteed by the deterministic relay test below and by the engine
    # brute-force tests; here we require real claim/reject interleaving.
    assert total_claims > 0, f"no successful claims exercised: {stats}"
    assert total_rejects > 0, f"no stale-number rejections exercised: {stats}"
    # Moves may occur; when they do the per-step brute comparisons already
    # proved the service chose the minimum.  Record the count for the report.
    print(f"\n[random interleaving] seeds=12 moves={total_moves} "
          f"claims={total_claims} stale_rejects={total_rejects}")


def test_deterministic_interleaving_demo_chain(client):
    """The exact relay scenario from scripts/demo_spare_flow.py via HTTP."""
    did = create_diorama(client, panels=["P1", "P2", "P3", "P4"],
                         shades=["检修台罩"], name="确定性交错")
    client.post(f"/dioramas/{did}/spare-table",
               json={"parts": [{"part_no": "A", "panels": ["P1", "P2", "P3", "P4"]}]})
    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1"]})
    assert client.post(f"/dioramas/{did}/spare-allocations",
                       json={"panel": "P1"}).json()["part_no"] == "A"

    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P2"]})
    assert client.post(f"/dioramas/{did}/spare-allocations",
                       json={"panel": "P2"}).status_code == 409
    client.post(f"/dioramas/{did}/spare-parts", json={"part_no": "B", "panel": "P1"})
    r = client.post(f"/dioramas/{did}/spare-reassign", json={})
    assert r.json()["changed_count"] == 1

    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P3"]})
    assert client.post(f"/dioramas/{did}/spare-allocations",
                       json={"panel": "P3"}).status_code == 409
    client.post(f"/dioramas/{did}/spare-parts", json={"part_no": "C", "panel": "P2"})
    r = client.post(f"/dioramas/{did}/spare-reassign", json={})
    assert [(x["panel"], x["new_part_no"]) for x in r.json()["reassigned"]] == [("P2", "C")]

    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P4"]})
    assert client.post(f"/dioramas/{did}/spare-allocations",
                       json={"panel": "P4"}).status_code == 409
    client.post(f"/dioramas/{did}/spare-parts", json={"part_no": "D", "panel": "P3"})
    r = client.post(f"/dioramas/{did}/spare-reassign", json={})
    assert pairing_map(r.json()) == {"P1": "B", "P2": "C", "P3": "D", "P4": "A"}

    # Interleave a claim before the stale-number attempt.
    assert client.post(f"/dioramas/{did}/spare-claims",
                       json={"panel": "P2", "part_no": "C"}).status_code == 200
    stale = client.post(f"/dioramas/{did}/spare-claims",
                        json={"panel": "P3", "part_no": "A"})
    assert stale.status_code == 409
    assert stale.json()["detail"]["panel_pairing"]["part_no"] == "D"
    for panel, part in [("P3", "D"), ("P4", "A"), ("P1", "B")]:
        assert client.post(f"/dioramas/{did}/spare-claims",
                           json={"panel": panel, "part_no": part}).status_code == 200
    # Locked P2/C survives a final rematch.
    r = client.post(f"/dioramas/{did}/spare-reassign", json={})
    assert r.json()["changed_count"] == 0
    assert pairing_map(r.json()) == {"P1": "B", "P2": "C", "P3": "D", "P4": "A"}


# ------------------------------------------------- report integration + replan
DIORAMA_CHAIN = {
    "name": "老街夜景备件",
    "shades": [
        {"name": "顶罩"}, {"name": "侧板"}, {"name": "内罩"}, {"name": "店招罩"},
    ],
    "panels": [{"name": "P1"}, {"name": "P2"}, {"name": "P3"}],
    "blocks": [
        {"shade": "顶罩", "target_type": "shade", "target": "侧板"},
        {"shade": "侧板", "target_type": "shade", "target": "内罩"},
        {"shade": "内罩", "target_type": "panel", "target": "P1"},
        {"shade": "店招罩", "target_type": "panel", "target": "P3"},
    ],
}


def test_replace_report_finds_claim_and_survives_append_replan(client):
    response = client.post("/dioramas", json=DIORAMA_CHAIN)
    assert response.status_code == 201
    did = response.json()["diorama_id"]

    client.post(f"/dioramas/{did}/spare-table", json={"parts": [
        {"part_no": "SP-P1", "panel": "P1"},
        {"part_no": "SP-P3", "panel": "P3"},
    ]})
    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1"]})
    assert client.post(f"/dioramas/{did}/spare-allocations",
                       json={"panel": "P1"}).json()["part_no"] == "SP-P1"
    # Claim P1 BEFORE the mid-work append + replan.
    claim = client.post(f"/dioramas/{did}/spare-claims",
                        json={"panel": "P1", "part_no": "SP-P1"}).json()["claim"]

    # Tear down the outer two shades, then append P3 (cancels old pending).
    assert client.post(f"/dioramas/{did}/instructions/1/report").status_code == 200
    assert client.post(f"/dioramas/{did}/instructions/2/report").status_code == 200
    appended = client.post(f"/dioramas/{did}/broken-panels",
                           json={"panels": ["P3"]})
    assert appended.status_code == 200
    # The cancelled seq-3 report is still rejected with 410.
    assert client.post(
        f"/dioramas/{did}/instructions/3/report").status_code == 410

    client.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P3"})
    client.post(f"/dioramas/{did}/spare-claims",
                json={"panel": "P3", "part_no": "SP-P3"})

    found = {}
    while True:
        nxt = client.get(f"/dioramas/{did}/next").json()["next"]
        if nxt is None:
            break
        r = client.post(f"/dioramas/{did}/instructions/{nxt['seq']}/report")
        assert r.status_code == 200, r.text
        body = r.json()
        if body["action"] == "replace_panel":
            found[body["target_name"]] = body["spare_claim"]

    # P1's claim predates the replan and is still recognized on the NEW seq.
    assert found["P1"] is not None
    assert found["P1"]["part_no"] == "SP-P1"
    assert found["P1"]["claim_id"] == claim["claim_id"]
    assert found["P3"]["part_no"] == "SP-P3"

    final = client.get(f"/dioramas/{did}").json()
    assert set(final["state"]["panels_replaced"]) == {"P1", "P3"}
    assert final["state"]["shades_removed"] == []


def test_replace_report_without_claim_returns_null_claim_when_enabled(client):
    did = create_diorama(client, panels=["P1"])
    client.post(f"/dioramas/{did}/spare-table",
                json={"parts": [{"part_no": "SP-1", "panel": "P1"}]})
    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1"]})
    nxt = client.get(f"/dioramas/{did}/next").json()["next"]
    r = client.post(f"/dioramas/{did}/instructions/{nxt['seq']}/report")
    assert r.status_code == 200
    assert r.json()["spare_table_enabled"] is True
    assert r.json()["spare_claim"] is None


# ----------------------------------------------------------------- persistence
def test_spare_state_survives_restart(tmp_path):
    db_path = tmp_path / "restart.db"
    app1 = create_app(str(db_path))
    with TestClient(app1) as c1:
        did = create_diorama(c1, panels=["P1", "P2"], name="重启备件")
        c1.post(f"/dioramas/{did}/spare-table", json={"parts": [
            {"part_no": "A", "panels": ["P1", "P2"]},
            {"part_no": "B", "panel": "P1"},
        ]})
        c1.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1", "P2"]})
        c1.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P1"})
        c1.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P2"})
        c1.post(f"/dioramas/{did}/spare-claims",
                json={"panel": "P1", "part_no": "B"})

    app2 = create_app(str(db_path))
    with TestClient(app2) as c2:
        view = c2.get(f"/dioramas/{did}/spare-table").json()
        assert pairing_map(view) == {"P1": "B", "P2": "A"}
        p1 = next(p for p in view["pairing"] if p["panel"] == "P1")
        assert p1["status"] == "claimed"
        assert [c["part_no"] for c in view["claims"]] == ["B"]
        # A later rematch still honours the persisted lock.
        r = c2.post(f"/dioramas/{did}/spare-reassign", json={})
        assert r.status_code == 200 and r.json()["changed_count"] == 0


# ------------------------------------------------------------- concurrency
def test_concurrent_identical_claims_create_single_record(client):
    did = create_diorama(client, panels=["P1"])
    client.post(f"/dioramas/{did}/spare-table",
                json={"parts": [{"part_no": "SP-1", "panel": "P1"}]})
    client.post(f"/dioramas/{did}/broken-panels", json={"panels": ["P1"]})
    client.post(f"/dioramas/{did}/spare-allocations", json={"panel": "P1"})

    results = []

    def worker():
        results.append(client.post(
            f"/dioramas/{did}/spare-claims",
            json={"panel": "P1", "part_no": "SP-1"},
        ).status_code)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert set(results) == {200}
    claims = client.get(f"/dioramas/{did}/spare-claims").json()["claims"]
    assert len(claims) == 1
    view = table(client, did)
    assert view["pairing"][0]["status"] == "claimed"


def test_openapi_lists_spare_endpoints(client):
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    for path in [
        "/dioramas/{diorama_id}/spare-table",
        "/dioramas/{diorama_id}/spare-allocations",
        "/dioramas/{diorama_id}/spare-reassign",
        "/dioramas/{diorama_id}/spare-claims",
        "/dioramas/{diorama_id}/spare-parts",
    ]:
        assert path in paths
