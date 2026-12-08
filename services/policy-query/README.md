# 全行制度与职责查询 MCP（`policy-query`）

面向合规管理部及全行各部门/支行的内部制度、岗位职责、红线禁止事项与外规引用只读查询服务，遵循 `ai-capability-hub`（ACH）标准插件规范，零新增外部 Docker 依赖。

## 核心特点
- **双源即插即用（`files` + `db`）**：
  - **文件直读（推荐最快上线）**：把 `smart-extraction` 批量跑出的 ZIP 归档包（如 `共 307 份 · 完成 292 · 失败 15.zip` 或后续 600+ 份全量包）直接放进 `POLICY_DATA_DIR`（如 `/home/projects/ai-capability-hub/data/policy-data/`，对应容器内 `/app/data/policy-data`），启动毫秒级构建内存索引，无需等待写库脚本。
  - **数据库直读**：配置 `POLICY_DATABASE_URL`（MySQL / GoldenDB / SQLite 只读账号），自动优先读取终审确认快照（`confirmed`）并兼容批量入库草稿（`completed`）。
- **全行 59 组标准部门归一化**：内置 `standard_departments.txt` 全量映射及口语简称（如 `合规管理部`→`法律合规部`、`普惠金融部`→`业务管理部`、`科技部`→`信息科技部`），支持展开共性泛指主体（`全行各部室/各支行`、`营业网点`）。
- **合规三维度全覆盖**：同时支持 `职责`、`禁止（红线）`、`外规引用`（可按监管外规反查受影响的本行内规）与定期交付物正则召回。
