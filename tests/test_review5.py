# app/tests/test_review5.py — patch_ai_input_caps, patch_generate_refresh_preserves
"""
Two findings from the report of 2026-12-16:
  - the cleanup and moderate routes sent strings of any length to the model on one budget unit;
  - POST /article/{topic}/generate with refresh=true replaced a curated article wholesale, on a public route.
"""
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import articles.article_routes as ar  # noqa: E402
import articles.article_store as store  # noqa: E402


class TestInputCaps:
    def test_limits(self):
        ar.CleanupRequest(text="x" * ar.CLEANUP_TEXT_MAX, topic="t" * ar.CLEANUP_TOPIC_MAX, paragraph="p" * ar.CLEANUP_PARAGRAPH_MAX)
        ar.CleanupRequest(text="a claim")                      # topic and paragraph stay optional
        for kw in ({"text": "x" * (ar.CLEANUP_TEXT_MAX + 1)},
                   {"text": "x", "topic": "t" * (ar.CLEANUP_TOPIC_MAX + 1)},
                   {"text": "x", "paragraph": "p" * (ar.CLEANUP_PARAGRAPH_MAX + 1)}):
            with pytest.raises(ValidationError):
                ar.CleanupRequest(**kw)

    def test_a_claim_and_its_paragraph_fit(self):
        assert ar.CLEANUP_TEXT_MAX >= 500 and ar.CLEANUP_PARAGRAPH_MAX >= ar.CLEANUP_TEXT_MAX

    def test_both_model_routes_use_the_capped_request(self):
        src = (ROOT / "articles" / "article_routes.py").read_text()
        assert "def cleanup_sentence_endpoint(req: CleanupRequest, request: Request)" in src
        assert "def moderate_endpoint(req: CleanupRequest, request: Request)" in src


class TestGenerateRefresh:
    @pytest.fixture()
    def calls(self, monkeypatch):
        seen = {"refresh": [], "generate": [], "article": {"article_id": 1, "sections": []}}
        monkeypatch.setattr(store, "ensure_tables", lambda db: None)
        monkeypatch.setattr(store, "get_article", lambda db, topic: seen["article"])
        monkeypatch.setattr(store, "refresh_article", lambda db, topic: seen["refresh"].append(topic) or 3)
        monkeypatch.setattr(ar, "_generate_and_store",
                            lambda topic, db, refresh: seen["generate"].append((topic, refresh)) or {"generated": True})
        monkeypatch.setattr(ar, "_enrich_sentences", lambda article, db=None: {"enriched": article})
        return seen

    def run(self, refresh):
        fn = ar.generate_article_endpoint
        fn = getattr(fn, "__wrapped__", fn)                    # past the rate-limit decorator
        return fn("Topic", ar.GenerateRequest(refresh=refresh), request=None, db=object())

    def test_refresh_of_an_existing_article_adds_and_keeps(self, calls):
        out = self.run(True)
        assert calls["refresh"] == ["Topic"] and calls["generate"] == []
        assert out == {"enriched": calls["article"]}

    def test_refresh_of_a_topic_with_no_article_generates_it(self, calls):
        calls["article"] = None
        assert self.run(True) == {"generated": True}
        assert calls["refresh"] == [] and calls["generate"] == [("Topic", False)]

    def test_without_refresh_nothing_changes(self, calls):
        assert self.run(False) == {"generated": True}
        assert calls["refresh"] == [] and calls["generate"] == [("Topic", False)]

    def test_a_failed_refresh_is_an_error_not_an_overwrite(self, calls, monkeypatch):
        from fastapi import HTTPException
        def boom(db, topic):
            raise RuntimeError("model down")
        monkeypatch.setattr(store, "refresh_article", boom)
        with pytest.raises(HTTPException) as e:
            self.run(True)
        assert e.value.status_code == 500 and calls["generate"] == []

    def test_no_public_route_asks_for_the_overwrite(self):
        src = (ROOT / "articles" / "article_routes.py").read_text()
        assert src.count("_generate_and_store(topic, db, refresh=False)") == 2
        assert "refresh=req.refresh" not in src and "refresh=True" not in src
