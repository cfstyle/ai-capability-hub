# -*- coding: utf-8 -*-
"""验证 ide-client 默认永久有效（0）与历史 30 天老 Token 无感转永久及可配过期逻辑。"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HUB_CORE_DIR = Path(__file__).resolve().parent.parent
if str(HUB_CORE_DIR) not in sys.path:
    sys.path.insert(0, str(HUB_CORE_DIR))

from src.governance import auth  # noqa: E402


class TestIdeTokenLifetime(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = {
            k: os.environ.get(k)
            for k in ("HUB_ENV", "HUB_MCP_JWT_SECRET", "HUB_RGONE_JWT_SECRET", "HUB_IDE_TOKEN_EXPIRE_DAYS")
        }
        os.environ["HUB_ENV"] = "development"
        os.environ["HUB_MCP_JWT_SECRET"] = "unit-test-mcp-secret-perm"
        os.environ["HUB_RGONE_JWT_SECRET"] = "unit-test-rgone-secret-perm"
        os.environ.pop("HUB_IDE_TOKEN_EXPIRE_DAYS", None)

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_default_ide_token_is_permanent_and_portal_web_is_30_days(self) -> None:
        ide_tok = auth.create_access_token("06700493", client_id="ide-client")
        unverified = auth._read_unverified_claims(ide_tok)
        self.assertNotIn("exp", unverified)
        ide_claims = auth.verify_token(ide_tok)
        self.assertEqual(ide_claims.sub, "06700493")
        self.assertEqual(ide_claims.exp, 2147483647)

        web_tok = auth.create_access_token("06700493", client_id="portal-web")
        web_claims = auth.verify_token(web_tok)
        self.assertEqual(web_claims.exp - web_claims.iat, 30 * 86400)

    def test_legacy_30d_ide_token_becomes_permanent_without_reissue(self) -> None:
        now = datetime.now(timezone.utc)
        legacy_iat = int((now - timedelta(days=5000)).timestamp())
        legacy_exp = int((now - timedelta(days=4970)).timestamp())
        legacy_payload = {
            "sub": "06700493",
            "iss": "ai-capability-hub",
            "client_id": "ide-client",
            "scopes": auth.USER_SCOPES.copy(),
            "iat": legacy_iat,
            "exp": legacy_exp,
        }
        legacy_token = auth.jwt.encode(legacy_payload, os.environ["HUB_MCP_JWT_SECRET"], algorithm="HS256")
        if isinstance(legacy_token, bytes):
            legacy_token = legacy_token.decode("utf-8")

        verified = auth.verify_token(legacy_token)
        self.assertEqual(verified.sub, "06700493")
        self.assertEqual(verified.iat, legacy_iat)
        self.assertEqual(verified.exp, 2147483647)

    def test_positive_env_override_and_security_guards(self) -> None:
        now = datetime.now(timezone.utc)
        # 1. 配置正整数天数时按天数严格过期
        os.environ["HUB_IDE_TOKEN_EXPIRE_DAYS"] = "365"
        ancient_ide = auth.jwt.encode(
            {
                "sub": "06700493",
                "iss": "ai-capability-hub",
                "client_id": "ide-client",
                "scopes": auth.USER_SCOPES.copy(),
                "iat": int((now - timedelta(days=400)).timestamp()),
                "exp": int((now - timedelta(days=370)).timestamp()),
            },
            os.environ["HUB_MCP_JWT_SECRET"],
            algorithm="HS256",
        )
        if isinstance(ancient_ide, bytes):
            ancient_ide = ancient_ide.decode("utf-8")
        with self.assertRaises(ValueError):
            auth.verify_token(ancient_ide)

        # 2. 切回永久模式，但过期的 portal-web 仍必须拒绝
        os.environ["HUB_IDE_TOKEN_EXPIRE_DAYS"] = "0"
        web_expired = auth.jwt.encode(
            {
                "sub": "06700493",
                "iss": "ai-capability-hub",
                "client_id": "portal-web",
                "scopes": auth.USER_SCOPES.copy(),
                "iat": int((now - timedelta(days=60)).timestamp()),
                "exp": int((now - timedelta(days=30)).timestamp()),
            },
            os.environ["HUB_MCP_JWT_SECRET"],
            algorithm="HS256",
        )
        if isinstance(web_expired, bytes):
            web_expired = web_expired.decode("utf-8")
        with self.assertRaises(ValueError):
            auth.verify_token(web_expired)

        # 3. 错误密钥伪造的 Token 必须拒绝
        forged = auth.jwt.encode(
            {
                "sub": "06700493",
                "iss": "ai-capability-hub",
                "client_id": "ide-client",
                "scopes": auth.USER_SCOPES.copy(),
                "iat": int(now.timestamp()),
            },
            "wrong-secret",
            algorithm="HS256",
        )
        if isinstance(forged, bytes):
            forged = forged.decode("utf-8")
        with self.assertRaises(ValueError):
            auth.verify_token(forged)


if __name__ == "__main__":
    unittest.main()
