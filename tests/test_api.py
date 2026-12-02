from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import init_db
from app.main import app


@pytest.fixture()
def client(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    init_db(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    app.state.engine = engine
    app.state.SessionLocal = SessionLocal
    with TestClient(app) as c:
        yield c
    engine.dispose()


def make_batch(client, tolerance, pieces, slots):
    """Record a batch; creation already runs the issuing pass."""
    r = client.post(
        "/batches",
        json={"tolerance_mm": tolerance, "pieces": pieces, "slots": slots},
    )
    assert r.status_code == 201, r.text
    return r.json()


def piece(no, a, b):
    return {"temp_no": no, "length_a": a, "length_b": b}


def slot(no, a, b):
    return {"slot_no": no, "length_a": a, "length_b": b}


# --------------------------------------------------------------------------- #
# Matching logic (unit-level, via the brute-force oracle)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "sizes,tolerance",
    [
        ([(100, 200), (101, 201)], 1),
        ([(100, 200), (102, 200)], 1),
        ([(100, 200), (100, 202)], 2),
    ],
)
def test_compatibility_requires_both_within_tolerance(sizes, tolerance):
    from app.matching import Piece, Slot, analyze, compatible

    pieces = [Piece(i, f"P{i}", *s) for i, s in enumerate(sizes)]
    slot = Slot(0, "S0", 100, 200)
    for p in pieces:
        assert compatible(p, slot, tolerance) == (
            abs(p.length_a - 100) <= tolerance and abs(p.length_b - 200) <= tolerance
        )
    assert analyze(pieces, [slot], tolerance).matchable is False  # sizes differ


def test_forced_prediction_matches_brute_force_seeded():
    import random

    from app.matching import (
        Piece,
        Slot,
        analyze,
        brute_forced,
        enumerate_full_matchings,
    )

    rng = random.Random(20261202)
    for _ in range(60):
        n = rng.randint(1, 5)
        tol = rng.randint(0, 4)
        pieces = [
            Piece(i, f"T{i}", rng.randint(90, 110), rng.randint(190, 210))
            for i in range(n)
        ]
        slots = [
            Slot(i, f"S{i}", rng.randint(90, 110), rng.randint(190, 210))
            for i in range(n)
        ]
        fast = analyze(pieces, slots, tol)
        matchings = enumerate_full_matchings(pieces, slots, tol)
        assert fast.matchable == bool(matchings)
        assert fast.forced == brute_forced(pieces, slots, tol)


# --------------------------------------------------------------------------- #
# Entry validation
# --------------------------------------------------------------------------- #


def test_rejects_more_than_40_pieces(client):
    pieces = [piece(f"T{i}", 100, 100) for i in range(41)]
    slots = [slot(f"S{i}", 100, 100) for i in range(41)]
    r = client.post("/batches", json={"tolerance_mm": 0, "pieces": pieces, "slots": slots})
    assert r.status_code == 422


def test_rejects_unequal_piece_and_slot_counts(client):
    r = client.post(
        "/batches",
        json={
            "tolerance_mm": 1,
            "pieces": [piece("T0", 100, 100), piece("T1", 101, 100)],
            "slots": [slot("S0", 100, 100)],
        },
    )
    assert r.status_code == 422


def test_rejects_duplicate_temp_numbers(client):
    r = client.post(
        "/batches",
        json={
            "tolerance_mm": 1,
            "pieces": [piece("T0", 100, 100), piece("T0", 101, 100)],
            "slots": [slot("S0", 100, 100), slot("S1", 101, 100)],
        },
    )
    assert r.status_code == 422


def test_rejects_float_measurements(client):
    r = client.post(
        "/batches",
        json={
            "tolerance_mm": 1,
            "pieces": [{"temp_no": "T0", "length_a": 100.5, "length_b": 100}],
            "slots": [slot("S0", 100, 100)],
        },
    )
    assert r.status_code == 422


def test_accepts_full_40_when_unambiguous(client):
    pieces = [piece(f"T{i}", 100 + i * 10, 100) for i in range(40)]
    slots = [slot(f"S{i}", 100 + i * 10, 100) for i in range(40)]
    body = make_batch(client, 0, pieces, slots)
    assert len(body["tags"]) == 40
    assert all(t["status"] == "issued" for t in body["tags"])


# --------------------------------------------------------------------------- #
# Issuing rules
# --------------------------------------------------------------------------- #


def test_issues_only_forced_pieces(client):
    # Two pieces within tolerance of the same slot -> ambiguity.
    body = make_batch(
        client,
        tolerance=2,
        pieces=[piece("T0", 100, 100), piece("T1", 100, 100), piece("T2", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 100, 100), slot("S2", 300, 300)],
    )
    tags = {t["temp_no"]: t["slot_no"] for t in body["tags"]}
    assert "T0" not in tags and "T1" not in tags
    assert tags == {"T2": "S2"}


def test_ambiguity_only_blocks_its_own_cluster(client):
    # A2 is interchangeable with A1, so neither may be tagged; B1 is forced
    # and must still be tagged (the batch is matchable, one pairing is unique).
    body = make_batch(
        client,
        tolerance=1,
        pieces=[
            piece("A1", 100, 100),
            piece("A2", 100, 100),
            piece("B1", 500, 500),
        ],
        slots=[slot("X1", 100, 100), slot("X2", 100, 100), slot("Y1", 500, 500)],
    )
    assert [t["temp_no"] for t in body["tags"]] == ["B1"]
    analysis = client.get(f"/batches/{body['batch']['id']}/analysis").json()
    ambiguous = {a["temp_no"] for a in analysis["ambiguous"]}
    assert ambiguous == {"A1", "A2"}


def test_no_issue_when_batch_cannot_be_completed(client):
    body = make_batch(
        client,
        tolerance=0,
        pieces=[piece("T0", 100, 100), piece("T1", 200, 200)],
        slots=[slot("S0", 100, 100), slot("S1", 999, 999)],
    )
    assert body["batch"]["issued_count"] == 0
    r = client.post(f"/batches/{body['batch']['id']}/issue")
    assert r.json()["matchable"] is False
    assert r.json()["newly_issued"] == []


def test_remeasure_demotes_to_pending_and_reserves(client):
    body = make_batch(
        client,
        tolerance=1,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    assert len(body["tags"]) == 2
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    # Move T0 far away: its old pairing is no longer forced.
    r = client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 500})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["newly_pending"][0]["status"] == "pending"
    # The batch is now unmatched, so T1 is also pending.
    assert out["matchable"] is False
    assert all(t["status"] == "pending" for t in out["newly_pending"] + out["remaining_issued"])
    detail = client.get(f"/batches/{bid}").json()
    assert detail["batch"]["pending_count"] == 2
    assert detail["batch"]["issued_count"] == 0
    # Fix T0's size back so the batch matches again, but the pending tags
    # still reserve their piece/slot: the issue pass must not hand out a
    # second tag for them.
    client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 100})
    issue = client.post(f"/batches/{bid}/issue").json()
    assert issue["matchable"] is True
    assert issue["newly_issued"] == []
    assert {t["temp_no"] for t in issue["pending"]} == {"T0", "T1"}
    # The batch is fully proven again, but neither pending tag is auto-promoted.
    assert issue["issued"] == []


