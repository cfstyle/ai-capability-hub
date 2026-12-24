"""可插拔入站鉴权解析器链 (auth_resolvers) 与 ContextVar 单测。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from jose import jwt

from src.governance.auth import (
    USER_SCOPES,
    TokenPayload,
    create_access_token,
    current_caller_source_cv,
    current_conversation_id_cv,
    current_user_cv,
    get_current_caller_source,
    get_current_conversation_id,
)
from src.governance.auth_resolvers import (
    IngressAuthError,
    IngressAuthResult,
    IngressRequestContext,
    JwtBearerResolver,
    resolve_ingress_auth,
)
from src.main import AuthContextMiddleware


class _FakeStore:
    def __init__(self, revoked: bool = False) -> None:
        self._revoked = revoked

    async def is_token_revoked(self, _sub: str, _iat: int) -> bool:
        return self._revoked


def test_jwt_bearer_resolver_hub_and_rgone_librechat(monkeypatch: pytest.MonkeyPatch) -> None:
    rgone_secret = "auth-resolver-rgone-secret-key-2026"
    monkeypatch.setenv("HUB_RGONE_JWT_SECRET", rgone_secret)
    monkeypatch.setenv("HUB_TRUST_RGONE_ADMIN_JWT", "true")

    # 1. Hub 自签 ide-client JWT
    hub_tok = create_access_token(user_id="06700001", client_id="ide-client")
    ctx_hub = IngressRequestContext(
        path="/mcp",
        headers={
            "authorization": f"Bearer {hub_tok}",
            "x-hub-conversation-id": "conv-hub-001",
        },
        query_params={},
        client_ip="10.0.0.1",
        store=_FakeStore(revoked=False),
    )
    res_hub = asyncio.run(resolve_ingress_auth(ctx_hub))
    assert res_hub is not None
    assert res_hub.user.sub == "06700001"
    assert res_hub.caller_source == "ide-client"
    assert res_hub.conversation_id == "conv-hub-001"

    # 2. RgOne OIDC 透传 employee JWT（client_id="librechat"）
    now = datetime.now(timezone.utc)
    lc_tok = jwt.encode(
        {
            "sub": "06701234",
            "role": "employee",
            "client_id": "librechat",
            "name": "张三",
            "iss": "rgone",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(hours=12)).timestamp()),
        },
        rgone_secret,
        algorithm="HS256",
    )
    ctx_lc = IngressRequestContext(
        path="/mcp",
        headers={
            "authorization": f"Bearer {lc_tok}",
            "x-hub-conversation-id": "conv-lc-999",
        },
        query_params={},
        client_ip="10.0.0.2",
        store=_FakeStore(revoked=False),
    )
    res_lc = asyncio.run(resolve_ingress_auth(ctx_lc))
    assert res_lc is not None
    assert res_lc.user.sub == "06701234"
    assert res_lc.user.scopes == USER_SCOPES
    assert res_lc.caller_source == "librechat"
    assert res_lc.conversation_id == "conv-lc-999"


def test_jwt_bearer_resolver_revoked_and_invalid_fail_closed() -> None:
    tok = create_access_token(user_id="06700099", client_id="ide-client")
    ctx_revoked = IngressRequestContext(
        path="/mcp",
        headers={"authorization": f"Bearer {tok}"},
        query_params={},
        client_ip="10.0.0.3",
        store=_FakeStore(revoked=True),
    )
    with pytest.raises(IngressAuthError) as exc_info:
        asyncio.run(resolve_ingress_auth(ctx_revoked))
    assert exc_info.value.status_code == 401
    assert "吊销" in exc_info.value.detail

    ctx_bad = IngressRequestContext(
        path="/mcp",
        headers={"authorization": "Bearer invalid.jwt.token"},
        query_params={},
        client_ip="10.0.0.3",
        store=_FakeStore(revoked=False),
    )
    with pytest.raises(IngressAuthError) as bad_info:
        asyncio.run(resolve_ingress_auth(ctx_bad))
    assert bad_info.value.status_code == 401


def test_custom_resolver_prepend_and_fail_closed_no_fallback() -> None:
    class _FakeSjtuResolver:
        name = "sjtu-header"

        def can_handle(self, ctx: IngressRequestContext) -> bool:
            return bool(ctx.headers.get("x-sjtu-user"))

        async def resolve(self, ctx: IngressRequestContext) -> IngressAuthResult:
            uid = ctx.headers["x-sjtu-user"]
            if uid == "bad":
                raise IngressAuthError("外部签名无效", status_code=403)
            return IngressAuthResult(
                user=TokenPayload(sub=uid, client_id="sjtu-agent", scopes=USER_SCOPES.copy()),
                caller_source="sjtu-agent",
                conversation_id=ctx.headers.get("x-hub-conversation-id", ""),
                user_question="来自交大连接器的原话",
            )

    chain = (_FakeSjtuResolver(), JwtBearerResolver())
    hub_tok = create_access_token(user_id="06700001", client_id="ide-client")

    # 命中置顶解析器，不走后续 JWT 解析器
    ctx_ok = IngressRequestContext(
        path="/mcp",
        headers={
            "x-sjtu-user": "06708888",
            "authorization": f"Bearer {hub_tok}",
            "x-hub-conversation-id": "sjtu-conv-1",
        },
        query_params={},
        client_ip="10.0.0.9",
    )
    res_ok = asyncio.run(resolve_ingress_auth(ctx_ok, resolvers=chain))
    assert res_ok is not None
    assert res_ok.user.sub == "06708888"
    assert res_ok.caller_source == "sjtu-agent"
    assert res_ok.user_question == "来自交大连接器的原话"

    # 置顶解析器抛出 IngressAuthError 时立即 Fail-Closed，严禁回落后续 JWT 解析器
    ctx_fail = IngressRequestContext(
        path="/mcp",
        headers={
            "x-sjtu-user": "bad",
            "authorization": f"Bearer {hub_tok}",
        },
        query_params={},
        client_ip="10.0.0.9",
    )
    with pytest.raises(IngressAuthError) as exc_info:
        asyncio.run(resolve_ingress_auth(ctx_fail, resolvers=chain))
    assert exc_info.value.status_code == 403


def test_middleware_sets_and_resets_context_vars() -> None:
    tok = create_access_token(user_id="06701111", client_id="librechat")
    seen = {}

    async def _inner(scope, receive, send):
        seen["user"] = current_user_cv.get().sub
        seen["source"] = get_current_caller_source()
        seen["conv"] = get_current_conversation_id()

    mw = AuthContextMiddleware(_inner)
    scope = {
        "type": "http",
        "path": "/mcp",
        "headers": [
            (b"authorization", f"Bearer {tok}".encode("latin1")),
            (b"x-hub-conversation-id", b"conv-mw-1"),
        ],
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
    }

    async def _noop_receive():
        return {"type": "http.request", "body": b""}

    async def _noop_send(_msg):
        return None

    asyncio.run(mw(scope, _noop_receive, _noop_send))
    assert seen == {"user": "06701111", "source": "librechat", "conv": "conv-mw-1"}
    # 请求结束后 ContextVar 已正确 reset
    assert current_user_cv.get() is None
    assert current_caller_source_cv.get() == ""
    assert current_conversation_id_cv.get() == ""
