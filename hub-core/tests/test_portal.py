"""公开能力门户 (Capability Portal) API 测试

覆盖：
1. 匿名免登录访问校验（不带任何 Token / API Key）
2. 数据脱敏检查（严禁暴露真实 upstream endpoint_url 与 owner 内部隐私）
3. 服务状态安全边界（非 active 服务严禁在卡片列表中暴露，请求返回 404）
4. 真实调用统计与日志驱动验证（调用日志写入后统计真实递增，无数据时展示 0）
5. 统一 MCP Gateway 对接信息推导与认证说明
"""

import pytest
from fastapi.testclient import TestClient

from src.main import build_app
from src.registry.models import (
    RegisteredTool,
    ServiceRegistration,
    ServiceStatus,
    ToolRiskLevel,
)
from src.registry.store import RegistryStore


@pytest.fixture
def test_client(tmp_path, monkeypatch):
    """构建测试客户端并隔离测试数据库"""
    from src.config import load_config

    monkeypatch.setenv("HUB_DATABASE_URL", f"sqlite:///{tmp_path / 'portal_test.db'}")
    monkeypatch.setenv("HUB_UPSTREAM_SERVICES", "[]")
    load_config.cache_clear()
    isolated_app = build_app()
    with TestClient(isolated_app) as client:
        store = isolated_app.state.store
        yield client, store


def test_portal_anonymous_access_overview(test_client):
    """测试完全免登访问 /api/v1/portal/overview"""
    client, store = test_client
    # 不传任何 X-API-Key 或 Authorization
    resp = client.get("/api/v1/portal/overview")
    assert resp.status_code == 200
    data = resp.json()
    assert "services_count" in data
    assert "tools_count" in data
    assert "total_calls" in data
    assert "daily_trends" in data
    assert len(data["daily_trends"]) == 7


def test_portal_desensitization_and_filtering(test_client):
    """测试能力列表的严格脱敏与状态隔离边界"""
    client, store = test_client

    import asyncio

    async def _setup():
        # 1. 注册 active 服务
        svc_active = ServiceRegistration(
            service_id="knowledge_qa",
            name="企业知识问答服务",
            endpoint_url="http://192.168.1.100:8081/mcp",
            description="面向企业内部文档的智能检索问答",
            owner="infra-secret-user",
            category="知识检索",
            auth_mode="platform_sso",
            auth_label="Hub 统一认证",
        )
        await store.register_service(svc_active)

        # 2. 注册已停用的内部服务
        svc_inactive = ServiceRegistration(
            service_id="internal_draft",
            name="内部未发布测试服务",
            endpoint_url="http://127.0.0.1:9999/mcp",
            description="内部草稿，不应对外暴露",
            owner="admin-private",
        )
        await store.register_service(svc_inactive)
        await store.update_service_status("internal_draft", ServiceStatus.INACTIVE)

        # 3. 添加工具
        tool = RegisteredTool(
            service_id="knowledge_qa",
            name="search_docs",
            description="检索内部知识库文档",
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
            risk_level=ToolRiskLevel.L0,
        )
        await store.save_tools("knowledge_qa", [tool])

    asyncio.run(_setup())

    # 匿名拉取公开能力列表
    resp = client.get("/api/v1/portal/capabilities")
    assert resp.status_code == 200
    items = resp.json()

    # 1. 过滤校验：仅 active 服务展示，inactive 服务被完全剔除
    service_ids = [item["id"] for item in items]
    assert "knowledge_qa" in service_ids
    assert "internal_draft" not in service_ids

    # 2. 脱敏校验：严禁包含 endpoint_url 和 owner
    for item in items:
        assert "endpoint_url" not in item
        assert "owner" not in item
        # 文本中不得泄露上游内网 IP 端口
        content_str = str(item)
        assert "192.168.1.100" not in content_str
        assert "127.0.0.1" not in content_str
        assert "infra-secret-user" not in content_str

    # 3. 详情接口安全隔离测试
    # 请求 active 服务详情应成功
    detail_resp = client.get("/api/v1/portal/capabilities/knowledge_qa")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["name"] == "企业知识问答服务"
    assert "endpoint_url" not in detail
    assert "owner" not in detail
    assert "gateway_url" in detail
    assert detail["protocol"] == "Streamable HTTP"
    assert detail["auth_label"] == "Hub 统一认证"
    assert len(detail["tools"]) == 1
    assert detail["tools"][0]["name"] == "search_docs"

    # 请求 inactive 服务详情应直接 404，不向外界泄露存在性
    inactive_resp = client.get("/api/v1/portal/capabilities/internal_draft")
    assert inactive_resp.status_code == 404