def test_remeasure_keeps_issue_when_still_forced(client):
    body = make_batch(
        client,
        tolerance=2,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    r = client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_b": 101})
    assert r.status_code == 200
    out = r.json()
    assert out["newly_pending"] == []
    assert len(out["remaining_issued"]) == 2


def test_remeasure_full_mismatch_stops_issue(client):
    body = make_batch(
        client,
        tolerance=0,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    r = client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 200})
    out = r.json()
    assert out["matchable"] is False
    assert out["newly_issued"] == []
    t0_after = next(t for t in client.get(f"/batches/{bid}").json()["tags"]
                    if t["temp_no"] == "T0")
    assert t0_after["status"] == "pending"


# --------------------------------------------------------------------------- #
# Reveal rules
# --------------------------------------------------------------------------- #


def test_reveal_requires_confirm_and_pending(client):
    body = make_batch(
        client,
        tolerance=1,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 500})
    pending = next(t for t in client.get(f"/batches/{bid}").json()["tags"]
                   if t["temp_no"] == "T0")
    assert pending["status"] == "pending"
    r = client.post(f"/tags/{pending['id']}/reveal", json={"confirm": False})
    assert r.status_code == 400
    r = client.post(f"/tags/{pending['id']}/reveal", json={"confirm": True})
    assert r.status_code == 200
    assert r.json()["tag"]["status"] == "revealed"
    detail = client.get(f"/batches/{bid}").json()
    revealed = next(t for t in detail["tags"] if t["id"] == pending["id"])
    assert revealed["status"] == "revealed"
    # The other tag is still pending and keeps its reservation.
    assert detail["batch"]["pending_count"] == 1
    r2 = client.post(f"/tags/{pending['id']}/reveal", json={"confirm": True})
    assert r2.status_code == 409
    assert r2.json()["detail"]


