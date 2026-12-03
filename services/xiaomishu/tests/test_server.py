from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace

from fastmcp import Client
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


def test_build_message_content_with_title_and_source() -> None:
    fixed_time = datetime(2026, 11, 27, 14, 30, 0, tzinfo=timezone(timedelta(hours=8)))
    text = server._build_message_content("请于15:00参加评审会", title="会议提醒", now_bj=fixed_time)
    assert text == "时间: 2026-11-27 14:30:00\n来源: RgOne\n【会议提醒】\n请于15:00参加评审会"


def test_build_message_content_no_duplicate_source() -> None:
    fixed_time = datetime(2026, 11, 27, 14, 30, 0, tzinfo=timezone(timedelta(hours=8)))
    text = server._build_message_content("来源: RgOne\n测试正文", now_bj=fixed_time)
    assert text.count("来源: RgOne") == 1


def test_send_wecom_to_self_mock_success() -> None:
    result = asyncio.run(server.send_wecom_to_self(content="今天下班前记得提交周报", title="待办"))
    assert result["success"] is True
    assert result["mock"] is True
    assert result["data"]["touser"] == server.MOCK_DEFAULT_USER
    assert "来源: RgOne" in result["data"]["final_content"]
    assert "【待办】" in result["data"]["final_content"]


def test_send_wecom_to_self_rejects_empty_content() -> None:
    result = asyncio.run(server.send_wecom_to_self(content="   "))
    assert result["success"] is False
    assert result["error_code"] == "INVALID_PARAMS"


def test_mcp_tool_schema_exposes_no_recipient_fields() -> None:
    async def _list_tools():
        async with Client(server.mcp) as client:
            return await client.list_tools()

    tools = asyncio.run(_list_tools())
    tool = next(t for t in tools if t.name == "send_wecom_to_self")
    properties = set((tool.inputSchema or {}).get("properties", {}).keys())
    assert properties == {"content", "title"}
    assert properties.isdisjoint({"touser", "receiver", "user_id", "emp_no", "to"})


class _MockHttpRecorder:
    def __init__(self) -> None:
        self.call_count = 0
        self.payloads: list[dict] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorder = self

        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb) -> None:
                return None

            async def post(self, url: str, **kwargs):
                recorder.call_count += 1
                recorder.payloads.append(kwargs.get("json") or kwargs.get("data") or {})
                return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

        monkeypatch.setattr(server, "MOCK_MODE", False)
        monkeypatch.setattr(server, "XIAOMISHU_PUSH_URL", "http://127.0.0.1:9999/mock-push")
        monkeypatch.setattr(server.httpx, "AsyncClient", _FakeAsyncClient)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Hub-User-Id": ""},
        {"X-Hub-User-Id": "   "},
        {"X-Hub-User-Id": "guest"},
        {"X-Hub-User-Id": "@all"},
        {"X-Hub-User-Id": "@ALL"},
        {"X-Hub-User-Id": "all"},
        {"X-Hub-User-Id": "06700956|00000001"},
        {"X-Hub-User-Id": "06700956,00000001"},
        {"X-Hub-User-Id": "06700956;00000001"},
        {"X-Hub-User-Id": "06700956 00000001"},
    ],
)
def test_send_wecom_to_self_blocks_invalid_user_headers_without_http_call(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    recorder = _MockHttpRecorder()
    recorder.install(monkeypatch)
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers=headers))

    result = asyncio.run(server.send_wecom_to_self(content="安全测试消息"))
    assert result["success"] is False
    assert recorder.call_count == 0


@pytest.mark.parametrize(
    "bad_emp_no",
    ["", "   ", "@all", "@ALL", "all", "06700956|00000001", "06700956,00000001", "abc*"],
)
def test_post_secretary_api_hard_assertion_raises_without_http_call(
    monkeypatch: pytest.MonkeyPatch,
    bad_emp_no: str,
) -> None:
    recorder = _MockHttpRecorder()
    recorder.install(monkeypatch)

    with pytest.raises(ValueError):
        asyncio.run(server._post_secretary_api(emp_no=bad_emp_no, final_content="越权测试"))
    assert recorder.call_count == 0


def test_send_wecom_to_self_rejects_injected_touser_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _MockHttpRecorder()
    recorder.install(monkeypatch)
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={"X-Hub-User-Id": "06700956"}))

    with pytest.raises(TypeError):
        asyncio.run(server.send_wecom_to_self(content="注入测试", touser="@all"))  # type: ignore[call-arg]
    assert recorder.call_count == 0


def test_send_wecom_to_self_valid_emp_no_forwards_exact_touser(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _MockHttpRecorder()
    recorder.install(monkeypatch)
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={"X-Hub-User-Id": " 06700956 "}))

    result = asyncio.run(server.send_wecom_to_self(content="正常通知", title="系统提醒"))
    assert result["success"] is True
    assert result["mock"] is False
    assert recorder.call_count == 1
    assert recorder.payloads[0]["touser"] == "06700956"
