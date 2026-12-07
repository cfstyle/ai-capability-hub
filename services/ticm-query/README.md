# TICM 金融市场资金业务查询 MCP（`ticm-query`）

面向金融市场部的省联社统一版 TICM 只读查询服务，遵循 `ai-capability-hub`（ACH）标准插件规范，零新增外部 Docker 依赖。

## 双引擎能力
- **`profile=rugao`（默认）**：直连 `ticm_helper` 独立只读 MySQL 账号，完整对齐每日《投资余额表》与《交易台账》两份主报表口径，内置 6 个固化口径工具。
- **`ENABLE_LIVE_TICM=true` / `profile=generic`**：无数据库依赖的原厂 TICM 实时穿透客户端（内置纯 Python + OpenSSL 双层 SM3 签名，零外部国密库依赖），支持 T+0 盘中实时查询、RPA 停跑容灾及跨农商行复用。

## 安全与口径护栏
1. 全链路 `L1` 只读，MySQL 查询全部参数化绑定并尝试开启 `SET SESSION TRANSACTION READ ONLY`。
2. 强制区分 `visible`（`市值 - 投资余额 + 公允价值变动`）与 `template`（`市值 - 摊余成本`）两套浮盈公式，避免对账偏差。
3. 自动附带 `B1`（`inv_fair` 未迁移）、`B2`（债券基金分红覆盖）、`B3`（下午临时报表 `other_dt` 回退）边界提示。
4. 原厂实时接口强制 `NEW_TICM_ORG_IDS` 机构白名单、日期跨度上限、`accrual` 25 条/页 `ID` 升序防重，且绝不泄露 Token / 密码 / SignKey。
