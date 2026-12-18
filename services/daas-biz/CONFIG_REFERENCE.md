# daas-biz 权限配置 JSON 中文说明手册

适用基线：`ai-capability-hub` (`2febf20` 及以上) · `daas-biz v1.0.0`

## 一、三份配置文件总览

`daas-biz` 的权限与治理行为由 3 份 JSON 文件共同决定。由于 `docker-compose.yml` 已将宿主机 `./services` 直接挂载至 `hub-core` 容器的 `/app/services`，**前两份业务规则文件修改后自动热加载，无需重启容器**。

| 文件路径（相对仓库根目录） | 核心职责 | 日常修改频率 | 是否热加载 | JSON 改坏后的兜底行为 |
| :--- | :--- | :--- | :--- | :--- |
| `services/daas-biz/rules/business_acl.json` | 运维主控白名单：三档范围规则、表组、表级授权、公开表 | **高（日常只改它）** | 是（按 `mtime`） | 打印 `ERROR` 日志，自动保留上一份健康快照继续服务 |
| `services/daas-biz/rules/row_policy.json` | 数仓底表行/列级策略库（2,920 张表）与机构树查询配置 | 低（数仓批量上新表时重生成） | 是（按 `mtime`） | 打印 `ERROR` 日志，自动保留上一份健康快照继续服务 |
| `services/daas-query/rules/business.json` | 引擎级全局规范：单次最大行数、脱敏总开关、业务话术规范 | 极低（几乎不动） | 按策略读取 | 建议改前备份并走标准测试 |

> **冷启动注意**：如果是容器刚启动时（内存中尚无旧快照）JSON 文件缺失或语法错误，`daas-biz` 会按 Fail-Closed 原则直接拒绝全部 9 个工具请求，直到文件修复。

---

## 二、`business_acl.json` 逐字段详解

文件路径：`services/daas-biz/rules/business_acl.json`（可通过环境变量 `DAAS_BUSINESS_ACL_PATH` 覆盖）。

### 1. 顶层开关与数据源

| 字段名 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `schema_version` | `string` | `"1.0.0"` | 配置文件版本号，仅做标识留痕。 |
| `self_fallback_to_org_when_no_work_col` | `bool` | `false` | 当 `self`（个人）档员工查一张**只有机构列 `org_col`、没有工号列 `work_col`** 的 A 级表时：<br>- `false`（推荐）：直接拒绝访问，防止柜员/普通客户经理越权看到全支行数据。<br>- `true`：退化为仅按该员工本人 `dept_code` 单机构精确过滤（不展开下辖子树）。 |
| `allowed_datasources` | `string[]` | `["daas"]` | 允许 `daas-biz` 访问的 `sp-manager` 数据源名称白名单（大小写不敏感）。未列入的数据源在 `list_datasources`、`list_tables`、`describe_table`、`execute_readonly_query` 中全部拒绝。 |

### 2. `scope_rules`（三档行级权限范围判定）

用于将 `X-Hub-User-Context` 中的员工信息判定为 3 个数据范围档位之一：

- **`bank`（全行档）**：不注入机构/工号行级条件（但仍强制执行表级 ACL、NC 多租户条件 `crt_no='067'` 及列级脱敏）。
- **`org`（机构档）**：自动展开 `db2admin.ss_dept` 中该员工 `dept_code` 及全部下辖子机构，注入 `org_col IN (...)`。若表为仅含工号列的 C 级表，则拒绝 `org` 档查询。
- **`self`（个人档，默认兜底）**：仅注入 `work_col = '<当前工号>'`。若表无 `work_col`，默认拒绝（除非开启 `self_fallback_to_org_when_no_work_col`）。

**字段定义：**

