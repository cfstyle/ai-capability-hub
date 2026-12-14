# TICM 金融市场资金业务查询 MCP（`ticm-query`）

面向金融市场部的省联社统一版 TICM 查询与受控现券导入服务，遵循 `ai-capability-hub`（ACH）标准 FastMCP 插件规范（`v1.2.4`，9 个 L1 只读工具 + 3 个 L2 现券成交单导入工具），零新增外部 Docker 依赖。

## 双引擎能力
- **`profile=rugao`（默认）**：直连 `ticm_helper` 独立只读 MySQL 账号，完整对齐每日《投资余额表》与《交易台账》两份主报表口径，内置 6 个固化口径工具。
- **`ENABLE_LIVE_TICM=true` / `profile=generic`**：无数据库依赖的原厂 TICM 实时穿透客户端（内置纯 Python + OpenSSL 双层 SM3 签名，零外部国密库依赖），支持 T+0 盘中实时查询、RPA 停跑容灾及跨农商行复用。

## 安全与口径护栏
1. **读写凭据与权限分级隔离**：9 个 L1 查询工具支持只读账号或 `ENABLE_LIVE_TICM` 实时穿透；3 个 L2 现券导入工具（`prepare_bond_deal_import`、`submit_bond_deal_import`、`query_bond_import_ledger`）强制绑定本人原厂 TICM 账号（`ticm_userid` / `ticm_password`）、两阶段确认令牌（`confirm_token` + `explicit_confirm=True`）及 SQLite 防重台账，严禁公共账号代写。
2. MySQL 查询全部参数化绑定并尝试开启 `SET SESSION TRANSACTION READ ONLY`。
2. 强制区分 `visible`（`市值 - 投资余额 + 公允价值变动`）与 `template`（`市值 - 摊余成本`）两套浮盈公式，避免对账偏差。
3. 自动附带 `B1`（`inv_fair` 未迁移）、`B2`（债券基金分红覆盖）、`B3`（下午临时报表 `other_dt` 回退）边界提示。
4. 原厂实时接口强制 `NEW_TICM_ORG_IDS` 机构白名单、日期跨度上限、`accrual` 25 条/页 `ID` 升序防重，且绝不泄露 Token / 密码 / SignKey。

## 接入与部署（ACH）
1. 服务目录位于 `ai-capability-hub/services/ticm-query/`，已在 `services/builtin-services.json` 登记：
   ```json
   {"service_id": "ticm-query", "enabled": true, "category": "金融市场", "owner": "信息科技部"}
   ```
2. 运行离线单元测试：
   ```bash
   python3 -m unittest discover -s services/ticm-query/tests -v
   ```
3. 通过 `scripts/export-offline.sh code` 增量打包同步至内网（无需重编 `mcp-runner` 镜像）。

## 内网环境配置
在 RgOne / ACH 管理后台进入 `ticm-query` 配置页：
- 确认 `MOCK_MODE` 为 `false`（默认值）；
- 填写独立 **MySQL 只读账号**（仅授予 `ticm_helper` `SELECT` 权限，严禁使用跑批读写账号）；
- 可选配置 `TICM_TRADER_LIST`（逗号分隔交易员姓名，控制台账汇总过滤与排序，留空则动态展示全部当期有交易或持仓人员）；
- 如需盘中 T+0 实时查询，将 `ENABLE_LIVE_TICM` 设为 `true`，填入 `NEW_TICM_BASE_URL`、`NEW_TICM_USERID`、`NEW_TICM_PASSWORD`、`NEW_TICM_SIGN_KEY` 与机构白名单 `NEW_TICM_ORG_IDS`；若内网使用自签证书，可将 `NEW_TICM_VERIFY_SSL` 设为 `false`。
