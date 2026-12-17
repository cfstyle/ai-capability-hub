# AI 协作开发指引 (agent.md)

> **给辅助编码 AI (Cursor / Claude / Copilot / Antigravity) 的精准约束**  
> 当开发者要求你在本插件中新增、修改或重构工具时，你必须严格同步以下四个文件，并执行 `python3 pack.py` 完成本地自检、单测与打包交付。无需向开发者解释架构，直接按契约编写生产可用代码。

---

## 1. 改动工具时必须同步的文件清单

每一次工具的新增、重构或废弃，你必须**同时保持以下文件绝对一致**：

1. **`server.py`（实现层）**：
   - **唯一框架导入红线**：必须直接使用 `from fastmcp import FastMCP`，**严禁**写 `try: from mcp.server.fastmcp ...` 或 `mcp.server.mcpserver` 兼容分支（共享镜像同时装有 `fastmcp` 与官方 `mcp`，混用会导致 `fastmcp.server.dependencies` 请求上下文隔离，`X-Hub-User-Id` / `X-Hub-User-Credentials` 恒为空，且会被管理端上传门禁直接拦截）。
   - 工具函数必须使用 `@mcp.tool()` 并声明为 `async def`。
   - **用户原话审计参数红线**：普通工具**无需也不要**手写 `user_question` 参数（由 Hub 网关统一透明注入、审计落库并剥离）；**严禁**自造 `user_prompt`、`raw_question`、`original_question`、`user_input`、`user_query` 等同义参数；仅当业务确需消费用户原话时，才可声明带默认值的 `user_question: str = ""` 或 `user_question: str | None = None`。
   - 所有网络请求使用 `httpx.AsyncClient`，禁止同步阻塞。
   - 必须提供精确详尽的中文 Docstring 与强类型注解，且 **每个 `@mcp.tool()` 的 Docstring 必须包含路由三要素**：
     - `适用场景`：明确工具解决的具体业务问题与输入输出形态；
     - `触发关键词`：列出业务人员高频自然语言触发词；
     - `优先调用`：显式声明满足上述场景时**优先调用**本工具（必要时写明禁止替代方案）。
   - 业务异常必须捕获，直接返回结构化字典 `dict`（如 `{"success": False, "error_code": "...", "message": "..."}`），**严禁**手动 `json.dumps(...)` 返回字符串，严禁未捕获抛出 500。
   - 绝不可删除 `@mcp.custom_route("/healthz")` 存活探测端点。
2. **`manifest.json`（平台契约层）**：
   - `tools` 列表中必须严格同步对应工具项：`name`（必须与 `server.py` 中 `@mcp.tool()` 函数名 100% 一致）、`description`、`risk_level`（只读设为 `L0`/`L1`；写操作设为 `L2`/`L3`）。
   - `service_id` 必须小写（`^[a-z][a-z0-9_-]{1,62}$`），`version` 非空。
3. **`QUICKSTART.md`（业务员工上手文档）**：
   - 新增或调整核心能力时必须同步更新 `QUICKSTART.md`，保持四段式结构（一句话能做什么、使用前准备、这样问 AI 就能用、注意事项），且**至少包含 3 条以 `> ` 开头的真实示例问法**。
4. **`tests/test_server.py`（自动化验证层）**：
   - 必须覆盖至少 1 个正常参数用例、1 个非法/缺失参数用例、1 个基于 `Client(mcp)` 的内存协议发现与调用断言，以及 1 个**真实 HTTP 透传断言**（验证 `server.py` 唯一使用独立 `fastmcp` 且 `X-Hub-User-Id` / `X-Hub-User-Credentials` 能经由 HTTP 上下文正确读取，禁止仅靠 Mock 取头函数过测）。

---

## 2. 底座预装依赖约束（优先复用，非必要不增新）

**要求 AI 优先复用 `mcp-runner` 底座已装核心库，非必要不引入新的第三方依赖**；若确需引入底座外三方库，必须显式写入 `requirements.txt`（否则 `pack.py` AST 自检将直接报错拦截），并由 `pack.py` 自动下载离线 `.whl` 打入 `wheels/`。

`mcp-runner` 底座已预装核心库清单（以下库无需写入 `requirements.txt` 即可直接使用）：
- **MCP 与 Web**：`fastmcp`、`mcp`、`fastapi`、`starlette`、`uvicorn`、`sse-starlette`
- **异步与 HTTP 客户端**：`httpx`、`requests`、`aiohttp`、`aiofiles`
- **数据校验与解析**：`pydantic`、`pydantic-settings`、`pyyaml`（`yaml`）、`python-dotenv`（`dotenv`）、`xmltodict`、`simplejson`、`beautifulsoup4`（`bs4`）
- **数据库与缓存存储**：`sqlalchemy`、`pymysql`、`aiomysql`、`asyncpg`、`psycopg2-binary`（`psycopg2`）、`redis`、`sqlparse`、`boto3`
- **办公文档与报表**：`openpyxl`、`xlsxwriter`、`python-docx`（`docx`）、`xlrd`、`xlwt`、`reportlab`
- **运维韧性与安全**：`tenacity`、`cachetools`、`cryptography`、`pyjwt`（`jwt`）、`python-jose`（`jose`）、`rich`

---

## 3. 核心架构契约与约束

- **传输协议**：`streamable-http`，本地开发默认监听 `0.0.0.0:8000`，微服务实际 MCP 交互端点为 `/mcp`。
- **工具命名空间**：
  - 本地微服务内工具名为原始函数名（如 `query_order`）。
  - 发布到 Hub 网关后，Hub 统一暴露的工具名为 `{service_id}_{tool_name}`（如 `order-service_query_order`）。无需在微服务代码内部手动拼接服务名前缀。
- **个人业务凭据规则（如对接私有系统）**：
  - `manifest.json` 只能声明需要凭据（`credential_schema` 与工具级 `requires_credentials`），接收方可信状态必须由平台管理员独立确认并绑定版本与目标地址。
  - 严禁将密码作为工具函数的参数声明（避免 AI 对话向用户索要明文密码）。
  - 运行时凭据与工号统一通过 `fastmcp.server.dependencies.get_http_request().headers` 读取 `X-Hub-User-Credentials` 与 `X-Hub-User-Id`（不要裸调无参 `get_http_headers()`；注意该请求头本身未做应用层加密，生产环境强制 HTTPS/TLS 受保护传输，且严禁在日志输出凭据或 session 标识）。
  - 必须按 `user_id:credential_version` 隔离 Session，严禁用全局单例共享用户会话。

---

## 4. 交付前必须运行的命令

在向开发者汇报完成之前，必须将 `python3 pack.py` 作为**最终交付命令**执行并通过（该命令会自动串联静态契约自检、`pytest -v tests/` 单元测试、底座依赖差集离线补齐与洁净打包 `dist/<service_id>-v<version>.zip`）：
```bash
python3 pack.py
```
若有自检或测试失败，必须原地排查并修复，禁止交付未经 `python3 pack.py` 验证的代码；内网自定义 PyPI 源可追加 `--index-url <pypi-url>`，离线复用本地 `wheels/` 可追加 `--no-wheels`。
