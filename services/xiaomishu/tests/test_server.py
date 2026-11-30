from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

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
