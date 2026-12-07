# 快速接入指南（ACH 合并与上线）

## 1. 合并到 `ai-capability-hub`
1. 解压压缩包至 `ai-capability-hub/services/ticm-query/`。
2. 在 `ai-capability-hub/services/builtin-services.json` 追加登记：
   ```json
   {"service_id": "ticm-query", "enabled": true, "category": "金融市场", "owner": "科技部"}
   ```
3. 运行离线单元测试：
   ```bash
   python3 -m unittest discover -s services/ticm-query/tests -v
   ```
4. 通过 `scripts/export-offline.sh code` 增量打包同步至内网（无需重编 `mcp-runner` 镜像）。

## 2. 内网环境配置
- 在 RgOne / ACH 后台进入 `ticm-query` 配置页：
  - 将 `MOCK_MODE` 设为 `false`；
  - 填写独立 **MySQL 只读账号**（仅授予 `ticm_helper` `SELECT` 权限，严禁使用跑批读写账号）；
  - 如需盘中 T+0 实时查询，再将 `ENABLE_LIVE_TICM` 设为 `true` 并填入 `NEW_TICM_BASE_URL`、`NEW_TICM_USERID`、`NEW_TICM_PASSWORD`、`NEW_TICM_SIGN_KEY` 与机构白名单 `NEW_TICM_ORG_IDS`。