def test_reveal_issued_tag_is_rejected(client):
    body = make_batch(
        client,
        tolerance=0,
        pieces=[piece("T0", 100, 100)],
        slots=[slot("S0", 100, 100)],
    )
    tag = body["tags"][0]
    r = client.post(f"/tags/{tag['id']}/reveal", json={"confirm": True})
    assert r.status_code == 409


def test_reveal_releases_slot_for_reissue(client):
    """A revealed tag frees its piece and slot for a fresh issue."""
    body = make_batch(
        client,
        tolerance=1,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 500})
    pending = next(t for t in client.get(f"/batches/{bid}").json()["tags"]
                   if t["temp_no"] == "T0")
    client.post(f"/tags/{pending['id']}/reveal", json={"confirm": True})
    # Now fix T0's measurement again so the batch matches.
    client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 100})
    issue = client.post(f"/batches/{bid}/issue").json()
    assert issue["matchable"] is True
    # T0's old tag was revealed, so it is free to receive a fresh tag.
    assert any(t["temp_no"] == "T0" for t in issue["newly_issued"])


# --------------------------------------------------------------------------- #
# Demo / OpenAPI documentation
# --------------------------------------------------------------------------- #


def test_docs_serve_openapi(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for expected in [
        "/batches",
        "/batches/{batch_id}/issue",
        "/batches/{batch_id}/pieces/{piece_id}",
        "/tags/{tag_id}/reveal",
        "/demo/batches",
    ]:
        assert expected in paths
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200


def test_demo_batch_workflow(client):
    created = client.post("/demo/batches").json()
    assert created["batch"]["piece_count"] == 4
    # Recording already issues from the booked sizes: exactly one full matching.
    assert created["batch"]["issued_count"] == 4
    bid = created["batch"]["id"]
    issued = client.post(f"/batches/{bid}/issue").json()
    assert issued["matchable"] is True
    assert issued["newly_issued"] == []  # nothing left to issue
    assert len(issued["issued"]) == 4
    body = client.get(f"/batches/{bid}").json()
    t02 = next(t for t in body["tags"] if t["temp_no"] == "T-02")

    # Correct T-02 so it becomes interchangeable with T-01 at P-A/P-B.
    out = client.patch(
        f"/batches/{bid}/pieces/{t02['piece_id']}", json={"length_b": 101}
    ).json()
    assert out["matchable"] is True
    assert {t["temp_no"] for t in out["newly_pending"]} == {"T-01", "T-02"}
    assert {t["temp_no"] for t in out["remaining_issued"]} == {"T-03", "T-04"}
    assert out["newly_issued"] == []

    # Reveal the T-02 pending tag: its piece and slot are released.
    pending = next(
        t for t in client.get(f"/batches/{bid}").json()["tags"]
        if t["temp_no"] == "T-02"
    )
    r = client.post(f"/tags/{pending['id']}/reveal", json={"confirm": True}).json()
    assert r["released_piece_id"] == t02["piece_id"]

    # Restore T-02 and re-issue: the released piece receives a fresh tag.
    client.patch(f"/batches/{bid}/pieces/{t02['piece_id']}", json={"length_b": 102})
    issue = client.post(f"/batches/{bid}/issue").json()
    assert any(t["temp_no"] == "T-02" for t in issue["newly_issued"])