| 档位 | 允许配置的字段 | 安全硬约束 |
| :--- | :--- | :--- |
| `scope_rules.bank` | `users`（工号列表）、`dept_codes`（9 位机构码列表） | **严禁配置 `role_keywords`**（防止“总行行长助理”等子串误提权），若配置了非空 `role_keywords` 会直接拒绝加载。 |
| `scope_rules.org` | `users`、`dept_codes`、`role_keywords`（岗位包含词）、`exclude_role_keywords`（岗位排除词） | 只要岗位包含任一 `exclude_role_keywords`，即使命中 `role_keywords` 也不会给 `org` 档。未配置 `exclude_role_keywords` 时，代码内置默认排除：`["助理", "秘书", "科员", "办事员", "见习", "实习", "项目负责人"]`。 |
| `scope_rules.self` | `users`、`dept_codes`、`role_keywords` | 未命中任何规则的员工自动兜底为 `self` 档。 |

**严格判定优先级（写配置时务必记住）：**

1. **个人工号直配优先（`users`）**：若同一工号不小心写进了两个档位的 `users`，配置校验会**直接报错拒绝加载**。单一命中的工号直配优先级最高，且按最小权限顺序检查（`self` → `org` → `bank`）。
2. **部门与岗位规则次之**：按 `bank`（`dept_codes`） → `org`（`dept_codes`，或命中 `role_keywords` 且未命中 `exclude_role_keywords`） → `self`（`dept_codes` / `role_keywords`）。
3. **默认兜底**：以上均未命中，一律判定为 `self`。

### 3. `table_groups`（表分组定义）

将相关业务表归组复用，避免在 `table_grants` 里重复抄表名。

