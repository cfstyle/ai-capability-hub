"""hub-core 临时产物端点 (/artifacts) 与 X-Hub-Client / X-Hub-Caller-Source 透传单测。"""

from __future__ import annotations

import os
import sys
import time
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.api.artifacts import (
    artifacts_router,
    cleanup_expired_artifacts,
    resolve_public_artifacts_url,
)
from src.governance.auth import (
    current_caller_source_cv,
    current_client_hint_cv,
    get_current_caller_source,
    get_current_client_hint,
)
from src.gateway.aggregator import HubAggregator


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(artifacts_router)
    return app


def test_resolve_public_artifacts_url_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HUB_PUBLIC_ARTIFACTS_URL", raising=False)
    monkeypatch.setenv("HUB_PUBLIC_MCP_URL", "http://32.13.26.153:8001/mcp")
    assert resolve_public_artifacts_url() == "http://32.13.26.153:8001/mcp-artifacts"

    monkeypatch.setenv("HUB_PUBLIC_ARTIFACTS_URL", "https://custom.example/files/")
    assert resolve_public_artifacts_url() == "https://custom.example/files"


def test_artifacts_inline_attachment_and_security_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUB_ARTIFACTS_DIR", str(tmp_path))
    monkeypatch.setenv("HUB_ARTIFACTS_TTL_HOURS", "24")
    app = _build_test_app()
    client = TestClient(app)

    aid = uuid.uuid4().hex
    target_dir = tmp_path / aid
    target_dir.mkdir()
    (target_dir / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (target_dir / "报表.xlsx").write_bytes(b"PK\x03\x04fake")
    (target_dir / "evil.exe").write_bytes(b"MZ")

    # 1. PNG -> inline
    r_png = client.get(f"/artifacts/{aid}/chart.png")
    assert r_png.status_code == 200
    assert r_png.headers["content-disposition"].startswith("inline;")
    assert r_png.headers["x-content-type-options"] == "nosniff"
    assert r_png.content.startswith(b"\x89PNG")

    # 2. XLSX -> attachment + RFC 5987 UTF-8 filename
    r_xlsx = client.get(f"/artifacts/{aid}/%E6%8A%A5%E8%A1%A8.xlsx")
    assert r_xlsx.status_code == 200
    cd = r_xlsx.headers["content-disposition"]
    assert cd.startswith("attachment;")
    assert "filename*=UTF-8''" in cd

    # 3. 非白名单后缀 -> 400
    assert client.get(f"/artifacts/{aid}/evil.exe").status_code == 400

    # 4. 非法 artifact_id -> 400
    assert client.get("/artifacts/not-a-uuid/chart.png").status_code == 400

    # 5. 路径穿越 -> 400 / 404
    assert client.get(f"/artifacts/{aid}/..%2Fsecret.png").status_code in (400, 404)

    # 6. 不存在文件 -> 404
    assert client.get(f"/artifacts/{aid}/missing.png").status_code == 404


def test_artifacts_ttl_cleanup(tmp_path: Path) -> None:
    old_id = uuid.uuid4().hex
    fresh_id = uuid.uuid4().hex
    old_dir = tmp_path / old_id
    fresh_dir = tmp_path / fresh_id
    old_dir.mkdir()
    fresh_dir.mkdir()
    (old_dir / "old.png").write_bytes(b"old")
    (fresh_dir / "new.png").write_bytes(b"new")

    expired_ts = time.time() - 3 * 3600
    os.utime(old_dir, (expired_ts, expired_ts))

    removed = cleanup_expired_artifacts(tmp_path, ttl_hours=1, force=True)
    assert removed == 1
    assert not old_dir.exists()
    assert fresh_dir.exists()


def test_aggregator_passes_client_hint_and_caller_source(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_headers: dict[str, str] = {}

    class DummyTransport:
        def __init__(self, url: str, headers: dict[str, str] | None = None) -> None:
            nonlocal captured_headers
            captured_headers = dict(headers or {})

    class DummyClient:
        def __init__(self, transport) -> None:
            self.transport = transport

    monkeypatch.setattr("src.gateway.aggregator.StreamableHttpTransport", DummyTransport)
    monkeypatch.setattr("src.gateway.aggregator.Client", DummyClient)

    agg = HubAggregator()
    captured_factory = None

    class DummyProxy:
        def __init__(self, client_factory) -> None:
            nonlocal captured_factory
            captured_factory = client_factory

    monkeypatch.setattr("src.gateway.aggregator.FastMCPProxy", DummyProxy)
    monkeypatch.setattr(agg.mcp, "mount", lambda proxy, namespace: None)

    agg.mount_service("echarts-viz", "http://127.0.0.1:8091/mcp")
    assert captured_factory is not None

    t_src = current_caller_source_cv.set("librechat")
    t_hint = current_client_hint_cv.set("onechat")
    try:
        assert get_current_caller_source() == "librechat"
        assert get_current_client_hint() == "onechat"
        captured_factory()
    finally:
        current_client_hint_cv.reset(t_hint)
        current_caller_source_cv.reset(t_src)

    assert captured_headers.get("X-Hub-Caller-Source") == "librechat"
    assert captured_headers.get("X-Hub-Client") == "onechat"
