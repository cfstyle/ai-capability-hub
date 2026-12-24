# AI Capability Hub — 独立评测框架 (`evals/`)

轻量级、零侵入 CLI 评测工具包，用于在发布前或模型切换前验证：

1. **L1 确定性规则回归 (`run_l1.py`)**：批量校验 `daas-biz` 的 `admin-ext/dry-run` 权限边界、SQL AST 改写、敏感列侧信道拦截及只读 MCP 工具契约。
2. **L2 多模型 Function Calling 对比矩阵 (`run_l2_matrix.py`)**：直接兼容 RgOne 审计日志导出的 `l2_case_*.json`（单对象 / 数组 / 目录），通过行内 NewAPI（OpenAI 兼容接口）跑多模型多轮工具调用，输出 Markdown + 离线单文件 HTML 横向对比报告。

## 安全护栏（Fail-Closed）

- **只读工具白名单**：默认仅放行命中 `readonly_tool_allowlist` 且不包含 `blocked_tool_keywords` 的工具；下发 LLM 前与执行 HTTP 前双重校验，越界工具绝不发起真实请求并记为 `safety_violation`。
- **审计追踪标记**：所有经本框架发往 ACH `/api/v1/tools/{tool_id}/test` 的请求均强制携带 `caller_source="eval-runner"`、`simulate_emp_no` 与 `eval_meta`。
- **密钥隔离**：请复制 `config.example.json` 为 `config.local.json`（已加入 `.gitignore`）或通过环境变量注入密钥，严禁硬编码或提交密钥。

## 环境变量

| 变量名 | 说明 |
| --- | --- |
| `ACH_BASE_URL` | ACH 网关地址，如 `http://127.0.0.1:8080` |
| `ACH_BEARER_TOKEN` | 优先使用的 Bearer JWT（`Authorization: Bearer ...`） |
| `ACH_ADMIN_KEY` | 备用管理密钥（`X-Admin-Key`） |
| `NEW_API_BASE_URL` | 行内 NewAPI OpenAI 兼容地址，如 `http://.../v1` |
| `NEW_API_API_KEY` | NewAPI API Key |
| `EVAL_HTTP_TIMEOUT` | HTTP 超时秒数，默认 `60.0` |

## 常用命令

```bash
# L1 权限与工具回归
python evals/run_l1.py --cases evals/cases/l1_daas_biz.json --output evals/reports/l1_latest.md

# L2 多模型对比矩阵
python evals/run_l2_matrix.py \
  --cases evals/cases/l2_sample_traces.json \
  --models DEEPSEEK-V4-FLASH-0731-INT8,QWEN3.7-PLUS-VL-THINKING-INT8 \
  --services daas-biz,daas-query \
  --out-dir evals/reports

# 离线单元测试
pytest evals/tests/test_evals.py -v
```