- **精确表名**：必须写成两段式 `schema.table`（如 `"bak.a_acc_dep_prodsale_2025"`），大小写不敏感；如果漏写 `schema.` 会拒绝加载。
- **正则表达式**：只要字符串包含任一正则元字符（`^ $ * + ? [ ] ( ) { } | \`），系统自动按**大小写不敏感正则**（`re.search`）编译匹配（如 `"^bcas\\.e_dpst_.*"`）。注意 JSON 中反斜杠需双写 `\\`。

### 4. `table_grants`（表级授权矩阵）

数组结构，每一项表示一条授权规则（多条规则之间是**并集**关系，命中任意一条即放行）。

| 字段名 | 类型 | 说明 |
| :--- | :--- | :--- |
| `groups` | `string[]` | 引用的 `table_groups` 名称列表（必须已在 `table_groups` 中定义，否则拒绝加载）。 |
| `tables` | `string[]` | 可选，直接写在该条规则里的表名或正则（格式同 `table_groups`）。 |
| `users` | `string[]` | 授权工号列表（满足 `users`、`dept_codes`、`role_keywords` 之一即命中主体）。 |
| `dept_codes` | `string[]` | 授权部门 9 位机构码列表。 |
| `role_keywords` | `string[]` | 授权岗位关键词列表（子串匹配，如 `["客户经理", "行长"]`）。 |
| `min_seclevel` | `int` | 最低安全密级门槛（默认 `0`）。系统会将员工 `seclevel` 显式转为整数对比（空值或非数字按 `-1` 处理），当 `min_seclevel > 0` 且员工密级不足时直接拒绝。 |

> **极易踩坑提示**：如果一条 `table_grants` 里 `users`、`dept_codes`、`role_keywords` **全部为空数组 `[]`**，表示**不限人员/部门/岗位**（即全行所有满足 `min_seclevel` 的员工都可访问这些表）。请不要留着全空主体去挂敏感表！

### 5. `default_public_tables`（全员公开表白名单）

| 字段名 | 类型 | 说明 |
| :--- | :--- | :--- |
| `default_public_tables` | `string[]` | 无需 `table_grants` 授权、全行任意已认证员工均可查询的公共维表/汇总表（支持精确 `schema.table` 或正则）。<br>**红线**：绝对不要把 `db2admin.ss_dept`、`srp.ss_dept` 或任何含客户/员工明细的表放进此列表。 |

### 6. 完整配置模板示例

```json
{
  "schema_version": "1.0.0",
  "self_fallback_to_org_when_no_work_col": false,
  "allowed_datasources": ["daas"],
  "scope_rules": {
    "bank": {
      "users": ["10001"],
      "dept_codes": ["320682000"]
    },
    "org": {
      "users": [],
      "dept_codes": [],
      "role_keywords": ["行长", "副行长", "主任", "总经理", "负责人"],
      "exclude_role_keywords": ["助理", "秘书", "科员", "办事员", "见习", "实习", "项目负责人"]
    },
    "self": {
      "users": [],
      "dept_codes": [],
      "role_keywords": []
    }
  },
  "table_groups": {
    "retail_deposit": [
      "bak.a_acc_dep_prodsale_2025",
      "^bcas\\.e_dpst_.*"
    ],
    "branch_loan_summary": [
      "db2admin.ads_ln_branch_sum_d"
    ]
  },
  "table_grants": [
    {
      "groups": ["retail_deposit"],
      "tables": [],
      "users": [],
      "dept_codes": ["320682001", "320682002"],
      "role_keywords": ["客户经理", "行长"],
      "min_seclevel": 10
    }
  ],
  "default_public_tables": []
}
```

---

## 三、`row_policy.json` 逐字段详解

文件路径：`services/daas-biz/rules/row_policy.json`（可通过环境变量 `DAAS_ROW_POLICY_PATH` 覆盖）。该文件由全行数仓元数据脚本编译生成，当前包含 **2,920 张表**（A 级 2,538 张 + C 级 101 张 + 无 `level` 仅脱敏/租户 281 张）。

### 1. `org_tree_query`（机构树内存缓存配置）

| 字段名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `table` | `"db2admin.ss_dept"` | 机构树物理表名（只读拉取）。 |
| `id_col` | `"id"` | 机构编码列名。 |
| `parent_col` | `"parent_id"` | 上级机构编码列名。 |
| `ttl_seconds` | `3600` | 内存树缓存过期秒数（最小 30 秒；可用环境变量 `DAAS_ORG_TREE_TTL_SECONDS` 覆盖，查询数据源可用 `DAAS_ORG_TREE_DATASOURCE` 覆盖，默认 `daas`）。 |

### 2. `tables.<schema.table>`（单表行/列级策略）

| 字段名 | 类型 | 说明 |
| :--- | :--- | :--- |
| `level` | `"A"` / `"C"` / 缺失 | - **`"A"`**：支持按机构码（`org_col`）过滤，部分同时含 `work_col`。<br>- **`"C"`**：仅支持按个人工号（`work_col`）过滤，`org` 档查 C 级表会被拒绝。<br>- **缺失或空（281 张表）**：无行级过滤列，**仅 `bank` 档或被列入 `default_public_tables` 时才允许查询**，但放行后仍强制执行 `tenant_col` 与 `mask_cols`。 |
| `org_col` | `string` | 9 位机构码列名（如 `org_cd`、`所属机构`）。含中文或 SQL 保留字时，`sql_guard.py` 会自动按 Hive 反引号转义输出。 |
| `work_col` | `string` | 8 位员工工号列名（如 `mgr_id`、`推荐人工号`）。 |
| `tenant_col` / `tenant_val` | `string` | NC 等多租户隔离列与固定值（如 `crt_no` / `"067"`、`tenant_id` / `"067"`）。只要表配置了这两个字段，**包含 `bank` 档在内的所有查询都会强制注入 `tenant_col = 'tenant_val'`**。 |
| `mask_cols` | `string[]` | 明文姓名/受保护列清单（支持中文列名如 `"姓名"` 及单字母短列名如 `"b"`、`"e"`、`"m"`、保留字 `"user"`）。<br>- SQL 层：仅允许裸列或 `AS 别名` 出现在 `SELECT` 中，禁止出现在 `WHERE/ON/GROUP/HAVING/ORDER` 及任何函数/聚合/窗口内。<br>- 结果层：按精确全等匹配（大小写不敏感）强制自然人脱敏，绝不会误伤 `balance`/`fee` 等正常业务列。 |

---

## 四、`services/daas-query/rules/business.json` 简要说明

该文件控制 `daas-biz` 复用 `daas-query` 引擎时的全局行为，一般上线后无需改动：

| 字段名 | 当前值 | 说明 |
| :--- | :--- | :--- |
| `audience_mode` | `"business"` | 激活 `daas-biz` 模式与 `BizGuard` 四层护栏的标识，**勿改**。 |
| `mask_enabled` | `true` | 内存脱敏总开关，生产环境必须保持 `true`。 |
| `max_rows_cap` | `100` | 单次 `execute_readonly_query` 最大返回行数上限。 |
| `presentation_rule` | 中文业务话术规范 | 注入每个工具返回体的 `_presentation_rule` 字段，约束大模型不输出物理表名、存储过程源码和 SQL，并在末尾附带 T-1 口径与权限隔离声明。 |

---

## 五、高频运维操作手册（直接照抄）

### 场景 1：给业务部门新放开一批表

1. **先抽检这批表在 `row_policy.json` 里的列有没有误标**（在仓库根目录运行）：

```bash
python3 - << 'EOF'
import json
tables = json.load(open("services/daas-biz/rules/row_policy.json", encoding="utf-8"))["tables"]
for t in ["bak.a_acc_dep_prodsale_2025", "db2admin.your_new_table"]:
    print(t, "=>", tables.get(t.lower(), "【未收录：仅 bank 或 public 可查】"))
