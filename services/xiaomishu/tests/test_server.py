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


def test_normalize_allowed_hosts_handles_protocol_and_port() -> None:
    hosts = server._normalize_allowed_hosts("http://one.rg:8001/s, https://10.20.1.2, 10.20.1.3:8080/path")
    assert hosts == {"one.rg", "10.20.1.2", "10.20.1.3"}


def test_build_card_desp_boundary_512_bytes() -> None:
    fixed_time = datetime(2026, 12, 14, 8, 30, 0, tzinfo=timezone(timedelta(hours=8)))
    head = server._build_card_desp("标题", "", now_bj=fixed_time)
    head_bytes = server._utf8_len(head)
    exact_body = "a" * (512 - head_bytes)
    exact_out = server._build_card_desp("标题", exact_body, now_bj=fixed_time)
    assert server._utf8_len(exact_out) == 512
    assert not exact_out.endswith("…")

    over_body = "a" * (512 - head_bytes + 5)
    over_out = server._build_card_desp("标题", over_body, now_bj=fixed_time)
    assert server._utf8_len(over_out) <= 512
    assert over_out.endswith("…")


def test_send_wecom_card_whitelist_dlp_and_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "MOCK_MODE", False)
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={"X-Hub-User-Id": "06700956"}))
    monkeypatch.setattr(
        server,
        "XIAOMISHU_CARD_ALLOWED_HOSTS",
        server._normalize_allowed_hosts("http://one.rg:8001, 10.20.1.5"),
    )

    # 非白名单域名拦截
    bad_url = asyncio.run(
        server.send_wecom_card_to_self(title="巡检", desp="正常内容", url="https://evil.com/s/1")
    )
    assert bad_url["success"] is False
    assert bad_url["error_code"] == "INVALID_PARAMS"

    # DLP 敏感信息拦截
    bad_dlp = asyncio.run(
        server.send_wecom_card_to_self(title="巡检", desp="客户手机 13800138000 异常", url="http://one.rg/s/1")
    )
    assert bad_dlp["success"] is False
    assert bad_dlp["error_code"] == "INVALID_PARAMS"
    assert "手机号" in bad_dlp["message"]

    # dry_run 通过且不消费频控
    server._CARD_RATE_RECORDS.clear()
    server._CARD_DEDUPE_CACHE.clear()
    dry = asyncio.run(
        server.send_wecom_card_to_self(
            title="批处理巡检",
            desp="昨日全部正常",
            url="http://one.rg/s/AbCd1234",
            dry_run=True,
        )
    )
    assert dry["success"] is True
    assert dry["dry_run"] is True
    assert dry["payload"]["touser"] == "06700956"
    assert server._CARD_RATE_RECORDS == {}
    assert server._CARD_DEDUPE_CACHE == {}


