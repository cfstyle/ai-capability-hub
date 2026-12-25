"""Hub Core 配置加载模块

支持从环境变量和 YAML 文件加载配置。环境变量优先级高于 YAML。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import List, Optional

import yaml
from pydantic import AliasChoices, BaseModel, Field, model_validator
from pydantic_settings import BaseSettings

DEV_MCP_JWT_DEFAULT = "hub-dev-secret-change-me"
FORBIDDEN_PROD_JWT_SECRETS = {
    "",
    DEV_MCP_JWT_DEFAULT,
    "super_secret_jwt_key_for_rgone_portal_2026",
    "change-me",
}


class UpstreamService(BaseModel):
    """上游 MCP 服务描述"""

    service_id: str = Field(description="服务唯一标识，用作工具命名空间前缀")
    endpoint_url: str = Field(description="MCP Streamable HTTP 地址")
    enabled: bool = Field(default=True)


class HubConfig(BaseSettings):
    """Hub Core 配置

    字段按优先级从高到低加载：环境变量 > YAML 文件 > 默认值
    环境变量前缀：HUB_（例如 HUB_PORT=9090）
    """

    hub_name: str = Field(default="AI Capability Hub", description="Hub 实例名称")
    hub_version: str = Field(default="0.2.2", description="Hub 版本号")
    hub_env: str = Field(default="development", description="运行环境: development / test / production")
    auto_sync_builtin_services: bool = Field(default=False)
    builtin_services_override: Optional[str] = Field(default=None, validation_alias="HUB_BUILTIN_SERVICES")
    host: str = Field(default="0.0.0.0", description="监听地址")
    port: int = Field(default=8080, description="监听端口")
    database_url: str = Field(
        default="sqlite:///data/hub.db",
        description="数据库连接串",
    )
    log_level: str = Field(default="INFO", description="日志级别")
    mcp_endpoint_path: str = Field(
        default="/mcp",
        description="MCP Streamable HTTP 端点路径",
    )
    admin_api_key: Optional[str] = Field(
        default=None,
        description="管理 API 密钥（MVP 用于简单认证）",
    )
    rgone_jwt_secret: Optional[str] = Field(
        default=None,
        description="RgOne Web JWT 共享验签密钥",
    )
    rgone_jwt_issuer: str = Field(
        default="rgone",
        description="RgOne Web JWT 签发者标识 (iss)",
    )
    mcp_jwt_secret: str = Field(
        default=DEV_MCP_JWT_DEFAULT,
        description="Hub 自签 ide-client MCP Token 独立密钥",
    )
    hub_jwt_issuer: str = Field(
        default="ai-capability-hub",
        description="Hub 自签 MCP Token 签发者标识 (iss)",
    )
    ide_token_expire_days: int = Field(
        default=0,
        ge=0,
        description="ide-client 长效 MCP Token 有效期（天，0 表示永久有效，仅受停用/离职水位线吊销；正整数表示按 iat 起算天数）",
    )
    trust_rgone_admin_jwt: bool = Field(
        default=True,
        description="是否信任 RgOne 管理员 JWT 映射为 hub:admin",
    )
    internal_service_secret: Optional[str] = Field(
        default=None,
        description="与 RgOne 内部接口互通共享密钥 (X-Internal-Secret)",
    )
    public_mcp_url: Optional[str] = Field(
        default=None,
        description="对外暴露的统一 Gateway 入口 URL（例如 http://hub.example.com/mcp）",
    )
    artifacts_dir: str = Field(
        default="/app/data/artifacts",
        description="临时产物存储目录（供 echarts-viz PNG 与 office-doc 生成文件共享下载）",
    )
    artifacts_ttl_hours: int = Field(
        default=24,
        ge=1,
        description="临时产物保留时长（小时），超期自动清理",
    )
    public_artifacts_url: Optional[str] = Field(
        default=None,
        description="临时产物对外访问基址（留空时自动从 HUB_PUBLIC_MCP_URL 推导 /mcp-artifacts）",
    )
    rgone_notify_webhook_url: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("RGONE_NOTIFY_WEBHOOK_URL", "HUB_RGONE_NOTIFY_WEBHOOK_URL"),
        description="权限申请与审批状态变更后的内部 Webhook 通知地址",
    )
    rgone_notify_api_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("RGONE_NOTIFY_API_KEY", "HUB_RGONE_NOTIFY_API_KEY"),
        description="权限通知 Webhook 鉴权密钥（未配置时默认复用 HUB_ADMIN_API_KEY）",
    )
    upstream_services: List[UpstreamService] = Field(
        default_factory=lambda: [
            UpstreamService(
                service_id="ticm",
                endpoint_url=os.getenv("TICM_ENDPOINT_URL", "http://localhost:8081/mcp"),
            )
        ],
        description="启动时自动挂载的上游 MCP 服务列表",
    )

    @model_validator(mode="after")
    def validate_jwt_configuration(self) -> "HubConfig":
        env = (os.getenv("HUB_ENV") or self.hub_env or "development").strip().lower()
        self.hub_env = env
        rgone_sec = (self.rgone_jwt_secret or "").strip()
        mcp_sec = (self.mcp_jwt_secret or "").strip()

        if rgone_sec and mcp_sec and rgone_sec == mcp_sec:
            raise ValueError("HUB_RGONE_JWT_SECRET 与 HUB_MCP_JWT_SECRET 不可相同")

        if env == "production":
            if mcp_sec in FORBIDDEN_PROD_JWT_SECRETS:
                raise ValueError("生产环境必须配置独立的非默认 HUB_MCP_JWT_SECRET")
            if rgone_sec in FORBIDDEN_PROD_JWT_SECRETS:
                raise ValueError("生产环境必须配置独立的非默认 HUB_RGONE_JWT_SECRET")
        return self

    model_config = {
        "env_prefix": "HUB_",
        "env_file": (str(Path(__file__).resolve().parents[2] / ".env"), ".env"),
        "extra": "ignore",
    }


def _load_yaml_overrides(yaml_path: str = "config.yaml") -> dict:
    """从 YAML 文件加载配置覆盖值"""
    path = Path(yaml_path)
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=1)
def load_config(yaml_path: str = "config.yaml") -> HubConfig:
    """加载 Hub 配置

    加载顺序：默认值 -> YAML 文件 -> 环境变量（后者覆盖前者）

    Args:
        yaml_path: YAML 配置文件路径

    Returns:
        HubConfig 实例
    """
    yaml_overrides = _load_yaml_overrides(yaml_path)
    return HubConfig(**yaml_overrides)


settings = load_config()


