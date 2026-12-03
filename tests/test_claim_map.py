# app/tests/test_claim_map.py — patch_evidence_map
"""The evidence map: breadth-first over incoming links to a depth, cycles end, the node limit
truncates, links and unknown ids are 404, an unreadable contribution is null. Pure unit: indexed
reads are stubbed; no chain, no Postgres."""
import json
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import claim_map  # noqa: E402
from db import get_db  # noqa: E402


def _p(pid, s=0.0, c=0.0, vs=0.0, link=False):
    return {"post_id": pid, "content_type": 1 if link else 0, "support_total": s, "challenge_total": c,
            "effective_vs": vs, "base_vs": vs, "is_active": s + c >= 1}


# 1 <- 2 (link 10, support), 1 <- 3 (link 11, challenge), 2 <- 4 (link 12), 4 <- 5 (link 13), 5 <- 1 (link 14: a cycle)
POSTS = {1: _p(1, 10, 2, 66.7), 2: _p(2, 5, 0, 100), 3: _p(3, 0, 4, -100), 4: _p(4, 3, 0, 100), 5: _p(5, 1, 0, 100),
         10: _p(10, 2, 0, 100, True), 11: _p(11, 1, 0, 100, True), 12: _p(12, 1, 0, 100, True),
         13: _p(13, 1, 0, 100, True), 14: _p(14, 1, 0, 100, True)}
LINKS = [(10, 2, 1, False), (11, 3, 1, True), (12, 4, 2, False), (13, 5, 4, False), (14, 1, 5, False)]
TEXTS = {1: "Root claim.", 2: "Supporting evidence.", 3: "Challenging evidence.", 4: "Second level.", 5: "Third level."}
CONTRIB = {(1, 10): 1.5, (1, 11): -0.75, (2, 12): 0.5, (4, 13): 0.25, (5, 14): 0.1}


def _incoming(pid):
    return [{"link_post_id": l, "claim_post_id": a, "is_challenge": ch} for l, a, b, ch in LINKS if b == pid]


@pytest.fixture(autouse=True)
def stub_reads(monkeypatch):
    fake_db = types.ModuleType("chain.chain_db")
    fake_db.get_post_info = lambda db, pid: POSTS.get(pid)
    fake_db.get_claim_text = lambda db, pid: TEXTS.get(pid)
    fake_db.get_edges = lambda db, pid, direction: _incoming(pid)

    def contrib(db, target, link):
        if (target, link) not in CONTRIB:
            raise RuntimeError("rpc down")
        return CONTRIB[(target, link)]

    fake_db.compute_edge_contribution = contrib
    monkeypatch.setitem(sys.modules, "chain.chain_db", fake_db)
    fake_views = types.ModuleType("claim_views")
    fake_views._moderate_text = lambda text, post_id=None, db=None: "[hidden]" if post_id == 3 else text
    monkeypatch.setitem(sys.modules, "claim_views", fake_views)
    claim_map._contrib_cache.clear()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(claim_map.router)
    app.dependency_overrides[get_db] = lambda: None
    return TestClient(app)


class TestBuildMap:
    def test_levels_are_the_nearest_distance_and_a_cycle_ends(self):
        g = claim_map.build_map(1, 6, POSTS.get, _incoming)
        assert g["levels"] == {1: 0, 2: 1, 3: 1, 4: 2, 5: 3}
        assert sorted(e[0] for e in g["edges"]) == [10, 11, 12, 13, 14]   # the link back to the root is an edge
        assert (14, 1, 5, False) in g["edges"] and not g["truncated"] and g["more"] == set()

    def test_depth_stops_the_walk_and_marks_where_more_lies(self):
        g = claim_map.build_map(1, 1, POSTS.get, _incoming)
        assert g["levels"] == {1: 0, 2: 1, 3: 1}
        assert sorted(e[0] for e in g["edges"]) == [10, 11]
        assert g["more"] == {2}                                           # 2 has evidence that is not shown; 3 has none

    def test_node_limit_truncates(self):
        g = claim_map.build_map(1, 6, POSTS.get, _incoming, max_nodes=2)
        assert len(g["levels"]) == 2 and g["truncated"] and 1 in g["more"]

    def test_a_link_to_a_post_that_is_not_indexed_is_skipped(self):
        inc = lambda pid: _incoming(pid) + ([{"link_post_id": 99, "claim_post_id": 77, "is_challenge": False}] if pid == 1 else [])
        g = claim_map.build_map(1, 1, POSTS.get, inc)
        assert 77 not in g["levels"] and all(e[0] != 99 for e in g["edges"])


class TestEndpoint:
    def test_map_fields(self, client):
        r = client.get("/api/claims/1/map")
        assert r.status_code == 200
        d = r.json()
        assert d["root"] == 1 and d["depth"] == 3 and d["truncated"] is False
        assert [n["post_id"] for n in d["nodes"]] == [1, 2, 3, 4, 5]
        root = d["nodes"][0]
        assert root == {"post_id": 1, "text": "Root claim.", "vs": 66.7, "support": 10.0, "challenge": 2.0,
                        "total": 12.0, "is_active": True, "level": 0, "more": False}
        e = {x["link_post_id"]: x for x in d["edges"]}
        assert e[10] == {"link_post_id": 10, "from": 2, "to": 1, "is_challenge": False, "contribution": 1.5,
                         "link_support": 2.0, "link_challenge": 0.0, "link_vs": 100.0}
        assert e[11]["is_challenge"] is True and e[11]["contribution"] == -0.75

    def test_depth_parameter_and_more_flag(self, client):
        d = client.get("/api/claims/1/map?depth=1").json()
        assert [n["post_id"] for n in d["nodes"]] == [1, 2, 3]
        assert {n["post_id"]: n["more"] for n in d["nodes"]} == {1: False, 2: True, 3: False}
        assert client.get("/api/claims/1/map?depth=0").status_code == 422
        assert client.get("/api/claims/1/map?depth=7").status_code == 422

    def test_hidden_text_stays_hidden(self, client):
        d = client.get("/api/claims/1/map").json()
        assert {n["post_id"]: n["text"] for n in d["nodes"]}[3] == "[hidden]"

    def test_an_unreadable_contribution_is_null_not_an_error(self, client, monkeypatch):
        monkeypatch.delitem(CONTRIB, (2, 12))
        d = client.get("/api/claims/1/map").json()
        assert {x["link_post_id"]: x["contribution"] for x in d["edges"]}[12] is None

    def test_contributions_are_read_once_a_minute(self, client, monkeypatch):
        calls = []
        orig = sys.modules["chain.chain_db"].compute_edge_contribution
        monkeypatch.setattr(sys.modules["chain.chain_db"], "compute_edge_contribution",
                            lambda db, t, l: calls.append((t, l)) or orig(db, t, l))
        client.get("/api/claims/1/map")
        n = len(calls)
        client.get("/api/claims/1/map")
        assert n == 4 and len(calls) == n      # four links within depth 3; the second request reads none

    def test_links_and_unknown_are_404(self, client):
        assert client.get("/api/claims/10/map").status_code == 404
        assert client.get("/api/claims/999/map").status_code == 404

    def test_a_claim_with_no_evidence_is_one_node(self, client):
        d = client.get("/api/claims/3/map").json()
        assert len(d["nodes"]) == 1 and d["edges"] == []


def test_rate_limit_is_declared():
    limits = json.loads((ROOT / "ops" / "rate_limits.json").read_text())["endpoints"]
    assert limits["/api/claims/{post_id}/map"] == 30
