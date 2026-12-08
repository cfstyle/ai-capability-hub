# 快速接入指南（ACH 合并与上线）

## 1. 合并到 `ai-capability-hub`
1. 解压压缩包至 `ai-capability-hub/services/policy-query/`。
2. 在 `ai-capability-hub/services/builtin-services.json` 追加登记：
   ```json
   {"service_id": "policy-query", "enabled": true, "category": "合规制度", "owner": "信息科技部"}
   ```
3. 运行离线单元测试：
   ```bash
   python3 -m unittest discover -s services/policy-query/tests -v
   ```
4. 执行 `bash scripts/export-offline.sh code` 同步上内网（零新增 Docker 镜像依赖）。

## 2. 内网最快上线步骤（无需先灌库）
1. 在内网 ACH 宿主机创建目录并放入制度结果 ZIP 包（支持多份 ZIP 或散落 `.json`）：
   ```bash
   mkdir -p /home/projects/ai-capability-hub/data/policy-data
   cp 你的制度结果包.zip /home/projects/ai-capability-hub/data/policy-data/
   ```
2. 在管理后台进入 `policy-query` 配置页：
   - 将 `MOCK_MODE` 设为 `false`；
   - `POLICY_SOURCE_MODE` 保持 `auto`（或 `files`），`POLICY_DATA_DIR` 保持 `/app/data/policy-data`；
   - 保存重启后，检查 `/healthz` 返回的 `policy_count` 与 `record_count` 即可验收。
