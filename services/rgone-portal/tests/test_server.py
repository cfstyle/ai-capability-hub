from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


def test_submit_article_rejects_empty_fields() -> None:
    res = asyncio.run(server.submit_article_to_square(title="  ", summary="摘要", content="正文"))
    assert res["success"] is False
    assert res["error_code"] == "INVALID_PARAMS"


def test_submit_article_requires_hub_user_header(monkeypatch) -> None:
    monkeypatch.setattr(server, "MOCK_MODE", False)
    monkeypatch.setattr(server, "RGONE_INTERNAL_SECRET", "sec-123")
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={}))
    res = asyncio.run(server.submit_article_to_square(title="案例", summary="摘要", content="正文"))
    assert res["success"] is False
    assert res["error_code"] == "INVALID_CREDENTIALS"


def test_submit_article_posts_to_rgone_internal_submit(monkeypatch) -> None:
    captured: dict = {}

    class MockAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return httpx.Response(201, json={"id": 42, "title": json["title"], "review_status": "pending"})

    monkeypatch.setattr(server, "MOCK_MODE", False)
    monkeypatch.setattr(server, "RGONE_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(server, "RGONE_INTERNAL_SECRET", "hub-secret-2026")
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={"X-Hub-User-Id": "06700956"}))
    monkeypatch.setattr(server.httpx, "AsyncClient", MockAsyncClient)

    res = asyncio.run(
        server.submit_article_to_square(
            title="智能风控问答实践",
            summary="总结风控助手落地经验",
            content="# 正文\n详细步骤",
            category="实战案例",
            tags=["风控", "DSH"],
        )
    )
    assert res["success"] is True
    assert res["id"] == 42
    assert res["review_status"] == "pending"
    assert "已提交待管理员审核" in res["message"]
    assert captured["url"] == "http://127.0.0.1:8000/api/v1/articles/internal/submit"
    assert captured["headers"] == {"X-Internal-Secret": "hub-secret-2026"}
    assert captured["json"]["emp_no"] == "06700956"
    assert captured["json"]["tags"] == ["风控", "DSH"]
