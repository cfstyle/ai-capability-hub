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


def test_create_analysis_share_requires_hub_user_header(monkeypatch) -> None:
    monkeypatch.setattr(server, "MOCK_MODE", False)
    monkeypatch.setattr(server, "RGONE_INTERNAL_SECRET", "sec-123")
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={}))
    res = asyncio.run(server.create_analysis_share(title="巡检报告", markdown="## 结论\n正常"))
    assert res["success"] is False
    assert res["error_code"] == "INVALID_CREDENTIALS"


def test_create_analysis_share_posts_and_overrides_public_url(monkeypatch) -> None:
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
            return httpx.Response(
                201,
                json={
                    "short_code": "AbCd1234",
                    "share_url": "http://10.20.30.40:8000/s/AbCd1234",
                    "title": json["title"],
                    "access_scope": json["access_scope"],
                },
            )

    monkeypatch.setattr(server, "MOCK_MODE", False)
    monkeypatch.setattr(server, "RGONE_BASE_URL", "http://10.20.30.40:8000")
    monkeypatch.setattr(server, "RGONE_PUBLIC_URL", "http://one.rg")
    monkeypatch.setattr(server, "RGONE_INTERNAL_SECRET", "hub-secret-2026")
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={"X-Hub-User-Id": "06700956"}))
    monkeypatch.setattr(server.httpx, "AsyncClient", MockAsyncClient)

    res = asyncio.run(
        server.create_analysis_share(
            title="昨日失败批处理巡检",
            markdown="## 汇总\n共 2 笔异常",
            question="巡检昨日失败批处理",
            description="每日 8:30 自动巡检",
        )
    )
    assert res["success"] is True
    assert res["short_code"] == "AbCd1234"
    assert res["share_url"] == "http://one.rg/s/AbCd1234"
    assert res["cover_url"] == "http://one.rg/s/AbCd1234/cover.jpg"
    assert captured["url"] == "http://10.20.30.40:8000/api/v1/shares/internal/create"
    assert captured["headers"] == {"X-Internal-Secret": "hub-secret-2026"}
    assert captured["json"]["emp_no"] == "06700956"


def test_create_analysis_share_mock_returns_cover_url(monkeypatch) -> None:
    monkeypatch.setattr(server, "MOCK_MODE", True)
    monkeypatch.setattr(server, "RGONE_PUBLIC_URL", "http://one.rg/")
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={"X-Hub-User-Id": "06700956"}))
    res = asyncio.run(server.create_analysis_share(title="模拟巡检", markdown="## 结论\n正常"))
    assert res["success"] is True
    assert res["share_url"] == "http://one.rg//s/Mock8AbC" or res["share_url"] == "http://one.rg/s/Mock8AbC"
    assert res["cover_url"] == f"{res['share_url'].rstrip('/')}/cover.jpg"
