"""极薄可插拔入站鉴权解析器链 (auth_resolvers)

将入站身份提取与验签逻辑从 AuthContextMiddleware 解耦。
当前仅内置 JwtBearerResolver（承接 ide-client JWT 及 RgOne OIDC 透传的 iss="rgone" 员工 JWT）。
后续对接外部厂商（如交大硅基员工平台）时，只需实现 AuthResolver 协议并调用
register_auth_resolver(...) 注册，无需改动 main.py 或下游治理与审计模块。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Protocol, Sequence

from src.governance.auth import TokenPayload, verify_token

logger = logging.getLogger(__name__)


class IngressAuthError(Exception):
    """入站鉴权明确失败（Fail-Closed，绝不静默降级为 guest）"""

    def __init__(self, detail: str, status_code: int = 401, *, hard_fail: bool = False) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.hard_fail = hard_fail


@dataclass(frozen=True)
class IngressRequestContext:
    """从 ASGI scope 提取的只读入站请求上下文"""

    path: str
    headers: Mapping[str, str]
    query_params: Mapping[str, list[str]]
    client_ip: str
    store: Any = None


@dataclass(frozen=True)
class IngressAuthResult:
    """所有入站连接器统一输出的身份结果（下游治理与审计完全零感知来源差异）"""

    user: TokenPayload
    caller_source: str
    conversation_id: str = ""
    user_question: str = ""


class AuthResolver(Protocol):
    name: str

    def can_handle(self, ctx: IngressRequestContext) -> bool:
        ...

    async def resolve(self, ctx: IngressRequestContext) -> Optional[IngressAuthResult]:
        ...


class JwtBearerResolver:
    """内置默认解析器：处理 Authorization Bearer 与 ?token= 查询参数 JWT"""

    name = "jwt-bearer"

    @staticmethod
    def _extract_token(ctx: IngressRequestContext) -> Optional[str]:
        raw_auth = (ctx.headers.get("authorization") or "").strip()
        if raw_auth:
            if raw_auth.lower().startswith("bearer "):
                token = raw_auth[7:].strip()
                return token or None
            return raw_auth
        token_values = ctx.query_params.get("token")
        if token_values and token_values[0]:
            token = token_values[0].strip()
            return token or None
        return None

    def can_handle(self, ctx: IngressRequestContext) -> bool:
        return bool(self._extract_token(ctx))

    async def resolve(self, ctx: IngressRequestContext) -> Optional[IngressAuthResult]:
        token = self._extract_token(ctx)
        if not token:
            return None

        try:
            user_payload = verify_token(token)
        except Exception as exc:
            logger.debug("Token verify note: %s", exc)
            raise IngressAuthError("凭证无效或已过期", status_code=401) from exc

        if ctx.store is not None and await ctx.store.is_token_revoked(
            user_payload.sub, user_payload.iat
        ):
            raise IngressAuthError("用户账号已停用或凭证已被吊销", status_code=401, hard_fail=True)

        caller_source = (user_payload.client_id or "").strip() or self.name
        conversation_id = (ctx.headers.get("x-hub-conversation-id") or "").strip()[:128]
        return IngressAuthResult(
            user=user_payload,
            caller_source=caller_source,
            conversation_id=conversation_id,
        )


_RESOLVERS: list[AuthResolver] = [JwtBearerResolver()]


def register_auth_resolver(resolver: AuthResolver, *, prepend: bool = False) -> None:
    """注册自定义入站鉴权解析器（按 name 去重，支持 prepend 置顶优先匹配）"""
    existing_idx = next(
        (i for i, item in enumerate(_RESOLVERS) if item.name == resolver.name),
        None,
    )
    if existing_idx is not None:
        _RESOLVERS.pop(existing_idx)
    if prepend:
        _RESOLVERS.insert(0, resolver)
    else:
        _RESOLVERS.append(resolver)


def get_auth_resolvers() -> tuple[AuthResolver, ...]:
    """返回当前生效的只读解析器链快照"""
    return tuple(_RESOLVERS)


async def resolve_ingress_auth(
    ctx: IngressRequestContext,
    resolvers: Optional[Sequence[AuthResolver]] = None,
) -> Optional[IngressAuthResult]:
    """依次调度解析器链；首个命中者返回结果，抛出 IngressAuthError 时立即 Fail-Closed"""
    chain = _RESOLVERS if resolvers is None else resolvers
    for resolver in chain:
        if resolver.can_handle(ctx):
            return await resolver.resolve(ctx)
    return None