EOF
```

确认打印出的 `org_col` 确为 9 位机构码、`work_col` 确为 8 位工号（如果发现像 `mchnt_cn_name`、`customer_name`、`parent_org_id` 这种明显误标列，先修正 `row_policy.json` 里该表的对应字段再放行）。

2. **编辑 `services/daas-biz/rules/business_acl.json`**：把表名加入 `table_groups`，在 `table_grants` 中配置对应的 `dept_codes` / `role_keywords` / `users` 和 `min_seclevel`。
3. **校验 JSON 语法**：

```bash
python3 -m json.tool services/daas-biz/rules/business_acl.json > /dev/null && echo "JSON_OK"
```

4. **验证生效**：无需重启容器，直接用对应账号（或在 `hub-admin` 工具调试页）调用一次 `list_tables` 即可看到新表生效。

### 场景 2：给某位总行人员开通全行视角（`bank` 档）

- 只给单人：把工号加入 `scope_rules.bank.users`（注意检查该工号没有同时出现在 `org.users` 或 `self.users` 中）。
- 给整个总行部门：把该部门 9 位机构码加入 `scope_rules.bank.dept_codes`。
- 切记同时在 `table_grants` 中确保该员工或部门拥有目标表的访问授权（`scope_rules` 管行级范围，`table_grants` 管能查哪些表，两层缺一不可）。

### 场景 3：把某位特殊岗位人员从 `org` 档排除或降级

- 普遍性岗位词（如新增“代管”、“挂职”）：加入 `scope_rules.org.exclude_role_keywords`。
- 针对具体某个人降级为个人视角：直接把他的工号写进 `scope_rules.self.users`（个人直配优先级高于部门与岗位关键词）。

---

## 六、运维避坑红线清单

1. **不要把 `db2admin.ss_dept` / `srp.ss_dept` 加入 `default_public_tables`**（机构树由后台内部任务读取，不需要对普通业务员开放直接查表）。
2. **不要在 `scope_rules.bank` 中添加 `role_keywords`**，配置加载器会直接拒绝。
3. **不要把同一个工号同时写进两档的 `users`**，会触发冲突校验拒绝热更新（继续沿用旧快照）。
4. **不要留全空主体的 `table_grants`**（`users`/`dept_codes`/`role_keywords` 全为 `[]` 等价于全员放行）。
5. **已知的自动扫描误标样本（放表前注意核对）**：如 `db2admin.lsglb_sdshzszm`（误把商户名/客户名标为机构列/工号列）、`srp.l_acc_ln_fpjxd`、`bcas.b_etc_accinfo_2025`、`db2admin.ads_wm_org_sum_d`（`parent_org_id`）等。
6. **宿主机改完记得同步归档到 Git**：防止后续整包重新部署时覆盖宿主机 `./services/daas-biz/rules/business_acl.json`。