def test_portal_real_statistics_increase(test_client):
    """测试真实调用统计驱动与日志递增，严禁假数据"""
    client, store = test_client
    import uuid
    import asyncio

    unique_svc_id = f"stat_{uuid.uuid4().hex[:6]}"

    async def _setup():
        svc = ServiceRegistration(
            service_id=unique_svc_id,
            name="统计演示服务",
            endpoint_url="http://mock:8080/mcp",
            description="用于测试调用量统计",
            owner="test",
        )
        await store.register_service(svc)

    asyncio.run(_setup())

    # 初始检查
    resp1 = client.get("/api/v1/portal/overview")
    assert resp1.status_code == 200
    initial_calls = resp1.json()["total_calls"]

    # 模拟真实写入 2 条调用日志
    async def _log_calls():
        await store.save_invocation_log({
            "service_id": unique_svc_id,
            "tool_name": f"{unique_svc_id}__test_tool",
            "result_status": "success",
            "duration_ms": 12.5,
        })
        await store.save_invocation_log({
            "service_id": unique_svc_id,
            "tool_name": f"{unique_svc_id}__test_tool",
            "result_status": "success",
            "duration_ms": 15.0,
        })

    asyncio.run(_log_calls())

    # 再次刷新概览：total_calls 真实递增 2
    resp2 = client.get("/api/v1/portal/overview")
    assert resp2.status_code == 200
    assert resp2.json()["total_calls"] == initial_calls + 2

    # 检查能力列表中的调用次数
    caps_resp = client.get("/api/v1/portal/capabilities")
    assert caps_resp.status_code == 200
    items = caps_resp.json()
    stat_item = next(it for it in items if it["id"] == unique_svc_id)
    assert stat_item["call_count"] == 2