def test_send_wecom_card_three_layer_and_quota_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "MOCK_MODE", False)
    monkeypatch.setattr(server, "XIAOMISHU_CARD_PUSH_URL", "http://gateway.internal/001002")
    monkeypatch.setattr(server, "XIAOMISHU_CARD_ALLOWED_HOSTS", {"one.rg"})
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={"X-Hub-User-Id": "06700956"}))
    server._CARD_RATE_RECORDS.clear()
    server._CARD_DEDUPE_CACHE.clear()

    responses: list[Any] = [
        httpx.Response(200, json={"flag": False, "remark": "api_id:001002 拒绝访问"}),
        httpx.Response(200, json={"flag": True, "data": {"errcode": 40003, "errmsg": "invalid user"}}),
        httpx.Response(200, json={"flag": True, "data": {"errcode": 0, "invaliduser": "06700956"}}),
        httpx.TimeoutException("Read timed out"),
    ]

    class _SeqAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def post(self, _url: str, **_kwargs):
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    monkeypatch.setattr(server.httpx, "AsyncClient", _SeqAsyncClient)

    # 1. 网关 flag=false 拒绝：不计入去重/频控
    r1 = asyncio.run(server.send_wecom_card_to_self(title="巡检1", desp="内容A", url="http://one.rg/s/1"))
    assert r1["success"] is False
    assert r1["error_code"] == "DOWNSTREAM_ERROR"
    assert "001002" in r1["message"]
    assert server._CARD_DEDUPE_CACHE == {}

    # 2. 同内容重试，网关受理但企微 errcode!=0 -> 计入去重，返回 DOWNSTREAM_ERROR
    r2 = asyncio.run(server.send_wecom_card_to_self(title="巡检1", desp="内容A", url="http://one.rg/s/1"))
    assert r2["success"] is False
    assert r2["error_code"] == "DOWNSTREAM_ERROR"
    assert "40003" in r2["message"]
    assert len(server._CARD_DEDUPE_CACHE) == 1

    # 3. 不同内容，flag=true 但 invaliduser 非空 -> PARTIAL_DELIVERY
    r3 = asyncio.run(server.send_wecom_card_to_self(title="巡检2", desp="内容B", url="http://one.rg/s/2"))
    assert r3["success"] is False
    assert r3["error_code"] == "PARTIAL_DELIVERY"

    # 4. 超时 -> 计入去重，再次发送同内容触发 RATE_LIMITED
    r4 = asyncio.run(server.send_wecom_card_to_self(title="巡检3", desp="内容C", url="http://one.rg/s/3"))
    assert r4["success"] is False
    assert r4["error_code"] == "DOWNSTREAM_UNAVAILABLE"

    r4_dup = asyncio.run(server.send_wecom_card_to_self(title="巡检3", desp="内容C", url="http://one.rg/s/3"))
    assert r4_dup["success"] is False
    assert r4_dup["error_code"] == "RATE_LIMITED"


def test_send_wecom_card_auto_picurl_and_brand_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "MOCK_MODE", False)
    monkeypatch.setattr(server, "XIAOMISHU_MSG_SOURCE", "RgOne")
    monkeypatch.setattr(server, "XIAOMISHU_CARD_ALLOWED_HOSTS", {"one.rg", "zy.rgrcb.com"})
    monkeypatch.setattr(server, "XIAOMISHU_CARD_DEFAULT_PICURL", "https://zy.rgrcb.com:9540/card-covers/default.jpg")
    monkeypatch.setattr(server, "get_http_request", lambda: SimpleNamespace(headers={"X-Hub-User-Id": "06700956"}))
    server._CARD_RATE_RECORDS.clear()
    server._CARD_DEDUPE_CACHE.clear()

    # 1. /s/ 短链自动推导 cover.jpg，且来源为 One工作台
    short_res = asyncio.run(
        server.send_wecom_card_to_self(
            title="短链卡片",
            desp="详情见链接",
            url="http://one.rg/s/AbCd_123/",
            dry_run=True,
        )
    )
    assert short_res["success"] is True
    assert short_res["payload"]["picurl"] == "http://one.rg/s/AbCd_123/cover.jpg"
    assert "来源: One工作台" in short_res["payload"]["desp"]

    # 2. 非短链回退 XIAOMISHU_CARD_DEFAULT_PICURL
    fallback_res = asyncio.run(
        server.send_wecom_card_to_self(
            title="普通页面卡片",
            desp="详情见首页",
            url="http://one.rg/dashboard",
            dry_run=True,
        )
    )
    assert fallback_res["success"] is True
    assert fallback_res["payload"]["picurl"] == "https://zy.rgrcb.com:9540/card-covers/default.jpg"

    # 3. 回退的默认封面图不在白名单内时应被拦截
    monkeypatch.setattr(server, "XIAOMISHU_CARD_ALLOWED_HOSTS", {"one.rg"})
    blocked_res = asyncio.run(
        server.send_wecom_card_to_self(
            title="白名单拦截",
            desp="默认图不在白名单",
            url="http://one.rg/dashboard",
            dry_run=True,
        )
    )
    assert blocked_res["success"] is False
    assert blocked_res["error_code"] == "INVALID_PARAMS"
    assert "picurl" in blocked_res["message"]
