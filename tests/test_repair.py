"""Tests for the 送修 (repair dispatch) subsystem.

Covers the full behaviour requested:

* one-shot registration of fixed panels + sewn seams by temp number;
* on-site seam open/close registration and validation;
* closed-seam connected group query with the route back to the body;
* confirm-time rule "以入账时的接缝状态为准": attached -> 409 退回,
  detached -> one order for the whole group;
* in-repair panels cannot toggle seams or open another order;
* whole-group return by the current order number with seams preserved;
* re-repair after return and rejection of an old order for a new round;
* interleaving dispatch <-> re-sew scenario and cross-batch concurrency.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from app import repair_service as svc
from app.main import app
from app.repair_schemas import OrderCreate, SeamStateUpdate


# --------------------------------------------------------------------------- #
# Payload factories
# --------------------------------------------------------------------------- #

CHAIN_PIECES = [
    {"temp_no": "Y-01", "fixed_to_body": False},  # 目标待修片
    {"temp_no": "Y-02", "fixed_to_body": False},  # 邻片
    {"temp_no": "Y-03", "fixed_to_body": False},  # 更远邻片
    {"temp_no": "Y-10", "fixed_to_body": True},  # 固定在衣身上的片
]

CHAIN_SEAMS = [
    {"seam_no": "J-01", "piece_a": "Y-10", "piece_b": "Y-01", "state": "closed"},
    {"seam_no": "J-02", "piece_a": "Y-01", "piece_b": "Y-02", "state": "closed"},
    {"seam_no": "J-03", "piece_a": "Y-02", "piece_b": "Y-03", "state": "closed"},
]


def register_batch(client, batch_no="RB-TEST", pieces=None, seams=None, name=None):
    payload = {
        "batch_no": batch_no,
        "pieces": CHAIN_PIECES if pieces is None else pieces,
        "seams": CHAIN_SEAMS if seams is None else seams,
    }
    if name is not None:
        payload["name"] = name
    r = client.post("/repair/batches", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def seam_id(detail, seam_no):
    return next(s["id"] for s in detail["seams"] if s["seam_no"] == seam_no)


def group_view(client, batch_id, temp_no):
    r = client.get(f"/repair/batches/{batch_id}/pieces/{temp_no}/group")
    assert r.status_code == 200, r.text
    return r.json()


def set_state(client, seam_id_value, state):
    return client.post(f"/repair/seams/{seam_id_value}/state", json={"state": state})


def confirm_order(client, batch_id, target, note=None):
    body = {"target_temp_no": target}
    if note is not None:
        body["note"] = note
    return client.post(f"/repair/batches/{batch_id}/orders", json=body)


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #


def test_register_batch_one_shot_with_fixed_pieces_and_seams(client):
    detail = register_batch(client)
    summary = detail["batch"]
    assert summary["batch_no"] == "RB-TEST"
    assert summary["piece_count"] == 4
    assert summary["seam_count"] == 3
    assert summary["closed_seam_count"] == 3
    assert summary["open_seam_count"] == 0
    assert summary["fixed_piece_count"] == 1
    assert summary["active_order_count"] == 0

    # Temp numbers and fixed flags round-trip.
    by_no = {p["temp_no"]: p for p in detail["pieces"]}
    assert by_no["Y-10"]["fixed_to_body"] is True
    assert by_no["Y-01"]["fixed_to_body"] is False
    assert all(p["in_repair"] is False and p["active_order_no"] is None for p in detail["pieces"])

    # Seam endpoints are reported as temp numbers.
    j01 = next(s for s in detail["seams"] if s["seam_no"] == "J-01")
    assert (j01["piece_a_temp_no"], j01["piece_b_temp_no"]) == ("Y-10", "Y-01")
    assert j01["state"] == "closed"

    # The registration is audited.
    assert detail["events"][0]["kind"] == "registered"
    assert "4 个裁片" in detail["events"][0]["message"]

    # Batch list and detail endpoints agree.
    listed = client.get("/repair/batches").json()
    assert any(b["id"] == summary["id"] and b["batch_no"] == "RB-TEST" for b in listed)
    got = client.get(f"/repair/batches/{summary['id']}")
    assert got.status_code == 200
    assert len(got.json()["seams"]) == 3


def test_auto_batch_no_when_omitted(client):
    r = client.post(
        "/repair/batches",
        json={"pieces": [{"temp_no": "A1"}], "seams": []},
    )
    assert r.status_code == 201, r.text
    assert r.json()["batch"]["batch_no"].startswith("RB-")


def test_registration_validation_errors(client):
    # Seam references an unregistered temp number -> 422.
    r = client.post(
        "/repair/batches",
        json={
            "batch_no": "BAD-1",
            "pieces": [{"temp_no": "A"}, {"temp_no": "B"}],
            "seams": [{"piece_a": "A", "piece_b": "GHOST"}],
        },
    )
    assert r.status_code == 422

    # Duplicate temp numbers -> 422.
    r = client.post(
        "/repair/batches",
        json={"batch_no": "BAD-2", "pieces": [{"temp_no": "A"}, {"temp_no": "A"}], "seams": []},
    )
    assert r.status_code == 422

    # Duplicate seam numbers -> 422.
    r = client.post(
        "/repair/batches",
        json={
            "batch_no": "BAD-3",
            "pieces": [{"temp_no": "A"}, {"temp_no": "B"}],
            "seams": [
                {"seam_no": "J", "piece_a": "A", "piece_b": "B"},
                {"seam_no": "J", "piece_a": "B", "piece_b": "A"},
            ],
        },
    )
    assert r.status_code == 422

    # Self-seam -> 422.
    r = client.post(
        "/repair/batches",
        json={
            "batch_no": "BAD-4",
            "pieces": [{"temp_no": "A"}],
            "seams": [{"piece_a": "A", "piece_b": "A"}],
        },
    )
    assert r.status_code == 422

    # Empty piece list -> 422; bad seam state -> 422.
    assert client.post("/repair/batches", json={"pieces": []}).status_code == 422
    r = client.post(
        "/repair/batches",
        json={
            "batch_no": "BAD-5",
            "pieces": [{"temp_no": "A"}, {"temp_no": "B"}],
            "seams": [{"piece_a": "A", "piece_b": "B", "state": "half-open"}],
        },
    )
    assert r.status_code == 422


def test_duplicate_batch_no_is_conflict(client):
    register_batch(client, batch_no="DUP")
    r = client.post(
        "/repair/batches",
        json={"batch_no": "DUP", "pieces": [{"temp_no": "A"}], "seams": []},
    )
    assert r.status_code == 409
    assert "已存在" in r.json()["detail"]


def test_unknown_resources_return_404(client):
    assert client.get("/repair/batches/9999").status_code == 404
    assert client.get("/repair/batches/9999/pieces/NOPE/group").status_code == 404
    assert client.post("/repair/seams/9999/state", json={"state": "open"}).status_code == 404
    assert client.get("/repair/orders/RX-999999").status_code == 404
    assert client.post("/repair/orders/RX-999999/return", json={}).status_code == 404


# --------------------------------------------------------------------------- #
# Group query + body path
# --------------------------------------------------------------------------- #


def test_group_query_lists_whole_closed_component_and_body_path(client):
    detail = register_batch(client)
    bid = detail["batch"]["id"]

    view = group_view(client, bid, "Y-01")
    assert {p["temp_no"] for p in view["group_pieces"]} == {"Y-01", "Y-02", "Y-03", "Y-10"}
    assert view["attached_to_body"] is True
    assert view["sendable"] is False
    assert {p["temp_no"] for p in view["fixed_pieces"]} == {"Y-10"}

    # Route: Y-01 --J-01--> Y-10(固定片) --> 衣身.
    steps = view["path_to_body"]
    kinds = [(s["kind"], s.get("temp_no") or s.get("seam_no") or s.get("label")) for s in steps]
    assert kinds == [
        ("piece", "Y-01"),
        ("seam", "J-01"),
        ("piece", "Y-10"),
        ("body", "衣身"),
    ]
    seam_step = steps[1]
    assert (seam_step["from_temp_no"], seam_step["to_temp_no"]) == ("Y-01", "Y-10")
    assert steps[2]["fixed_to_body"] is True

    # The closed seam touching the anchor is the actionable detach seam.
    assert [s["seam_no"] for s in view["body_attachment_seams"]] == ["J-01"]
    assert view["boundary_seams"] == []

    # The read-only scope-check endpoint returns the same view.
    r = client.get(f"/repair/batches/{bid}/scope-check", params={"target_temp_no": "Y-01"})
    assert r.status_code == 200
    assert r.json()["attached_to_body"] is True


def test_opening_anchor_seam_detaches_group_and_breaks_path(client):
    detail = register_batch(client)
    bid = detail["batch"]["id"]
    j1 = seam_id(detail, "J-01")

    r = set_state(client, j1, "open")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "open"

    view = group_view(client, bid, "Y-01")
    assert {p["temp_no"] for p in view["group_pieces"]} == {"Y-01", "Y-02", "Y-03"}
    assert view["attached_to_body"] is False
    assert view["sendable"] is True
    assert view["path_to_body"] is None
    assert {s["seam_no"] for s in view["closed_seams"]} == {"J-02", "J-03"}
    assert view["body_attachment_seams"] == []

    # The opened anchor seam now shows up as a crossing boundary seam.
    boundary = {(s["seam_no"], s["state"]) for s in view["boundary_seams"]}
    assert ("J-01", "open") in boundary

    # Querying the fixed anchor itself: it is its own route to the body.
    anchor = group_view(client, bid, "Y-10")
    assert {p["temp_no"] for p in anchor["group_pieces"]} == {"Y-10"}
    assert anchor["attached_to_body"] is True
    assert [(s["kind"], s.get("label") or s.get("temp_no")) for s in anchor["path_to_body"]] == [
        ("piece", "Y-10"),
        ("body", "衣身"),
    ]


def test_seam_action_aliases_open_and_close(client):
    detail = register_batch(client, batch_no="ALIAS")
    j2 = seam_id(detail, "J-02")
    assert client.post(f"/repair/seams/{j2}/open").status_code == 200
    assert client.get(f"/repair/batches/{detail['batch']['id']}").json()
    seam = next(s for s in client.get(f"/repair/batches/{detail['batch']['id']}").json()["seams"]
                if s["id"] == j2)
    assert seam["state"] == "open"
    assert client.post(f"/repair/seams/{j2}/close").status_code == 200
    seam = next(s for s in client.get(f"/repair/batches/{detail['batch']['id']}").json()["seams"]
                if s["id"] == j2)
    assert seam["state"] == "closed"


# --------------------------------------------------------------------------- #
# Confirm / book rule
# --------------------------------------------------------------------------- #


def test_confirm_while_attached_is_rejected_with_path_and_creates_nothing(client):
    detail = register_batch(client)
    bid = detail["batch"]["id"]

    r = confirm_order(client, bid, "Y-01")
    assert r.status_code == 409
    body = r.json()
    assert "衣身" in body["detail"]
    details = body["details"]
    assert details["attached_to_body"] is True
    assert details["path_to_body"] is not None
    assert any(s["kind"] == "body" for s in details["path_to_body"])

    # 退回: no order, no piece becomes in-repair.
    assert client.get("/repair/orders").json() == []
    batch = client.get(f"/repair/batches/{bid}").json()
    assert all(p["in_repair"] is False for p in batch["pieces"])
    assert batch["batch"]["active_order_count"] == 0


def test_confirm_after_detach_creates_one_order_for_whole_group(client):
    detail = register_batch(client)
    bid = detail["batch"]["id"]
    j1 = seam_id(detail, "J-01")
    set_state(client, j1, "open")

    r = confirm_order(client, bid, "Y-01", note="肩片磨破，整组送修")
    assert r.status_code == 201, r.text
    order = r.json()
    assert order["order_no"].startswith("RX-")
    assert len(order["order_no"]) == 9  # RX- + 6 digits
    assert order["status"] == "open"
    assert order["target_temp_no"] == "Y-01"
    assert {p["temp_no"] for p in order["pieces"]} == {"Y-01", "Y-02", "Y-03"}
    # Internal closed seams are snapshotted at booking.
    booked = {s["seam_no"]: s for s in order["seams"]}
    assert set(booked) == {"J-02", "J-03"}
    assert all(s["state_at_booking"] == "closed" for s in order["seams"])
    assert all(s["current_state"] == "closed" for s in order["seams"])
    assert order["note"] == "肩片磨破，整组送修"

    # The order is listed and fetchable by number.
    listed = client.get("/repair/orders", params={"batch_id": bid}).json()
    assert len(listed) == 1
    assert listed[0]["order_no"] == order["order_no"]
    assert listed[0]["piece_count"] == 3
    fetched = client.get(f"/repair/orders/{order['order_no']}")
    assert fetched.status_code == 200
    assert fetched.json()["order_no"] == order["order_no"]

    # Group pieces are marked in repair; every incident seam is blocked.
    batch = client.get(f"/repair/batches/{bid}").json()
    repair_pieces = {p["temp_no"]: p for p in batch["pieces"] if p["in_repair"]}
    assert set(repair_pieces) == {"Y-01", "Y-02", "Y-03"}
    assert all(p["active_order_no"] == order["order_no"] for p in repair_pieces.values())
    y10 = next(p for p in batch["pieces"] if p["temp_no"] == "Y-10")
    assert y10["in_repair"] is False
    for seam in batch["seams"]:
        assert seam["blocked_by_order_no"] == order["order_no"]
    assert any(e["kind"] == "order_created" and order["order_no"] in e["message"]
               for e in batch["events"])


def test_in_repair_pieces_cannot_toggle_seams_or_open_orders(client):
    detail = register_batch(client, batch_no="BLOCK")
    bid = detail["batch"]["id"]
    j1 = seam_id(detail, "J-01")
    j2 = seam_id(detail, "J-02")
    j3 = seam_id(detail, "J-03")
    set_state(client, j1, "open")
    order = confirm_order(client, bid, "Y-01").json()
    no = order["order_no"]

    # Opening an internal closed seam -> 409.
    r = set_state(client, j2, "open")
    assert r.status_code == 409
    assert "送修" in r.json()["detail"]

    # Re-sewing the opened boundary seam (incident to a member) -> 409.
    r = client.post(f"/repair/seams/{j1}/close")
    assert r.status_code == 409
    assert no in r.json()["detail"]

    # Opening the far seam -> 409.
    assert set_state(client, j3, "open").status_code == 409

    # Another order targeting any member -> 409.
    r = confirm_order(client, bid, "Y-02")
    assert r.status_code == 409
    assert no in r.json()["detail"]
    r = confirm_order(client, bid, "Y-03")
    assert r.status_code == 409

    # No extra order was created.
    assert len(client.get("/repair/orders", params={"batch_id": bid}).json()) == 1

    # A no-op repeat of the current state is idempotent (no state change,
    # and the request itself is harmless).
    r = set_state(client, j2, "closed")
    assert r.status_code == 200
    assert r.json()["state"] == "closed"

    # Adding a seam that touches an in-repair piece is rejected; referencing
    # an unregistered temp number is a 404.
    r = client.post(
        f"/repair/batches/{bid}/seams",
        json={"seam_no": "J-NEW", "piece_a": "Y-04", "piece_b": "Y-01"},
    )
    assert r.status_code == 404
    r = client.post(
        f"/repair/batches/{bid}/seams",
        json={"seam_no": "J-NEW2", "piece_a": "Y-10", "piece_b": "Y-01"},
    )
    assert r.status_code == 409
    assert "送修单" in r.json()["detail"]


def test_add_seam_between_free_pieces_is_allowed(client):
    detail = register_batch(
        client,
        batch_no="ADDSEAM",
        pieces=[{"temp_no": "A"}, {"temp_no": "B"}, {"temp_no": "C"}],
        seams=[{"seam_no": "S1", "piece_a": "A", "piece_b": "B"}],
    )
    bid = detail["batch"]["id"]
    r = client.post(
        f"/repair/batches/{bid}/seams",
        json={"seam_no": "S2", "piece_a": "B", "piece_b": "C", "state": "open"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "open"
    # Duplicate seam number -> 409.
    r = client.post(
        f"/repair/batches/{bid}/seams",
        json={"seam_no": "S2", "piece_a": "A", "piece_b": "C"},
    )
    assert r.status_code == 409


# --------------------------------------------------------------------------- #
# Return + re-repair + interleaving (the requested self-test scenario)
# --------------------------------------------------------------------------- #


def test_return_whole_group_preserves_seams(client):
    detail = register_batch(client, batch_no="RET")
    bid = detail["batch"]["id"]
    j1 = seam_id(detail, "J-01")
    set_state(client, j1, "open")
    order_no = confirm_order(client, bid, "Y-01").json()["order_no"]

    r = client.post(f"/repair/orders/{order_no}/return", json={"note": "修复完成"})
    assert r.status_code == 200, r.text
    returned = r.json()
    assert returned["status"] == "returned"
    assert returned["returned_at"] is not None
    assert returned["return_note"] == "修复完成"

    # All group pieces released together; seams untouched.
    batch = client.get(f"/repair/batches/{bid}").json()
    states = {s["seam_no"]: s["state"] for s in batch["seams"]}
    assert states == {"J-01": "open", "J-02": "closed", "J-03": "closed"}
    for temp in ("Y-01", "Y-02", "Y-03"):
        p = next(p for p in batch["pieces"] if p["temp_no"] == temp)
        assert p["in_repair"] is False
        assert p["active_order_no"] is None
    assert all(s["blocked_by_order_no"] is None for s in batch["seams"])

    # Order list filters.
    assert [o["order_no"] for o in client.get(
        "/repair/orders", params={"status": "returned"}
    ).json()] == [order_no]
    assert client.get("/repair/orders", params={"status": "open"}).json() == []

    # Double return of the same (now old) order -> 409.
    r = client.post(f"/repair/orders/{order_no}/return", json={})
    assert r.status_code == 409


def test_interleaving_dispatch_resew_rerepair_and_old_order_rejected(client):
    """End-to-end scenario named in the task: 送修与复缝交错、归还后再送修."""
    # --- A 批登记：整条链全部缝好，Y-10 固定在衣身 ---------------------
    detail = register_batch(client, batch_no="INTERLEAVE-A")
    bid = detail["batch"]["id"]
    j1 = seam_id(detail, "J-01")
    j2 = seam_id(detail, "J-02")
    j3 = seam_id(detail, "J-03")

    # 1) 查询：整组 4 片仍缝在一起，路径 Y-01 -> J-01 -> Y-10 -> 衣身。
    view = group_view(client, bid, "Y-01")
    assert view["attached_to_body"] is True
    path_seams = [s["seam_no"] for s in view["path_to_body"] if s["kind"] == "seam"]
    assert path_seams == ["J-01"]

    # 2) 未脱开就确认送修 -> 退回 409，且没有任何单据。
    r = confirm_order(client, bid, "Y-01")
    assert r.status_code == 409
    assert r.json()["details"]["attached_to_body"] is True
    assert client.get("/repair/orders").json() == []

    # 3) 现场开缝 J-01，把待修组从衣身固定片上取下。
    r = set_state(client, j1, "open")
    assert r.status_code == 200
    view = group_view(client, bid, "Y-01")
    assert view["attached_to_body"] is False
    assert {p["temp_no"] for p in view["group_pieces"]} == {"Y-01", "Y-02", "Y-03"}

    # 4) 确认送修 -> 第一张整组单 RX1。
    r = confirm_order(client, bid, "Y-01", note="第一轮送修")
    assert r.status_code == 201, r.text
    rx1 = r.json()["order_no"]
    assert len({p["temp_no"] for p in r.json()["pieces"]}) == 3

    # 5) 送修与复缝交错的封锁：送修中复缝/开缝/另开单全部拒绝。
    assert client.post(f"/repair/seams/{j1}/close").status_code == 409  # 复缝 J-01
    assert set_state(client, j2, "open").status_code == 409            # 开缝 J-02
    assert set_state(client, j3, "open").status_code == 409            # 开缝 J-03
    assert confirm_order(client, bid, "Y-02").status_code == 409      # 另开单

    # 6) 核对/送修 A 批期间，其他批次 B 仍可登记开合。
    b = register_batch(
        client,
        batch_no="INTERLEAVE-B",
        pieces=[{"temp_no": "B1"}, {"temp_no": "B2"}],
        seams=[{"seam_no": "BJ-1", "piece_a": "B1", "piece_b": "B2", "state": "closed"}],
    )
    bid_b = b["batch"]["id"]
    bj = b["seams"][0]["id"]
    assert set_state(client, bj, "open").status_code == 200
    b_view_open = group_view(client, bid_b, "B1")
    assert {p["temp_no"] for p in b_view_open["group_pieces"]} == {"B1"}
    assert client.post(f"/repair/seams/{bj}/close").status_code == 200  # B 批复缝
    assert {p["temp_no"] for p in group_view(client, bid_b, "B1")["group_pieces"]} == {
        "B1",
        "B2",
    }

    # 7) 凭当前单号 RX1 整组归还；组内接缝 J-02/J-03 保留为合，J-01 保持开。
    r = client.post(f"/repair/orders/{rx1}/return", json={"note": "第一轮归还"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "returned"
    batch = client.get(f"/repair/batches/{bid}").json()
    states = {s["seam_no"]: s["state"] for s in batch["seams"]}
    assert states == {"J-01": "open", "J-02": "closed", "J-03": "closed"}
    assert all(
        next(p for p in batch["pieces"] if p["temp_no"] == t)["in_repair"] is False
        for t in ("Y-01", "Y-02", "Y-03")
    )

    # 8) 归还后现场复缝 J-01 -> 整组重新连回衣身，路径恢复。
    assert client.post(f"/repair/seams/{j1}/close").status_code == 200
    view = group_view(client, bid, "Y-01")
    assert view["attached_to_body"] is True
    assert [s["seam_no"] for s in view["path_to_body"] if s["kind"] == "seam"] == ["J-01"]

    # 9) 再次开缝 J-01 并再次送修（目标改用邻片 Y-02，证明整组范围一致）-> RX2。
    assert set_state(client, j1, "open").status_code == 200
    r = confirm_order(client, bid, "Y-02", note="第二轮送修")
    assert r.status_code == 201, r.text
    rx2 = r.json()["order_no"]
    assert rx2 != rx1
    assert {p["temp_no"] for p in r.json()["pieces"]} == {"Y-01", "Y-02", "Y-03"}

    # 10) 旧单 RX1 不能归还新一轮送修的片 -> 409，提示当前单号 RX2。
    r = client.post(f"/repair/orders/{rx1}/return", json={})
    assert r.status_code == 409
    assert rx2 in r.json()["detail"]

    # 11) 凭当前单号 RX2 整组归还成功；接缝依旧保留。
    r = client.post(f"/repair/orders/{rx2}/return")  # 无请求体也允许
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "returned"
    batch = client.get(f"/repair/batches/{bid}").json()
    assert {s["seam_no"]: s["state"] for s in batch["seams"]} == {
        "J-01": "open",
        "J-02": "closed",
        "J-03": "closed",
    }
    all_orders = client.get("/repair/orders").json()
    assert {o["order_no"] for o in all_orders} >= {rx1, rx2}
    assert all(o["status"] == "returned" for o in all_orders if o["batch_id"] == bid)


def test_return_without_body_is_allowed(client):
    detail = register_batch(client, batch_no="NOBODY")
    bid = detail["batch"]["id"]
    set_state(client, seam_id(detail, "J-01"), "open")
    no = confirm_order(client, bid, "Y-01").json()["order_no"]
    r = client.post(f"/repair/orders/{no}/return")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "returned"


# --------------------------------------------------------------------------- #
# Demo + docs
# --------------------------------------------------------------------------- #


def test_repair_demo_endpoint_walkthrough(client):
    r = client.post("/repair/demo")
    assert r.status_code == 201, r.text
    detail = r.json()
    bid = detail["batch"]["id"]
    assert detail["batch"]["batch_no"] == "DEMO-REPAIR-01"
    assert detail["batch"]["piece_count"] == 4

    view = group_view(client, bid, "Y-01")
    assert view["attached_to_body"] is True
    j1 = seam_id(detail, "J-01")
    set_state(client, j1, "open")
    r = confirm_order(client, bid, "Y-01")
    assert r.status_code == 201, r.text
    assert r.json()["pieces"] and len(r.json()["pieces"]) == 3


def test_repair_paths_are_in_openapi_and_docs(client):
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    for expected in [
        "/repair/demo",
        "/repair/batches",
        "/repair/batches/{batch_id}",
        "/repair/batches/{batch_id}/seams",
        "/repair/seams/{seam_id}/state",
        "/repair/seams/{seam_id}/open",
        "/repair/seams/{seam_id}/close",
        "/repair/batches/{batch_id}/pieces/{temp_no}/group",
        "/repair/batches/{batch_id}/scope-check",
        "/repair/batches/{batch_id}/orders",
        "/repair/orders",
        "/repair/orders/{order_no}",
        "/repair/orders/{order_no}/return",
    ]:
        assert expected in paths, expected
    assert client.get("/docs").status_code == 200
    assert client.get("/health").json() == {"status": "ok"}


# --------------------------------------------------------------------------- #
# Concurrency: per-batch locks + SQLite WAL, other batches keep working
# --------------------------------------------------------------------------- #


def test_concurrent_scope_checks_and_cross_batch_toggles(client):
    detail_a = register_batch(client, batch_no="CONC-A")
    bid_a = detail_a["batch"]["id"]

    detail_b = register_batch(
        client,
        batch_no="CONC-B",
        pieces=[{"temp_no": "B1"}, {"temp_no": "B2"}],
        seams=[{"seam_no": "BJ", "piece_a": "B1", "piece_b": "B2"}],
    )
    bj = detail_b["seams"][0]["id"]

    errors: list[str] = []
    barrier = threading.Barrier(9)

    def attempt_attached_confirm(i: int) -> None:
        db = app.state.SessionLocal()
        try:
            barrier.wait(timeout=10)
            try:
                svc.create_repair_order(db, bid_a, OrderCreate(target_temp_no="Y-01"))
                errors.append(f"A{i}: unexpectedly created an order while attached")
            except svc.ServiceError as exc:
                assert exc.status_code == 409
        except Exception as exc:  # noqa: BLE001
            errors.append(f"A{i}: {type(exc).__name__}: {exc}")
        finally:
            db.close()

    def toggle_other_batch(i: int) -> None:
        db = app.state.SessionLocal()
        try:
            barrier.wait(timeout=10)
            state = "open" if i % 2 == 0 else "closed"
            out = svc.set_seam_state(db, bj, SeamStateUpdate(state=state))
            assert out.state == state
        except Exception as exc:  # noqa: BLE001
            errors.append(f"B{i}: {type(exc).__name__}: {exc}")
        finally:
            db.close()

    threads = [threading.Thread(target=attempt_attached_confirm, args=(i,)) for i in range(4)]
    threads += [threading.Thread(target=toggle_other_batch, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors

    # All attached confirm attempts were rejected; batch A has no orders.
    assert client.get("/repair/orders", params={"batch_id": bid_a}).json() == []

    # Detach A, then race 8 confirms: exactly one order may win.
    j1 = seam_id(detail_a, "J-01")
    set_state(client, j1, "open")
    race_barrier = threading.Barrier(8)
    outcomes: list[tuple[str, object]] = []
    outcomes_lock = threading.Lock()

    def race_confirm(i: int) -> None:
        db = app.state.SessionLocal()
        try:
            race_barrier.wait(timeout=10)
            try:
                order = svc.create_repair_order(db, bid_a, OrderCreate(target_temp_no="Y-01"))
                with outcomes_lock:
                    outcomes.append(("ok", order.order_no))
            except svc.ServiceError as exc:
                with outcomes_lock:
                    outcomes.append(("rejected", exc.status_code))
        except Exception as exc:  # noqa: BLE001
            with outcomes_lock:
                outcomes.append(("error", f"{type(exc).__name__}: {exc}"))
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(race_confirm, range(8)))

    assert [kind for kind, _ in outcomes].count("ok") == 1, outcomes
    assert all(kind in ("ok", "rejected") for kind, _ in outcomes), outcomes
    orders = client.get("/repair/orders", params={"batch_id": bid_a}).json()
    assert len(orders) == 1
    assert orders[0]["status"] == "open"
    # Every group piece is covered by that single winning order.
    batch = client.get(f"/repair/batches/{bid_a}").json()
    active = [p["temp_no"] for p in batch["pieces"] if p["active_order_no"] == orders[0]["order_no"]]
    assert set(active) == {"Y-01", "Y-02", "Y-03"}