def test_portal_my_usage_requires_auth_and_aggregates(test_client):
    """测试 /api/v1/portal/my-usage 鉴权及按员工聚合统计"""
    client, store = test_client

    import asyncio
    from datetime import datetime, timezone
    from src.governance.auth import USER_SCOPES, create_access_token

    # 未登录应返回 401
    unauth = client.get("/api/v1/portal/my-usage")
    assert unauth.status_code == 401

    user_id = "emp-usage-001"
    other_user = "emp-usage-002"
    svc_a = "svc_usage_alpha"
    svc_b = "svc_usage_beta"
    now_iso = datetime.now(timezone.utc).isoformat()

    async def _setup():
        await store.register_service(ServiceRegistration(
            service_id=svc_a,
            name="债券估值查询",
            endpoint_url="http://mock:8081/mcp",
            description="A",
            owner="test",
        ))
        await store.register_service(ServiceRegistration(
            service_id=svc_b,
            name="利率曲线分析",
            endpoint_url="http://mock:8082/mcp",
            description="B",
            owner="test",
        ))
        await store.save_invocation_log({
            "timestamp": now_iso,
            "user_id": user_id,
            "service_id": svc_a,
            "tool_name": f"{svc_a}__query",
            "result_status": "success",
            "duration_ms": 10.0,
        })
        await store.save_invocation_log({
            "timestamp": now_iso,
            "user_id": user_id,
            "service_id": svc_a,
            "tool_name": f"{svc_a}__query",
            "result_status": "error",
            "duration_ms": 20.0,
        })
        await store.save_invocation_log({
            "timestamp": now_iso,
            "user_id": user_id,
            "service_id": svc_b,
            "tool_name": f"{svc_b}__curve",
            "result_status": "success",
            "duration_ms": 15.0,
        })
        # 其他员工的调用不应混入
        await store.save_invocation_log({
            "timestamp": now_iso,
            "user_id": other_user,
            "service_id": svc_a,
            "tool_name": f"{svc_a}__query",
            "result_status": "success",
            "duration_ms": 10.0,
        })

    asyncio.run(_setup())

    token = create_access_token(user_id=user_id, scopes=USER_SCOPES)
    resp = client.get("/api/v1/portal/my-usage", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["today_calls"] == 3
    assert data["month_calls"] == 3
    assert data["total_calls"] == 3
    assert data["success_rate"] == 66.7
    assert len(data["daily_trends"]) == 7
    assert data["daily_trends"][-1]["calls"] == 3
    assert data["daily_trends"][-1]["success_calls"] == 2
    assert len(data["top_services"]) == 2
    assert data["top_services"][0]["service_id"] == svc_a
    assert data["top_services"][0]["service_name"] == "债券估值查询"
    assert data["top_services"][0]["calls"] == 2
    assert data["top_services"][0]["success_rate"] == 50.0
    assert data["top_services"][1]["service_id"] == svc_b
    assert data["top_services"][1]["calls"] == 1
    assert data["top_services"][1]["success_rate"] == 100.0


def test_portal_access_status_state_machine_and_my_mcp_count(test_client):
    """验证单一真值状态模型：L0 自动可用、>L0 需申请与审批、my_mcp_count 与 effective_enabled 严格一致"""
    client, store = test_client

    import asyncio
    from src.governance.auth import ADMIN_SCOPES, USER_SCOPES, create_access_token
    from src.registry.models import PermissionRequestReview, PermissionRequestStatus, RegisteredTool, ToolRiskLevel

    svc_l0 = "svc_l0_builtin"
    svc_l1 = "svc_l1_sensitive"

    async def _setup():
        await store.register_service(ServiceRegistration(
            service_id=svc_l0,
            name="L0 公共通知",
            endpoint_url="http://mock:8090/mcp",
            description="L0 服务",
            owner="test",
        ))
        await store.save_tools(svc_l0, [
            RegisteredTool(
                id=f"{svc_l0}__notify",
                service_id=svc_l0,
                name="notify",
                description="发通知",
                input_schema={},
                risk_level=ToolRiskLevel.L0,
            ),
        ])
        await store.register_service(ServiceRegistration(
            service_id=svc_l1,
            name="L1 敏感查询",
            endpoint_url="http://mock:8091/mcp",
            description="L1 服务",
            owner="test",
        ))
        await store.save_tools(svc_l1, [
            RegisteredTool(
                id=f"{svc_l1}__query_secret",
                service_id=svc_l1,
                name="query_secret",
                description="查敏感数据",
                input_schema={},
                risk_level=ToolRiskLevel.L1,
            ),
        ])

    asyncio.run(_setup())

    new_emp = "09998888"
    emp_headers = {"Authorization": f"Bearer {create_access_token(user_id=new_emp, scopes=USER_SCOPES)}"}

    # 1. 全新员工首次登录：L0 auto_granted 且 effective_enabled=True；L1 unapplied 且 effective_enabled=False
    caps_resp = client.get("/api/v1/portal/capabilities", headers=emp_headers)
    assert caps_resp.status_code == 200
    caps = {item["id"]: item for item in caps_resp.json()}
    assert caps[svc_l0]["risk_level"] == "L0"
    assert caps[svc_l0]["access_status"] == "auto_granted"
    assert caps[svc_l0]["user_enabled"] is True
    assert caps[svc_l0]["effective_enabled"] is True

    assert caps[svc_l1]["risk_level"] == "L1"
    assert caps[svc_l1]["access_status"] == "unapplied"
    assert caps[svc_l1]["effective_enabled"] is False

    overview_resp = client.get("/api/v1/portal/overview", headers=emp_headers)
    assert overview_resp.status_code == 200
    expected_count = sum(1 for item in caps.values() if item["effective_enabled"])
    assert overview_resp.json()["my_mcp_count"] == expected_count

    # 1.5 新员工 /my-mcps 列表应包含自动放行的 active L0 服务，使抽屉列表与角标计数口径一致
    my_mcps_resp = client.get("/api/v1/portal/my-mcps", headers=emp_headers)
    assert my_mcps_resp.status_code == 200
    my_mcps = {item["service_id"]: item for item in my_mcps_resp.json()}
    assert svc_l0 in my_mcps
    assert my_mcps[svc_l0]["access_status"] == "auto_granted"
    assert my_mcps[svc_l0]["effective_enabled"] is True
    assert "notify" in my_mcps[svc_l0]["approved_tools"]
    assert svc_l1 not in my_mcps
    assert sum(1 for item in my_mcps.values() if item["effective_enabled"]) == expected_count

    # 2. 未获批的 L1 服务禁止通过偏好接口直接开启
    forbidden_toggle = client.put(
        f"/api/v1/portal/my-mcps/{svc_l1}/toggle",
        json={"enabled": True},
        headers=emp_headers,
    )
    assert forbidden_toggle.status_code == 403

    # 3. 提交权限申请 -> pending；管理员驳回 -> rejected；再次申请并审批通过 -> granted & effective_enabled=True
    req_resp = client.post(
        "/api/v1/portal/permission-requests",
        json={
            "user_id": new_emp,
            "user_name": "新员工",
            "service_id": svc_l1,
            "service_name": "L1 敏感查询",
            "tool_ids": [f"{svc_l1}__query_secret"],
            "reason": "业务需要",
        },
        headers=emp_headers,
    )
    assert req_resp.status_code == 200
    req_id_1 = req_resp.json()["id"]

    caps_pending = {item["id"]: item for item in client.get("/api/v1/portal/capabilities", headers=emp_headers).json()}
    assert caps_pending[svc_l1]["access_status"] == "pending"
    assert caps_pending[svc_l1]["effective_enabled"] is False

    asyncio.run(store.review_permission_request(
        req_id_1,
        PermissionRequestReview(status=PermissionRequestStatus.REJECTED, review_comment="暂不通过"),
    ))
    caps_rejected = {item["id"]: item for item in client.get("/api/v1/portal/capabilities", headers=emp_headers).json()}
    assert caps_rejected[svc_l1]["access_status"] == "rejected"
    assert caps_rejected[svc_l1]["effective_enabled"] is False

    req_resp_2 = client.post(
        "/api/v1/portal/permission-requests",
        json={
            "user_id": new_emp,
            "user_name": "新员工",
            "service_id": svc_l1,
            "service_name": "L1 敏感查询",
            "tool_ids": [f"{svc_l1}__query_secret"],
            "reason": "补充说明后重新申请",
        },
        headers=emp_headers,
    )
    assert req_resp_2.status_code == 200
    req_id_2 = req_resp_2.json()["id"]
    asyncio.run(store.review_permission_request(
        req_id_2,
        PermissionRequestReview(status=PermissionRequestStatus.APPROVED, review_comment="同意开通"),
    ))

    caps_granted = {item["id"]: item for item in client.get("/api/v1/portal/capabilities", headers=emp_headers).json()}
    assert caps_granted[svc_l1]["access_status"] == "granted"
    assert caps_granted[svc_l1]["user_enabled"] is True
    assert caps_granted[svc_l1]["effective_enabled"] is True
    overview_after_grant = client.get("/api/v1/portal/overview", headers=emp_headers).json()
    assert overview_after_grant["my_mcp_count"] == expected_count + 1

    # 4. 用户关闭 L1 开关 -> user_enabled=False, effective_enabled=False，my_mcp_count 同步 -1
    toggle_off = client.put(
        f"/api/v1/portal/my-mcps/{svc_l1}/toggle",
        json={"enabled": False},
        headers=emp_headers,
    )
    assert toggle_off.status_code == 200
    assert toggle_off.json()["user_enabled"] is False
    assert toggle_off.json()["effective_enabled"] is False
    assert client.get("/api/v1/portal/overview", headers=emp_headers).json()["my_mcp_count"] == expected_count


def test_portal_capability_detail_reads_quickstart_markdown(test_client, tmp_path, monkeypatch):
    """测试能力详情自动读取对应服务目录下的 QUICKSTART.md"""
    client, store = test_client
    import asyncio

    services_dir = tmp_path / "services"
    svc_dir = services_dir / "echarts-viz"
    svc_dir.mkdir(parents=True)
    (svc_dir / "QUICKSTART.md").write_text("# 快速上手\n> 帮我画张柱状图\n", encoding="utf-8")
    monkeypatch.setenv("SERVICES_DIR", str(services_dir))

    async def _setup():
        await store.register_service(
            ServiceRegistration(
                service_id="echarts-viz",
                name="ECharts 数据可视化",
                endpoint_url="http://127.0.0.1:8091/mcp",
                description="图表服务",
                category="数据分析",
            )
        )
        await store.register_service(
            ServiceRegistration(
                service_id="no-doc-svc",
                name="无文档服务",
                endpoint_url="http://127.0.0.1:8099/mcp",
                description="暂无文档",
                category="通用",
            )
        )

    asyncio.run(_setup())

    resp1 = client.get("/api/v1/portal/capabilities/echarts-viz")
    assert resp1.status_code == 200
    assert "帮我画张柱状图" in resp1.json()["quickstart_markdown"]

    resp2 = client.get("/api/v1/portal/capabilities/no-doc-svc")
    assert resp2.status_code == 200
    assert resp2.json()["quickstart_markdown"] == ""
