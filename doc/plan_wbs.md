# WBS（Work Breakdown Structure）实施设计

> 状态：**设计稿，未实现**。本文是 `doc/draft_wbs.md` 的完整化设计，覆盖**数据语义、SQLite 数据库设计与抗断电方案、WI 模板、系统架构、Agent 集成、交互设计、API、实施计划**。实现完成后应据此提炼产品文档 `doc/product/wbs.md`。

## 一、目标与非目标

### 目标

用典型项目管理上的 **Work Breakdown Structure（WBS）** 组织工作，并让 agent 自动按结构执行：

1. **递归工作分解**：一颗 WI 树，非原子 WI 只承载分解，原子 WI 才是可执行单元。
2. **多角色协作**：同一批任务由不同 `role` 的自动会话承担（builder / reviewer / …），`user` 是保留角色（人工节点）。
3. **自动调度**：调度器按 `sequence_num` 顺序推进、同序号异角色并行；完成一个原子 WI 的会话保持存活，接着执行同列表的下一个同角色 WI。
4. **评审与迭代**：评审 WI 驳回时自动复制"上一评审之后到本评审"这一段任务为下一轮迭代，序号顺延。
5. **人工闸口**：`user` 角色的 WI 与"停滞"的 WI 在 UI 的**待办**里等用户处理（通过 / 驳回 / 完成 / 取消 / 重试）。
6. **模板化分解**：用户把一套常用分解写成 YAML 模板放到 `~/.config/trilobite/wi_template/`，带参数占位符；手工会话可用工具（或 UI）一键按模板实例化出整棵 WI 树。
7. **抗断电**：所有 WBS 状态存于单个 SQLite 库（`~/.config/trilobite/wbs.db`），采用 WAL + `synchronous=FULL` + 单事务状态迁移 + 启动自检 + 轮转备份 + 幂等 reconcile，任何时刻断电都不产生"半个状态"或不可读的库。

### 非目标

- 不做多进程 / 分布式调度：调度器只随内置 server 单进程运行（CLI 模式不启用 WBS）。
- 不做跨机器的 WBS 同步、不做权限体系（WI 不是安全边界）。
- 只新增**一个**配置项 `max_auto_sessions`（自动创建会话的全局并发上限，默认 4，见 §六.9）；其余调度参数都是代码常量，`enable_wbs` 之类开关不需要——视图入口即开关（§七）。
- 不改变既有会话/历史/压缩/文件权限机制，只在其中加最小的接缝（§六.3）。

## 二、术语与数据语义

| 术语 | 含义 |
|---|---|
| WI | WorkItem，WBS 树上的一个节点，主键 `wi_number`（从 1 起自增），显示为 `WI00123`（5 位补零） |
| 任务列表（task list） | 某个 WI 的 `tasks`（即它的直接子 WI 集合）。列表顺序由 `(sequence_num, wi_number)` 决定 |
| 原子 WI | 没有子 WI 的 WI，可执行，必须带 `role`；带子 WI 的 WI 不可执行，`role`/`is_review_wi` 失效并被清空 |
| owner WI | 拥有某任务列表的 WI，即子 WI 的父 WI。role→session 映射挂在 owner 上 |
| role | 执行角色字符串。`user` 是**保留角色**：表示该 WI 由人工完成，调度器不派发 |
| auto session / WBS 会话 | 由 WBS 调度器创建、用于承担某 `(owner, role)` 工作的会话，`kind = "wbs"` |
| 评审 WI | `is_review_wi = true` 的原子 WI，用 `WI_review_complete` 关闭，通过/驳回两种结果 |
| 迭代 | 评审驳回产生的任务段复制，名称后缀 `-iter N`，`iteration` 列记次数 |

### 2.1 状态机

状态只有四个（照抄草稿，代码里用同名字面量）：

| 状态 | 含义 |
|---|---|
| `ASN` | assigned，已入库、等待调度或等待人工处理 |
| `WRK` | working，已被派发（或子孙正在执行） |
| `CLS` | closed，完成（评审 WI 由 `review_result` 区分通过/驳回） |
| `CAN` | cancelled，取消 |

迁移规则（**唯一入口是 store 的领域方法**，UI/工具/调度器都不得直接 `UPDATE` 状态列）：

```
ASN --dispatch/激活祖先--> WRK --关闭--> CLS
ASN --人工取消--> CAN
WRK --人工取消--> CAN（级联把未终态子孙置 CAN）
WRK --中断/停滞重试--> ASN（仅当 attention 被人工清掉时；见 §六.6）
CLS / CAN 是终态，不可回退；要重做只能通过评审驳回产生迭代
```

- 进入 `WRK` 时写 `start_time`（每次重新派发都刷新）；进入 `CLS`/`CAN` 时写 `complete_time`。
- **非原子 WI 的状态是推导值**（同一事务内维护）：
  - 派发某原子 WI 时，其**所有祖先**从 `ASN` 提升为 `WRK`；
  - 某 WI 的所有子 WI 都进入终态后，父 WI 置 `CLS`（含"有子被 CAN"的情形）；父 WI 被显式取消时才置 `CAN`。
- 已有子 WI 的 WI 被清空 `role`、`is_review_wi`（加第一个子任务时）；已有子 WI 的 WI 不允许再被当作任务派发。

### 2.2 顺序与并行

在同一个任务列表内：

1. `sequence_num` 小的先执行：序号为 `S` 的组必须等所有 `sequence_num < S` 的兄弟都进入终态。
2. 同一 `sequence_num`、**不同** `role` 的 WI 可并行（各自用各自的 role 会话）。
3. 同一 `sequence_num`、**同一** `role` 的多个 WI，按 `wi_number` 升序依次执行。
4. `role = user` 的 WI 永远不派发，调度器在该组上等待人工动作（这会按其序号阻塞后续任务，是刻意的：人工闸口就是要卡住流程）。
5. 递归：判定一个叶子 WI 是否就绪，还要对它的**每一层祖先**重复规则 1/3。

### 2.3 role 与 session 归属

- 映射挂在 **owner WI** 上：`(owner_wi, role) -> session_id`。同 owner 的同一 role 在所有序号上复用同一个会话（所以不同序号天然串行；同一序号下同 role 的多个 WI 依次落进同一个会话）。
- **跨 owner 不复用**：不同 WI 的 `builder` 是两个独立会话。这条保证了不同任务分支的上下文隔离（评审者不会看到无关分支的内容）。
- 会话在**第一次需要时**创建（lazy）；owner 下所有原子 WI 都终态后，会话保留（便于回看），调度器不再往它派活。
- 会话被删 / 目录丢失时的处理见 §六.7。

### 2.4 评审与迭代

评审 WI 由 `WI_review_complete(passed)` 关闭：

- `passed = true` → `CLS`，`review_result = 'passed'`，等价于普通 WI 完成。
- `passed = false` → `CLS`，`review_result = 'rejected'`，并在**同一事务**里执行迭代复制：

```
设 P = 被驳回评审 WI（seq_P = P.sequence_num）
   S = P 的兄弟列表（按 (sequence_num, wi_number) 排序）
   segment = 从"P 之前最近的一个 review 兄弟之后"到 P 自身（含 P），按序 s_1 … s_n = P
   span = seq_P - seq_{s_1}      # 原段的序号跨度
   D    = span + 100             # 整段位移量 = 原跨度 + 一段推进量（按序号差值算，不按条数算）
1) 拷贝段内每项（保持原有相邻间距，整体后移 D，深拷贝整棵子树）：
     copy.sequence_num = s_k.sequence_num + D      # 最后一项的拷贝 = seq_P + D
     copy.parent_wi    = P.parent_wi
     copy.iteration    = s_k.iteration + 1
     copy.name         = strip_iter_suffix(s_k.name) + f"-iter {s_k.iteration + 1}"
     copy.iteration_of = s_k.wi_number（子孙各自记自己的来源）
     copy.status = 'ASN'、notes 清空、attempts = 0、attention = NULL
2) 顺延 P 之后的所有兄弟（同样后移 D，即"最后一个拷贝 + 与原 P 的差值"）：
     new = max(s.sequence_num + D, prev_new + 1)   # 严格递增，绝不与拷贝撞序号
     prev_new 依次取上一个已分配值，初值 = seq_P + D
3) P.status = 'CLS'、complete_time = now、review_result = 'rejected'
```

序号算术（对应草稿例子，P = 400，segment = [coding(300), code review(400)]）：

```
span  = 400 - 300 = 100
D     = span + 100 = 200
coding 的拷贝       = 300 + 200 = 500      → coding-iter 1
code review 的拷贝  = 400 + 200 = 600      → code review-iter 1
final review        = 500 + 200 = 700      （= 最后一个拷贝 600 + 与原 P 的差值 400→500 的 100）
```

两条性质：**第一个拷贝恒为 `seq_P + 100`**；段内任意相邻两项的新序号差 = 原序号差（间距不因迭代而压缩或膨胀）。

示例（草稿里的例子，序号步长 100）：

```
100 understand context (reviewer)
100 design            (builder)
200 design review     (reviewer, review)
300 coding            (builder)
400 code review       (reviewer, review)   <- 驳回
500 final review      (user, review)
```

驳回 400 后（segment = [300, 400]，D = 200）：

```
100 understand context (reviewer)
100 design            (builder)
200 design review     (reviewer, review)
300 coding            (builder)
400 code review       (reviewer, review)  CLS/rejected
500 coding-iter 1     (builder)
600 code review-iter 1(reviewer, review)
700 final review      (user, review)      <- 原 500 顺延
```

配套语义：

- 迭代 WI 的 `role` 不变，因此**由同一个 role 会话执行**——评审会话天然带着上一轮的上下文与评审意见，`WI_inspect` 也能读到原 WI 的 notes。
- 复制根节点自动追加一条 `author='scheduler'` 的系统 note：`由 WI00xxx 第 N 次迭代生成`。
- `iteration` 存列而不是靠正则解析名字（名字是可改的展示字段，序号/次数必须可查）。
- 评审驳回的 WI 自身**不复活**，历史只增不改（这也是"CLS 不可回退"的原因）。

### 2.5 `user` 角色的交互语义

`role = 'user'` 的 WI 到达队首后进入待办：

| WI 类型 | 可用动作 | 结果 |
|---|---|---|
| 普通 user WI | 完成 / 取消 | `CLS` / `CAN`，可附 notes |
| review user WI | 通过 / 驳回（驳回必填 notes） | `CLS(passed)` / `CLS(rejected)` + 迭代复制 |

用户动作与工具调用走**同一套 store 方法**（`close_item` / `review_item`），保证语义唯一。

### 2.6 WI 模板（`wi_template/`）

把一套常用分解固化成 YAML，实例化时只填参数，避免每次手敲一棵树。

- **位置**：`~/.config/trilobite/wi_template/`（`get_config_dir() / "wi_template"`，与 `config.yaml` 同级）。目录不存在时启动创建；目录为空时写入一份 `example.yaml` 作为可复制的范例（只在空目录时写一次）。
- **模板 id**：文件相对路径去掉扩展名（允许一级子目录，如 `web/feature.yaml` → `web/feature`）。显示名取 YAML 的 `name` 字段，缺省用 id。
- **热加载**：每次列举/实例化都重新扫目录（与 `skills.py` 的做法一致），改 YAML 无需重启。
- **格式**（`*.yaml` / `*.yml`）：

```yaml
name: 功能开发流程            # 可选，显示名；缺省 = 模板 id
description: 从理解上下文到人工验收的标准链路
params:                      # 可选，声明顺序即 UI 表单顺序
  - name: feature            # 参数名（占位符里用的键）
    required: true
    description: 功能名称
  - name: repo_path
    default: src/
    description: 代码根目录

item:                        # 树根；children 递归
  name: "{{ feature }}"
  description: |
    实现功能：{{ feature }}
    代码根目录：{{ repo_path }}
  children:
    - name: understand context
      role: reviewer
      description: 阅读 {{ repo_path }} 与相关文档，输出实现要点
    - name: design
      role: builder
      description: 输出设计（含接口与数据结构）
    - name: design review
      role: reviewer
      is_review_wi: true
      description: 评审设计；不通过则触发迭代
    - name: coding
      role: builder
    - name: code review
      role: reviewer
      is_review_wi: true
    - name: final review
      role: user
      is_review_wi: true
```

- **占位符替换**：字符串字段（`name`、`description`、`notes`）中任何 `{{ param }}`（大括号内允许空格）被参数值替换，**单趟替换**（替换进去的内容不会被再次展开）；`sequence_num`、`is_review_wi`、`role`、参数定义本身不做替换。缺 `required` 参数 → 报错并列出缺哪些；传了模板没声明的参数 → 报错并列出可用参数；缺省值补齐后仍缺失 → 同上。
- **序号**：节点可显式写 `sequence_num`；不写则自动编号——同级按出现顺序从 100 起、步长 100（若同级已有显式序号，则从该组最大值继续 +100，避免与显式值打架）。
- **校验**（加载时逐条做，模板有错不影响其它模板）：`name` ≤200、`description` ≤2000；参数名唯一且非空、`required` 与 `default` 不矛盾；占位符引用的参数必须已声明；**有 `children` 的节点不得写 `role`/`is_review_wi`**（非原子 WI 不可执行）；`is_review_wi` 只出现在叶子；节点数 ≤ 200、深度 ≤ 6。校验失败的模板仍然出现在列举结果里（带 `errors`），UI 标红，工具返回错误提示让用户去改 YAML。
- **实例化落库与手写创建同一条路径**：模板渲染成节点 spec 列表，交给 `store.create_tree(specs, parent_wi, project_id)`，**一个事务**建整棵树（要么全建、要么全不建），叶子 `status = ASN`；`project_id` 缺省沿用入参（可为空）。
- **实例化时机**：调度器运行中也可以应用模板，新 `ASN` 的 WI 下一个 tick 就被派发（受顺序约束）。
- **模板不是数据**：模板本身不入库、不参与调度，只是"创建 WI 的脚本"；改名/删除模板不影响已创建的 WI。

## 三、数据库设计

### 3.1 文件位置与文件集

```
~/.config/trilobite/            # get_config_dir()，遵循 XDG_CONFIG_HOME
├── config.yaml
├── sessions/                   # 既有会话目录（JSON）
├── wi_template/                # WI 模板（用户可编辑的 YAML，见 §2.6）
│   ├── example.yaml
│   └── web/feature.yaml
├── wbs.db                      # 主库（WAL 模式）
├── wbs.db-wal / wbs.db-shm     # SQLite 运行时文件（正常关闭时 wal 被 truncate）
├── wbs.db.bak.1 .. .bak.3      # 轮转备份（VACUUM INTO 生成，物理一致）
└── wbs.corrupt-<ts>/           # 损坏库隔离目录（含 db/-wal/-shm 三件套）
```

- 复用 `config.py` 的 `get_config_dir()`（新增 `get_wbs_db_path()`），与 `sessions/` 同级——用户要备份/迁移整个 trilobite 状态时一个目录带走。
- **禁止**把该库放到网络文件系统 / tmpfs（WAL 需要可靠的共享内存与 fsync 语义），文档与代码注释都写明。

### 3.2 连接与持久化参数

单进程、单连接、只在事件循环线程访问（读极快，写极粗粒度，见 §五）：

```python
def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode = WAL")         # 崩溃安全 + 读写不互相阻塞
    conn.execute("PRAGMA synchronous = FULL")         # 每次 commit fsync WAL：断电不丢已提交事务
    conn.execute("PRAGMA wal_autocheckpoint = 200")   # 控制 WAL 体积（页）
    conn.execute("PRAGMA journal_size_limit = 67108864")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn
```

要点与取舍：

- **WAL + `synchronous=FULL`** 是抗断电的核心：`FULL` 在 WAL 模式下表示"每次 commit 都 fsync WAL"，断电后已提交事务一定在、未提交的一定回滚（SQLite 的原子提交保证，不是我们手写的）。**绝不使用 `synchronous=OFF/NORMAL`、`journal_mode=MEMORY/OFF`**——那是"断电可能丢最近事务甚至损坏"的档位。
- WBS 写频率极低（每个调度决策一次事务、每次 WI 关闭一次事务），`FULL` 的每次 fsync 开销完全可接受。
- 页面大小固定 4096（建库时设，之后不变）；不使用 `mmap_size`（对断电语义无益、且与 -shm 混用有额外顾虑）。
- **关闭流程**：`PRAGMA wal_checkpoint(TRUNCATE)` → 生成备份 → `conn.close()`。这样停机后磁盘上是一个"完整主库 + 空 WAL"，人工拷走单文件也能用。
- 启动流程：`quick_check` → 迁移 → 启动备份（见 §3.5）。

### 3.3 表结构（schema v1，`PRAGMA user_version = 1`）

```sql
CREATE TABLE work_items (
  wi_number     INTEGER PRIMARY KEY AUTOINCREMENT,
  parent_wi     INTEGER REFERENCES work_items(wi_number) ON DELETE CASCADE,
  sequence_num  INTEGER NOT NULL,
  name          TEXT    NOT NULL,
  description   TEXT    NOT NULL DEFAULT '',
  role          TEXT,                          -- NULL = 非原子 WI
  status        TEXT    NOT NULL DEFAULT 'ASN'
                CHECK (status IN ('ASN','WRK','CAN','CLS')),
  is_review_wi  INTEGER NOT NULL DEFAULT 0 CHECK (is_review_wi IN (0,1)),
  review_result TEXT    CHECK (review_result IN ('passed','rejected')),
  project_id    TEXT,                          -- 对应 projects.json 的 project id
  iteration     INTEGER NOT NULL DEFAULT 0,
  iteration_of  INTEGER REFERENCES work_items(wi_number),
  attention     TEXT,                          -- NULL | 'stalled' | 'interrupted' | 'error'
  attempts      INTEGER NOT NULL DEFAULT 0,
  last_error    TEXT,
  create_time   REAL    NOT NULL,
  start_time    REAL,
  complete_time REAL,
  updated_at    REAL    NOT NULL
);

CREATE INDEX idx_wi_tree      ON work_items(parent_wi, sequence_num, wi_number);
CREATE INDEX idx_wi_status    ON work_items(status);
CREATE INDEX idx_wi_project   ON work_items(project_id);
CREATE INDEX idx_wi_attention ON work_items(attention) WHERE attention IS NOT NULL;

-- notes 只追加（草稿里 notes 是"append 的字符串"，这里规范化成行，带作者与时间）
CREATE TABLE wi_notes (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  wi_number  INTEGER NOT NULL REFERENCES work_items(wi_number) ON DELETE CASCADE,
  author     TEXT    NOT NULL,   -- session 目录名 | 'user' | 'scheduler'
  kind       TEXT    NOT NULL,   -- 'start'|'complete'|'cancel'|'review'|'comment'|'system'
  text       TEXT    NOT NULL,
  created_at REAL    NOT NULL
);
CREATE INDEX idx_note_wi ON wi_notes(wi_number, id);

-- role -> session 映射（挂在 owner WI 上）
CREATE TABLE wi_role_sessions (
  owner_wi   INTEGER NOT NULL REFERENCES work_items(wi_number) ON DELETE CASCADE,
  role       TEXT    NOT NULL,
  session_id TEXT    NOT NULL,
  state      TEXT    NOT NULL DEFAULT 'idle'
             CHECK (state IN ('idle','assigned','running','stalled','stopped')),
  current_wi INTEGER REFERENCES work_items(wi_number) ON DELETE SET NULL,
  nudges     INTEGER NOT NULL DEFAULT 0,
  created_at REAL    NOT NULL,
  updated_at REAL    NOT NULL,
  PRIMARY KEY (owner_wi, role)
);
CREATE INDEX idx_wirs_session ON wi_role_sessions(session_id);
CREATE INDEX idx_wirs_current ON wi_role_sessions(current_wi);

-- 运行时开关（schema 版本用 PRAGMA user_version，这里放业务开关）
CREATE TABLE wbs_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- 初始行：('scheduler_enabled','0'), ('version_counter','0')

-- 审计日志：调度决策与状态迁移轨迹（排障 + UI 活动流），保留最近 5000 行
CREATE TABLE wbs_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  wi_number  INTEGER,
  session_id TEXT,
  type       TEXT NOT NULL,    -- dispatch|close|review|cancel|stall|nudge|reconcile|iter|meta
  payload    TEXT,             -- JSON 文本
  created_at REAL NOT NULL
);
CREATE INDEX idx_events_wi ON wbs_events(wi_number, id);
```

设计说明：

- **`is_atomic_wi` 不存列**，是 `NOT EXISTS (SELECT 1 FROM work_items c WHERE c.parent_wi = w.wi_number)` 的推导值（草稿也建议 getter）。过滤器在 SQL 里用 `NOT EXISTS` 表达，并为 `idx_wi_tree` 命中。
- **树不成环**：`parent_wi` 只在建行时写，**永不 UPDATE**（PATCH 接口不接受 `parent_wi`）；新建行不可能指向自己或子孙，因此环不可能出现，无需触发器。
- `role_to_session` 落地为独立表（草稿把它写作 WI 上的 dict）——它是多值关系且带状态机（idle/running），单表更利于调度器查询与恢复。
- `notes` 落地为 append-only 表：草稿要求"append 到 notes 字段"，行化后天然不可变、可显示作者与时间；API/UI 上仍以"notes 列表"呈现。
- `attention` + `attempts` + `last_error` 是新增的必要字段：模型漏调关闭工具、run 报错、用户中断都需要落一个可恢复、可展示的"为啥卡住"。
- `review_result` 让"评审通过/驳回"成为可查询事实（草稿的 passed 只出现在返回值里）。
- `wbs_events` 用 `DELETE FROM wbs_events WHERE id <= (SELECT MAX(id) - 5000 FROM wbs_events)` 在每个 tick 起点裁剪（极少写，开销可忽略）。
- 若 SQLite ≥ 3.37 可用 `STRICT` 表（Python 3.11+ 自带 3.37+，但保守起见不强制，仍按上述类型声明）。

### 3.4 不变量（store 层强制 + 单测覆盖）

1. `parent_wi` 不可变；`role IS NULL` ⇔ 存在子 WI（加第一个子时清空 `role`/`is_review_wi`；删除最后一个子时也不会自动恢复）。
2. 原子 WI 必须有非空 `role`；`is_review_wi = 1` 只对原子 WI 有意义（非原子 WI 上恒为 0）。
3. `review_result` 只在 `is_review_wi = 1` 且 `status = 'CLS'` 时非空。
4. `WRK` 的原子 WI 必须有一个 `wi_role_sessions.current_wi = wi_number` 且 `state IN ('running','stalled')` 的行（派发与状态写入在同一事务）。
5. 终态（`CLS`/`CAN`）的 WI 不再被派发；已终态 WI 的 `role` 不可改。
6. 同一 `(owner_wi, role)` 的行数 ≤ 1（主键保证）；对同一 role 会话，同一时刻至多一个 `current_wi` 处于 `WRK`。

### 3.5 迁移、自检、备份与损坏恢复（抗断电 + 防库损）

**建库/迁移**

- `apply_migrations(conn)`：读 `PRAGMA user_version`，顺序执行 `MIGRATIONS[n]` 的 DDL 脚本，每步一个 `BEGIN IMMEDIATE … COMMIT`，成功后 `PRAGMA user_version = n+1`（同一事务）。
- 执行迁移**之前**先做一次备份（`VACUUM INTO wbs.db.bak.1`）。

**启动自检（三步阶梯）**

```
1) 打开连接 → PRAGMA quick_check
     'ok' → 继续
     其它 → 认为库可疑，走 3)
2) 迁移 + 启动备份：
     VACUUM INTO wbs.db.bak.{1..3}   轮转（旧的 .3 丢弃，.1/.2 后移）
3) 损坏恢复阶梯（从"最不丢数据"到"最能救活"）：
   a. 把 wbs.db / -wal / -shm 整体移到 wbs.corrupt-<ts>/
   b. 从 wbs.db.bak.1（不存在则 .2/.3）复制回 wbs.db，quick_check 通过 → 用备份继续
   c. 备份也不可用 → 建全新空库，进入"降级模式"：
        · 扫 sessions/*/session.json，凡带 wbs_role 的会话按 (owner_wi, role) 重建
          wi_role_sessions 行（session 本身完好，工作不丢）
        · WI 树无法从会话恢复 → UI 顶部红色横幅提示"WBS 数据已重置，请从备份恢复"，
          并要求用户显式重新开启调度（scheduler_enabled 回到 0）
   d. 全程写 wbs_events(type='reconcile')，并在 GET /api/wbs/state 返回
      `db_health: {status:'recovered'|'reset', detail, at}` 供前端显示横幅
```

**为什么这套能扛断电**

| 风险 | 处理 |
|---|---|
| 提交到一半断电 | SQLite 原子提交 + WAL 回滚未提交帧；`synchronous=FULL` 保证已 commit 的帧已落盘 |
| WAL 文件残留/未 checkpoint | 下次打开自动重放 WAL；正常关闭时 `wal_checkpoint(TRUNCATE)` 收尾 |
| 磁盘满（`SQLITE_FULL`）/ I/O 错误 | 事务回滚；调度器捕获后暂停调度（`scheduler_enabled` 置 0）并写入 `attention='error'`，UI 顶部横幅提示 |
| 文件系统谎报 fsync / 断电时扇区半写 | SQLite 用页级 checksum（WAL 帧）+ 双写式日志校验，`quick_check` 能发现；发现则走 3) 的备份恢复 |
| 应用层"半个状态" | 所有跨表状态迁移在**单个** `BEGIN IMMEDIATE` 事务内完成；事务内**不允许出现 `await`**（规则见 §五） |
| 升级迁移写坏 | 迁移前强制备份；迁移失败自动回滚到备份 |
| 用户手工误删 -wal | 库仍在，仅丢掉未 checkpoint 的事务；备份兜底 |

**跨文件一致性（SQLite 之外的状态）**

WBS 库之外只有两类事实：`sessions/<id>/session.json`（本会话属于哪个 role/owner）与 session 目录本身。二者的写入顺序固定为**先库后文件**、且都是幂等操作，因此崩溃只会留下可修复的中间态（§六.7 reconcile 规则表）：

- 派发时：事务提交（`wi_role_sessions.state='assigned'`）→ 确保会话目录与 `session.json` 存在（幂等）→ `agent.start()` → 第二个事务置 `state='running'`。
- 若在"事务提交后、`start()` 前"断电：重开机时 `state='assigned'`，reconcile 直接重新派发（不计入 nudge，不算停滞）。
- 若在"`start()` 后、置 running 前"断电：`state='assigned'` 会重发一次同样的 `<WI_scheduler>` 消息 → 历史里出现两条相同任务提示，模型重复确认后照常干活，**无害**（这个窗口只有毫秒级）。
- JSON 落盘统一改成**原子写**（见 §六.8 的小改动）：`session.json`、`history.json`、`todos.json` 都走 `write_json_atomic()`（写 `*.tmp` → `flush` + `fsync` → `os.replace` → fsync 父目录），避免断电留下半个 JSON 导致会话读不出来。

## 四、系统架构

### 四.1 模块与数据流

```
                        ┌───────────────────────────── frontend ─────────────────────────────┐
                        │  WbsView（主视图/树视图/待办/详情抽屉/创建 WI/调度开关）            │
                        │  store.wbs（items/todo/state 轮询）  api.wbs*（REST）              │
                        └───────────────▲─────────────────────────────────┬───────────────────┘
                                        │ GET /api/wbs/*（3s 轮询）       │ POST/PATCH（用户动作）
┌──────────────── server.py ────────────┴─────────────────────────────────▼───────────────────┐
│  WBS REST 路由（薄层：参数校验 → store）                                                     │
│                                                                                             │
│  WorkItemScheduler（asyncio，1s tick）          Agent 注册表 agents: dict[str, Agent]         │
│   ├─ dispatch_ready()  → store.dispatch()      ├─ auto session Agent（kind='wbs'）           │
│   ├─ reconcile()       ← agent.is_running()    │    · WbsAgentPermission + WBS 提示词        │
│   ├─ nudge / stall 策略                        │    · 虚拟工具 WI_complete/… 由 Agent 执行    │
│   └─ 观察 run 结束（broker.is_running）        └─ 普通会话 / subagent（手工会话不限并发）     │
│                                                                                             │
│  AutoSessionLimiter（concurrency.py，全局一份）：try_acquire / acquire / release              │
│   ← 调度器派发前 try_acquire（不阻塞）；subagent 与 WBS 会话的 run 在结束时 release           │
└───────────────┬──────────────────────────────▲──────────────────────────────────────────────┘
                │ 读写（同步、单连接、事务）     │ 工具调用（WI_complete / WI_review_complete / WI_inspect）
        ┌───────▼─────────┐            ┌───────┴──────────────┐
        │  WorkItemStore  │            │  Agent._wbs（注入）  │
        │  （领域操作）    │            │  on_wi_close/review  │
        └───────┬─────────┘            └──────────────────────┘
                │
        ┌───────▼──────────────────────────────────────────┐
        │ wbs_db.py：连接/PRAGMA/迁移/自检/备份/事务上下文  │
        └───────┬──────────────────────────────────────────┘
                │
        ~/.config/trilobite/wbs.db（WAL, synchronous=FULL）
```

关键点：**调度器不通过 HTTP 驱动会话**，与 `TimerService` 同构地直接调用 `agent.start()`；SSE 只负责把过程呈现到前端。**并发闸门**（`max_auto_sessions`）是同一进程内的一个共享信号量，跨 WBS 调度与 `task` subagent 两条路径统一生效（§六.9）。

### 四.2 新文件与改动清单（后端）

| 文件 | 内容 |
|---|---|
| `src/trilobite/wbs_db.py` | 连接与 PRAGMA、`apply_migrations`、`quick_check`/备份/轮转/损坏恢复、`transaction()` 上下文管理器（`BEGIN IMMEDIATE`，禁止事务内 await）、`get_wbs_db_path()` |
| `src/trilobite/wbs_store.py` | 领域层：创建/更新/删除 WI、`create_tree(specs, parent_wi, project_id)`（整树单事务，模板与 `WI_create` 共用）、`close_item`、`cancel_item`、`review_item`（含迭代复制）、`inspect_item`、`dispatch_item`（WRK 迁移 + attempts/nudges）、`role_session_*`、`ready_items()`（就绪判定 SQL）、`todo()`、`filters` 查询、`bump_version()`（供前端轮询） |
| `src/trilobite/wi_templates.py` | 模板发现与渲染：`get_template_dir()`、`discover_templates()`（扫 `*.yaml`/`*.yml`，热加载）、`parse_template()`（YAML → 树 spec + 校验错误）、`render(item, values)`（`{{ param }}` 单趟替换 + 缺参校验）、`instantiate(id, values, parent_wi, project_id)`（调 `store.create_tree`）、空目录写 `example.yaml` |
| `src/trilobite/wbs_scheduler.py` | `WorkItemScheduler`：`start()/shutdown()`、`_tick()`（1s）、`dispatch_ready()`、`reconcile()`、`create_role_session()`、`compose_task_prompt()`、nudge/stall 策略、`on_wi_closed()`（工具回调后的补动作：置会话 idle、触发下一次 tick） |
| `src/trilobite/wbs_session.py`（可选，也可并入 scheduler） | 自动会话的创建/恢复：写 `session.json`（含 `wbs_*` 字段）、构造 `Agent`、注册进 `agents` |
| `src/trilobite/tool_call.py` | 新增虚拟工具定义 `WI_COMPLETE_DEF` / `WI_REVIEW_COMPLETE_DEF` / `WI_INSPECT_DEF` / `WI_TEMPLATE_LIST_DEF` / `WI_TEMPLATE_APPLY_DEF` / `WI_CREATE_DEF`（仅定义，执行在 Agent） |
| `src/trilobite/permission.py` | `WbsAgentPermission`（文件类工具 + 关闭/查看类 WI 工具；不含 `task`/`sleep_until`）；`AgentPermission.extra_tool_defs` 通用机制；`PrimaryPermission.extra_tool_defs = (WI_INSPECT/TEMPLATE_LIST/TEMPLATE_APPLY/WI_CREATE)`（手工会话可建 WI，不可关闭） |
| `src/trilobite/prompts.py` | `WBS_SESSION_PROMPT`（系统提示词追加段）、`WBS_TASK_TEMPLATE`（任务注入）、`WBS_REVIEW_FEEDBACK_TEMPLATE`（驳回意见注入）、`WBS_TOOLS_PROMPT`（主会话的模板/创建工具用法段） |
| `src/trilobite/agent.py` | `wbs_role` / `wbs_owner_wi` / `wbs_service` 参数（`wbs_service` 注入**所有** server 会话）；`limiter` 参数（§六.9）+ `is_auto_session` + run 起始 acquire / `finally` release；`kind` 增加 `'wbs'`；提示词追加（主会话追加 `WBS_TOOLS_PROMPT`）；`extra_tool_defs` 广告；WI 工具执行分支 + `wi_closed` 终止语义；`snapshot` 增加 wbs 与并发字段 |
| `src/trilobite/concurrency.py` | `AutoSessionLimiter`（`try_acquire` / `acquire` / `release` / `running` / `limit` / `queued`）+ `create_limiter(config)`（读 `max_auto_sessions`，非法回落 4 并告警） |
| `src/trilobite/config_example/config.yaml` | 新增 `max_auto_sessions: 4`（唯一的配置增量，见 §六.9） |
| `src/trilobite/server.py` | startup 装配（db → store → scheduler，`load/recover` + `start()`）、shutdown（`await scheduler.shutdown()` → checkpoint → 备份）、`/api/wbs/*` 路由（含模板）、`_get_or_create_agent` 支持 wbs 会话、`create_session_internal()` 抽出供调度器复用、删除会话时拒绝删除被 WBS 引用的会话 |
| `src/trilobite/jsonio.py` | `write_json_atomic()`，替换现有 5 处 `session.json` 与 `history.json` 的直接 `write_text` |

前端清单见 §九。

### 四.3 启动 / 关闭装配

```python
@app.on_event("startup")
async def startup():
    ...
    wbs_db = WbsDatabase(get_wbs_db_path())        # quick_check + migrate + 备份 + 降级
    wbs_store = WorkItemStore(wbs_db)
    scheduler = WorkItemScheduler(
        store=wbs_store,
        sessions_dir=get_sessions_dir(),
        get_agent=_get_or_create_agent,
        create_session=create_session_internal,
        config=config,
    )
    scheduler.reconcile()      # 读库 + 扫 session.json，修复中间态（§六.7）
    scheduler.start()          # asyncio.create_task(self._tick())

@app.on_event("shutdown")
async def shutdown():
    await scheduler.shutdown()          # 取消 tick，等待在途事务
    wbs_store.checkpoint_and_backup()   # wal_checkpoint(TRUNCATE) + VACUUM INTO bak
    wbs_db.close()
```

### 四.4 调度循环（1s tick，与 `TimerService._tick` 同构）

```python
async def _tick(self):
    while True:
        await asyncio.sleep(1.0)
        try:
            await self.run_once()
        except Exception:
            log.exception("wbs tick failed")   # 单次失败不终止 tick

async def run_once(self):
    if not self.store.scheduler_enabled():
        return self.store.prune_events()
    self.reconcile()              # 观察运行中的会话是否已结束（§六.6）
    for item in self.store.ready_items(limit=DISPATCH_PER_TICK):  # 常量 8
        if not self.limiter.try_acquire():          # 全局并发配额（§六.9），没有空位就留给下一个 tick
            break
        try:
            await self.dispatch(item)               # 成功即由被派发的 run 负责释放配额
        except Exception:
            self.limiter.release()                  # 派发失败自己还回去
            raise
```

`dispatch(item)` 的步骤（顺序即崩溃安全顺序）：

```python
owner, role = item.parent_wi, item.role
row = self.store.get_role_session(owner, role)
session_id = row.session_id if row else None

# 1) 事务：占位 + 状态迁移（durable 之后才开始真正跑）
with self.store.transaction() as tx:
    tx.set_wi_working(item.wi_number)          # ASN→WRK, start_time, attempts+1, 祖先激活
    row = tx.ensure_role_session(owner, role, state='assigned', current_wi=item.wi_number)
    tx.write_note(item.wi_number, author='scheduler', kind='start', text=…)
    tx.bump_version()

# 2) 会话就绪（幂等；新会话 = 新 session 目录 + session.json + Agent + agents[session_id]）
agent = await self.ensure_agent(row.session_id, owner, role, item.project_id)

# 3) 注入任务（普通用户消息）；配额已由调用方预留
prompt = self.compose_task_prompt(item, agent)
await agent.start(prompt)                      # 内部 set_running(True) + create_task(run)

# 4) 事务：确认已开跑
with self.store.transaction() as tx:
    tx.set_role_session_state(owner, role, 'running', current_wi=item.wi_number)
    tx.bump_version()
```

注意：

- `agent.start()` 之前必须确认 `not agent.is_running()`（`_get_or_create_agent` 出来的 Agent 若正在跑，说明上一条任务未收尾，改为 nudge 而不是新的 start）。
- 事务内不做 `await`（DB 是同步调用；`agent.start()` 等异步动作一律在事务外）。
- 一次 tick 内多个 WI 的派发互相独立，逐个 await（不是 gather）；可同时派发多少由全局配额决定（§六.9）。
- 配额是"预留 → run 结束时释放"的所有权转移：`try_acquire()` 成功后的那个 run 一定会在 `finally` 里 `release()`，路径上不会泄漏（派发抛异常时由 `run_once` 还回去）。

## 五、事务与并发规则

1. **单写者**：只有 server 进程写库；CLI 不打开库（若非要用，只读 `file:wbs.db?mode=ro`）。
2. **单连接**：`sqlite3.Connection` 在事件循环线程内使用，所有写操作串行，用 `threading.Lock` 之外再加 `asyncio.Lock` 兜住"读-改-写"跨 await 的窗口。
3. **事务边界**：一个用户动作 = 一个事务；一个调度决策 = 至多两个事务（占位、确认开跑）。绝不"跨 await 持有事务"。
4. **粗粒度**：宁可让一次事务多写几行（WI 状态 + role 会话状态 + note + event + version），也不要分多次提交——断电时的中间态越少越好。
5. **读**：HTTP GET 全部读同一连接（WAL 模式下读写不打架），小表 + 索引，单次查询亚毫秒级。
6. **版本号**：任何写事务都给 `wbs_meta.version_counter` 自增，前端轮询 `GET /api/wbs/state?since=N` 时只在版本变化时拉全量（省一次全表拉取）。
7. **跑多少个**：与"写"无关的第二类并发——同时运行的自动会话 run 数由 `max_auto_sessions` 全局闸门控制（§六.9），调度器只做非阻塞预留，绝不阻塞在配额上。

## 六、Agent 集成

### 六.1 会话种类与 `session.json` 字段

auto session 就是一个普通会话目录（`sessions/<uuid32>/`），`session.json` 追加字段：

```json
{
  "name": "WI00123 content page · builder",
  "working_dir": "/home/leo/dev/site",
  "titled": true,
  "created_at": 1794801346.27,
  "wbs_role": "builder",
  "wbs_owner_wi": 412,
  "project_id": "…"
}
```

- `wbs_role` 存在即 `kind = "wbs"`（`Agent.kind` 的第三态：`main | subagent | wbs`）。
- `titled: true` + 名称直接给定，跳过 `_maybe_auto_title`（否则标题会变成 `<WI_scheduler>` 的前 50 字）。
- `wbs_current_wi` **不写进 session.json**（易与库冲突）：当前任务以 `wi_role_sessions.current_wi` 为唯一事实源，运行时经 `Agent` 暴露给前端。
- 复用 `project_id`：owner WI 带项目则在项目 `working_dir` 里建会话并归属该项目，sidebar 里自然归位。

### 六.2 权限

```python
class WbsAgentPermission(AgentPermission):
    tool_names = ALL_TOOL_NAMES                       # read/glob/grep/edit/write/bash/TodoList/skill
    advertised_tool_names = ALL_TOOL_NAMES
    extra_tool_defs = (WI_COMPLETE_DEF, WI_REVIEW_COMPLETE_DEF, WI_INSPECT_DEF)
    exposes_task = False; exposes_sleep = False        # 不派生 subagent、不挂起
    block_message = "Error: {tool} tool is not available to a WBS session."
```

`AgentPermission` 增加通用机制（最小改动）：

```python
extra_tool_defs: tuple[dict, ...] = ()

def filter_definitions(self, enable_vl=False):
    ...existing...
    defs.extend(self.extra_tool_defs)

def intercept(self, tool_name):
    if tool_name in self.tool_names: return None
    if tool_name in {d["function"]["name"] for d in self.extra_tool_defs}: return None
    ...existing flags...
```

`PrimaryPermission` / 两个 subagent 权限保持不变（`extra_tool_defs` 缺省空）；`PrimaryPermission` 额外广告创建类工具（见 §六.5 矩阵），两个 subagent 权限**不**广告任何 WI 工具（subagent 更不该造任务）。

### 六.3 提示词

`Agent.__init__` 的 role_prompt 选择处多一个分支（与 subagent 完全同构）：

```python
if self._subagent_type: role_prompt = subagent_system_prompt(...)
elif self._wbs_role:    role_prompt = SYSTEM_PROMPT + "\n\n" + wbs_system_prompt(self._wbs_role)
else:                   role_prompt = SYSTEM_PROMPT + "\n\n" + WBS_TOOLS_PROMPT   # 主会话
```

`prompts.py` 新增 `WBS_SESSION_PROMPT`（所有 WBS 会话共用）+ `WBS_ROLE_PROMPTS`（可选的角色补充，如 builder/reviewer 的默认职责）+ `wbs_system_prompt(role)` + `WBS_TOOLS_PROMPT`（主会话的创建类工具用法）。

`WBS_TOOLS_PROMPT`（主会话）要点：

- WBS 是什么、WI 树/角色/序号/评审的极简说明（够用即可，不喧宾夺主）。
- **什么时候用**：用户要求"拆解/规划/按流程建任务""用模板建一套任务"时；不要因为任何编码任务就顺手建 WI。
- **先看模板**：`WI_template_list` → 选模板 → **缺的必填参数先问用户**，不猜；参数值来自用户原话。
- **没有合适模板**时用 `WI_create` 手写结构，并把结构（序号/角色/评审点）先跟用户确认再落库。
- 创建后把 `WI` 号报给用户，说明"调度需要用户自行开启"（默认暂停）。
- 不要修改/关闭 WI（没有这些工具）；要调整请让用户在 WorkItems 视图里操作。

系统提示词追加段要点（草稿"其他必要信息（TODO）"的落地）：

- **身份**：你是一个 WBS 自动会话，角色 `{role}`，为一个原子 WI 工作；你是可复用会话——完成一个 WI 后进入空闲，等待被派下一个 WI。
- **树与顺序概念**：WI 树、非原子/原子、`sequence_num` 顺序与同序号异角色并行、`user` 角色由人完成；这些只是让你理解上下文，**你只对自己被指派的那个 WI 负责**。
- **收尾纪律（硬性）**：工作结束时**必须**调用 `WI_complete`（普通 WI）或 `WI_review_complete`（评审 WI，带 `passed`）。不调用即视为未完成，调度器会提醒你；提醒后仍不调用，该 WI 会被标记停滞并等人介入。
- **reviewer 角色**：以批判视角核对上游交付物，给出可执行的驳回理由（写进 `notes`），不要直接改代码——除非该 WI 描述里明确要求。
- **边界**：不修改与自己 WI 无关的文件；`WI_inspect` 只读；不要绕过 WI 描述里的范围。
- **没有** `task`（不能派生 subagent）与 `sleep_until`（没有可被唤醒的自主时间）。

### 六.4 任务注入（普通 user 消息，非 system）

```
<WI_scheduler version="1">
Role: {role}
Iteration: {n}          # 仅 n>0 时出现

Parent WI:
  wi_number: WI00412
  name: content page
  description:
{父 description | (none)}
  siblings (sequence_num, wi_number, status, role):
    100 WI00420 CLS reviewer
    100 WI00421 CLS builder
    200 WI00422 CLS reviewer (review: passed)
    300 WI00423 WRK builder        <- 你之前做的
    400 WI00424 ASN reviewer (review)
    ...

Current Task:
  wi_number: WI00423
  name: coding
  description:
{task description | (none)}
  notes:
{该 WI 的历史 notes（含上一轮评审意见），无则 (none)}

Closing:
  完成后调用 WI_complete(wi_number=WI00423, notes="…")；
  若这是评审 WI，改用 WI_review_complete(passed=true|false, notes="…")。
</WI_scheduler>
```

补充规则：

- 任务列表用**全量兄弟**（含状态）而不是只列未完成项，便于模型理解自己在流程中的位置。
- 驳回意见走 `WBS_REVIEW_FEEDBACK_TEMPLATE`，作为**同一条注入消息的追加段**（不额外发一条消息，避免一条派发触发两个 run）。
- 模型可以自行读文件/跑命令，历史里此前的轮次天然保留（同一 role 会话复用）——这是把 role 会话按 owner 复用的最大收益：评审者记得上一轮的争点。

### 六.5 虚拟工具协议

六个工具都是"仅 LLM 可见、执行在 Agent"，与 `task`/`sleep_until` 完全同构。按会话种类分发（由 `extra_tool_defs` 广告，见 §六.2）：

| 工具 | 用途 | 主会话 | WBS 会话 |
|---|---|:--:|:--:|
| `WI_complete` | 关闭当前原子 WI | — | ✓ |
| `WI_review_complete` | 关闭评审 WI（通过/驳回） | — | ✓ |
| `WI_inspect` | 查看 WI 详情 / 子树 / notes | ✓ | ✓ |
| `WI_template_list` | 列出可用 WI 模板（含参数与结构预览） | ✓ | — |
| `WI_template_apply` | 按模板实例化一棵 WI 树 | ✓ | — |
| `WI_create` | 按给定结构手工建一棵 WI 树 | ✓ | — |

不给 WBS 会话创建类工具的理由：它职责单一（干完当前 WI 就收工），让它自己造任务会破坏调度语义（新 WI 归哪个 owner、谁来评审都无从约束）。

**关闭类 + 查看类**（执行在 `Agent.run` 分支）：

```jsonc
// WI_complete
{"name":"WI_complete",
 "description":"Close the current atomic work item as completed. Call this exactly once when your assigned work is finished. The session then goes idle and waits for the next item.",
 "parameters":{"type":"object","properties":{
   "wi_number":{"type":"integer","description":"The WI number you were assigned"},
   "notes":{"type":"string","description":"What you did, decisions, and anything the next role must know"}},
  "required":["wi_number","notes"]}}

// WI_review_complete
{"name":"WI_review_complete","parameters":{"type":"object","properties":{
   "wi_number":{"type":"integer"},
   "passed":{"type":"boolean","description":"true = approved, false = rejected (triggers an iteration)"},
   "notes":{"type":"string","description":"Why it passed/failed; for a rejection, exactly what must change"}},
  "required":["wi_number","passed","notes"]}}

// WI_inspect
{"name":"WI_inspect","parameters":{"type":"object","properties":{
   "wi_number":{"type":"integer"},
   "include_notes":{"type":"boolean","description":"Also return the note history (default false)"}},
  "required":["wi_number"]}}
```

**创建类（仅主会话）**：

```jsonc
// WI_template_list —— 无必填参数，直接返回模板目录快照
{"name":"WI_template_list",
 "description":"List the WBS templates available in the config folder (~/.config/trilobite/wi_template). Each entry shows its id, description, parameters (name/required/default) and a compact item-tree preview. Call this before WI_template_apply.",
 "parameters":{"type":"object","properties":{
   "preview":{"type":"boolean","description":"Include the item tree preview (default true)"}}}}

// WI_template_apply
{"name":"WI_template_apply",
 "description":"Create a whole WBS tree from a YAML template. Returns the created WI numbers. Ask the user for missing required parameters instead of guessing.",
 "parameters":{"type":"object","properties":{
   "template":{"type":"string","description":"Template id, e.g. \"web/feature\""},
   "values":{"type":"object","description":"Parameter values keyed by declared param name",
             "additionalProperties":{"type":"string"}},
   "parent_wi":{"type":"integer","description":"Attach the created tree under this WI; omit for a top-level tree"},
   "project_id":{"type":"string","description":"Project to own the created items (UI filter/grouping only)"}},
  "required":["template"]}}

// WI_create —— 手工结构（供没有模板或需要定制时使用）
{"name":"WI_create",
 "description":"Create work items directly from a structure, without a template. Sibling order is given by sequence_num (auto 100,200,... when omitted); a node with children is non-executable and must not carry a role.",
 "parameters":{"type":"object","properties":{
   "parent_wi":{"type":"integer"},
   "project_id":{"type":"string"},
   "items":{"type":"array","items":{
     "type":"object","properties":{
       "name":{"type":"string","description":"≤200 chars"},
       "description":{"type":"string","description":"≤2000 chars"},
       "role":{"type":"string","description":"builder/reviewer/user or any custom role; omit when this node has children"},
       "sequence_num":{"type":"integer"},
       "is_review_wi":{"type":"boolean"},
       "children":{"type":"array","items":{"type":"object","description":"same shape, recursive (depth ≤ 6, ≤200 nodes total)"}}},
     "required":["name"]}}},
  "required":["items"]}}
```

`WI_template_list` 返回（纯文本，便于模型读）：

```
templates in ~/.config/trilobite/wi_template:
  web/feature  功能开发流程
    description: 从理解上下文到人工验收的标准链路
    params: feature (required), repo_path (default: "src/")
    tree:
      {{feature}}                 (non-atomic)
        100 understand context    reviewer
        100 design                builder
        200 design review         reviewer  [review]
        300 coding                builder
        400 code review           reviewer  [review]
        500 final review          user      [review]
  broken/thing   ⚠ invalid: params.feature used in item.name but not declared
```

成功/失败返回约定：

| 工具 | 情况 | 返回 |
|---|---|---|
| `WI_template_apply` | 成功 | `Created WI00430 ({{feature}} → content page) with 6 descendants: WI00431…WI00436. Scheduler will pick up WI00431 when enabled.` |
| `WI_template_apply` | 缺必填参数 | `Error: missing parameter(s): feature. Available params: feature (required), repo_path (default "src/").` |
| `WI_template_apply` | 模板不存在 / 有校验错误 | `Error: template "web/feature" not found. Available: …` / `Error: template "web/feature" is invalid: …` |
| `WI_template_apply` / `WI_create` | 父 WI 不可挂（已成 WRK/CLS/CAN，或深度超限） | `Error: WI00412 is already being executed (WRK); cannot attach new tasks.` / `Error: depth limit 6 exceeded.` |
| `WI_create` | 结构非法（有子节点又带 role、名字超长…） | `Error: node "design" has children, so it cannot have a role.` |
| `WI_create` | 成功 | 同上格式的创建摘要（返回每一层 `WI` 号，便于模型后续引用） |
| 关闭类 | `wi_number` ≠ 本会话当前 WI | `Error: WI00124 is not assigned to this session (current: WI00123).` |
| 关闭类 | 已关闭（幂等重放） | `WI00123 is already closed as completed.` |
| 关闭类 | 普通 WI 用 review 工具 / 反之 | `Error: WI00123 is a review item, use WI_review_complete.` / 反向同理 |
| 任意 | 主会话调用关闭类 / WBS 会话调用创建类 | `Error: WI_complete is not available to this session.` |
| 任意 | 服务未注入（CLI / subagent） | `Error: WI tools are only available in server sessions.` |

创建类工具写库后即 `bump_version()`（前端 3s 内自动刷新），并把创建摘要写进 `wbs_events`（`type='create'`）。

`WI_inspect` 返回结构（纯文本，便于模型读）：

```
WI00412 content page  [WRK]  role: -  atomic: no
children:
  100 WI00420 CLS reviewer  understand context
  100 WI00421 CLS builder   design
  200 WI00422 CLS reviewer (review passed)  design review
  300 WI00423 WRK builder   coding
  400 WI00424 ASN reviewer (review)        code review
  500 WI00425 ASN user (review)            final review
notes: (include_notes=true 时逐条追加)
```

**终止语义**：`WI_complete` / `WI_review_complete` 成功返回的结果与其兄弟工具结果一并 `insert_result` 落盘、并发 `tool_result` 事件，但**不再发起下一次 LLM 请求**——run loop 在结果处理完后 `break`（等价于 `done`）。草稿要求"不将结果发送到 API，但正常保存结果以确保会话信息完整"即指此。会话转 `idle`，不封存（不是 subagent 的 `sealed`）。

### 六.6 run 结束的判定、nudge 与停滞

调度器不订阅 broker，改为**每 tick 主动观察**（省一套订阅生命周期，且断电恢复天然打到同一条路径）：

```
对每条 wi_role_sessions.state IN ('assigned','running') 的行：
  agent = agents.get(session_id) 或 目录存在但未加载 → 未运行
  running = agent.is_running() if agent else False
  wi = 库里的 current_wi
  case:
    state='assigned' 且 not running
        → run 未真正开跑（崩溃窗口）：重新派发（不计 nudge）
    state='running' 且 running == True
        → 正常进行中：什么都不做
    state='running' 且 running == False:
        if wi 仍是 WRK:                     # 会话结束了但没关 WI
            nudges += 1
            if nudges <= MAX_NUDGES(=2):
                await agent.start(NUDGE_PROMPT)       # "你的 WI 还没关闭，请调用 …"
            else:
                state='stalled'; wi.attention='stalled'; wi.last_error='no closure tool call'
                该 owner 的任务列表停止派发；写 event('stall')
        else:                               # 正常收尾
            state='idle'; current_wi=NULL; nudges=0
            若 owner 全部终态 → owner 及其祖先按规则 CLS
```

中断/异常分支：

- 用户点"停止"（`/interrupt`）→ 该 run 以 `interrupted` 结束，WI 仍是 `WRK` 且 `agent.is_running()==False` → 走上面的 nudge 路径。为避免"用户主动中断却被自动重新催活"，`interrupt` 路由对被 WBS 引用的会话额外做一件事：把该 WI 置 `attention='interrupted'`、role 会话 `state='stopped'`，调度器不 nudge，等用户在待办里点【重试】或【取消 WI】。
- run 以 `error` 结束（`_final_state=='error'`）→ `attention='error'` + `last_error` 文本、`state='stalled'`，同上等人。
- 全局配额（`max_auto_sessions`，§六.9）没有空位 → 本轮不派发（下一 tick 再来），不算失败。

### 六.7 reconcile 规则表（启动时 + 每 tick）

| 观察到的中间态 | 修复动作 |
|---|---|
| `state='assigned'` 但会话目录不存在 | 重建会话目录/`session.json`（同一 `session_id`），保持 assigned 再派发 |
| `state` 引用 `session_id`，但该会话已被删除 | 新建一个 auto session 替换（新 `session_id`），note 记"角色会话丢失，已重建"，WI 回 `ASN` |
| `current_wi` 指向的 WI 已 `CLS`/`CAN` | 归位 `idle`、`current_wi=NULL`、`nudges=0`，并触发祖先收敛 |
| WI `WRK` 但没有任何 role 会话指向它（库被部分恢复/手工改库） | WI 回 `ASN`，写 note + `attention='error'`，等人工点【重试】 |
| `attention='stalled'` 但对应 role 会话已 idle | 保持 stalled（等人处理），仅刷新 `updated_at` |
| 项目的 `working_dir` 已不存在 | 该项目的 WI 全部暂停派发（`attention='error'`，note 写明），UI 待办里提示 |
| 库里存在的 owner WI 已删除（`ON DELETE CASCADE` 级联过） | role 会话行随 cascade 消失；会话目录保留（不删，用户可回看） |

调度器在 reconcile 期间**不派发**，保证修复先于推进。

### 六.8 与既有机制的边界

- **历史/压缩**：WBS 会话就是普通会话，压缩照旧。压缩后仍能继续（当前 WI 由库记录，不依赖历史）。
- **文件权限**：WBS 会话访问工作区外路径时照旧触发 `permission_request`，复用既有全局审批横幅；WBS 视图额外显示"等待审批"计数（从 `pendingRequests` 读）。
- **JSON 原子写**（本功能附带的小改动，抗断电必需）：新增 `jsonio.write_json_atomic()`，替换 `history.py:85`、`agent.py:1007/1034/1728`、`server.py:318/329/344/407/429`、`cli.py:354` 的直接 `write_text`。
- **删除会话**：`DELETE /api/sessions/{name}` 若该会话被 `wi_role_sessions` 引用（且对应 WI 未终态），返回 `409`，提示"请在 WorkItems 视图中先取消/完成该 WI"。

### 六.9 自动会话的全局并发上限

自动创建的会话（subagent、WBS 自动会话、以及 WBS 自动会话派生的 subagent）可能成批出现（一次 `task` 调用可带多个 subagent、调度器一个 tick 可派发多个 WI），必须有一个**全局**闸门限制同时打上游的 run 数。

**配置项**（新增，写入 `config_example/config.yaml`）：

| 键 | 类型 | 默认 | 含义 |
|---|---|---|---|
| `max_auto_sessions` | int ≥ 1 | `4` | **自动创建会话**的最大并发运行数（全局，跨会话/跨项目）。手动创建的主会话不受限制、永不被阻塞 |

- 非法值（非整数 / < 1 / 缺失）→ 回落 `4` 并 `log.warning`；配置在启动时读取，改值需重启服务。
- 只改一个键，不加 `wbs_` 前缀：它同时约束 subagent，与 WBS 无关的普通任务也受益。

**计数口径**：以"**正在运行的 run 数**"计，会话存在但空闲不算。判定一个会话是否算"自动创建"（`Agent.is_auto_session`）：

```
is_auto_session = (subagent_type is not None) or (wbs_role is not None)
```

主会话（用户手工创建，`kind='main'`）恒为 `False`——用户自己的对话永远不进闸门，也不会被自动任务挤掉。WBS 自动会话当前没有 `task` 工具（§六.5），所以"WBS 会话派生的 subagent"今天不会出现；但计数口径按定义覆盖它，将来给 WBS 会话开放 `task` 时无需改闸门。

**实现（`src/trilobite/concurrency.py`）**：

```python
class AutoSessionLimiter:
    def __init__(self, limit: int):  self._sem = asyncio.Semaphore(limit); self.limit = limit; self.running = 0
    def try_acquire(self) -> bool:   # 非阻塞（调度器用：没空位就下一 tick 再来）
    async def acquire(self) -> None: # 阻塞等待（一次 task 调用里的 subagent 排队）
    def release(self) -> None:       # 幂等保护：只释放自己持有的
```

- server 与 CLI 各创建一个实例（`create_limiter(config)`），与 `timer_service` / `wbs_service` 一样**注入 Agent**（`Agent(..., limiter=...)`）。单进程内全局唯一，两个入口各自独立。
- **每个自动会话的 run 在返回前持有一个配额**：`Agent.run()` 的 `finally` 里 `if self._auto_slot_held: release()`；`_run_as_subagent()` 在 `await self.run()` 之前 `await limiter.acquire()`（阻塞排队）。主会话的 run 不 acquire。
- **WBS 调度器不阻塞**：`try_acquire()` 失败就 `break` 出本轮派发循环（WI 保持 `ASN`，下一 tick 再来），绝不在 tick 里 `await` 配额——否则 1s 心跳被卡死。派发成功时配额所有权移交给那个 run（`agent` 侧置 `_auto_slot_held=True` 后 `start()`）。
- **一次 `task` 调用请求 N 个 subagent**（N > 剩余配额）：前几个立刻跑，其余在 `await acquire()` 上排队；父 agent 的 `asyncio.gather` 自然等全部完成，`<task_result>` 聚合顺序不变。前端把排队的 subagent 显示为 `queued`（`subagents` 事件里 `state: "queued"`，跑起来后 `subagent_state` 推 `running`）。
- **用户手动给空闲 WBS 会话发消息**（会话空闲时插话会起一个 run）与**调度器的 nudge** 起的 run 也算自动会话 → 同样 `acquire()`（可能排在 subagent 后面），避免绕过闸门。
- **配额泄漏防护**：`release()` 前清 `_auto_slot_held`；`Agent.cancel()/stop()/interrupt()` 都走 `run()` 的 `finally`，所以中断也归还；服务关闭时 `scheduler.shutdown()` 等所有 run 结束（`agent.stop()`）后再退出，避免退出时统计错乱。
- **可观测**：`limiter.running` / `limit` / 排队数暴露到 `GET /api/wbs/state` 与 SSE 的 `init` snapshot，UI 直接读、不额外发请求，顶栏显示 `自动会话 2/4`。

**为什么是"自动创建"而不是"全部会话"**：人可能同时开多个手工会话（那是用户自己的显式操作，不该被拒），而 subagent/WBS 会话是程序批量生成的，必须有一道闸；把两者分开也就不需要用户为日常对话调参。

## 七、交互设计

### 7.1 入口与导航

sidebar 顶部创建栏由 `[+ Session][+ Chat][+ Project]` 改为：

```
[WorkItems] [+ Session] [+ Chat] [+ Project]
```

- `WorkItems` 是**切换视图按钮**（不是创建按钮）：点击进入 WBS 主视图，按钮高亮；当前视图为 WBS 时，点击当前选中会话 / 点会话行即回到对话视图。
- 主区域视图状态：`view: 'chat' | 'files' | 'wbs'`（`App.vue` 里把 `showFiles` 扩展成三态；切换会话时重置为 `'chat'`）。
- WBS 视图无需选中会话也能打开（不依赖 `currentSession`），移动端打开时自动收起 sidebar。
- 侧边栏中 WBS 会话（`kind='wbs'`）显示一个小徽章：`builder` / `reviewer` / …，鼠标悬停显示所属 WI（`WI00423 content page`）；正在跑的任务在 session 行尾显示当前 WI 号。

### 7.2 WBS 主视图骨架

```
┌──────────────────────────────────────────────────────────────────────────────────────┐
│ WorkItems   [项目: 全部 ▾]   [调度: 运行中 ●/已暂停]         [+ WorkItem]   主视图|树视图 │
├───────────────────────────────────────────────┬──────────────────────────────────────┤
│ Filters: [Name ⊃ "page" ×] [Status: ASN ×] [+] │ 待办                                 │
│ ┌───────────────────────────────────────────┐ │ ┌──────────────────────────────────┐ │
│ │ WI      │ 名称        │ 角色 │ 状态 │ 序号 │ │ │ 需要你处理 (2)                   │ │
│ │ WI00412 │ content page│  -   │ WRK  │  100 │ │ │  ▶ WI00425 final review          │ │
│ │ WI00423 │ coding      │build.│ WRK  │  300 │ │ │    [通过] [驳回] [详情]          │ │
│ │ WI00424 │ code review │rev.  │ ASN  │  400 │ │ │  ▶ WI00430 coding     停滞       │ │
│ │ …                                             │ │    [重试] [取消] [详情]           │ │
│ └───────────────────────────────────────────┘ │ ├──────────────────────────────────┤ │
│                                               │ │ 进行中 (1)  WI00423 · builder    │ │
│                                               │ │ 排队中 (3)  …                    │ │
└───────────────────────────────────────────────┴──────────────────────────────────────┘
```

- **顶部栏**：项目下拉（全部/某项目，仅前端过滤也能用，但列表接口支持 `project_id` 下推）、调度开关（`运行中`/`已暂停`，即 `wbs_meta.scheduler_enabled`；暂停时进行中的 run 不被打断，只是不再派发新任务）、**并发指示**（`自动会话 2/4`，取自 `state.auto_sessions`；达到上限时变琥珀色并带 tooltip"已达 max_auto_sessions，排队中的 WI 会在有空位时派发"）、`[+ WorkItem]`、Tab（主视图/树视图，选择记 localStorage）、刷新状态点（上次数据版本）。
- **主视图左栏**：
  - `Filters: [+]`：点 `+` 弹出小面板：先选类型（`名称包含` / `状态` / `是否原子` / `项目` / `角色`），再填值，确认后成为一枚 chip；chip 尾部的 `×` 移除。**只有 AND 逻辑**（草稿要求）。过滤器写入 localStorage（键 `trilobite.wbs.filters`），刷新后保持。
  - 表格列：`WI`（`WI00123`，等宽字体）、`名称`、`角色`、`状态`（彩色徽章：ASN 灰 / WRK 绿闪 / CLS 蓝 / CAN 红）、`序号`、`项目`、`会话`（有 role 会话则显示可点的会话号/角色，点击跳转到该会话）、`更新时间`。默认按 `wi_number DESC`；`WI`/`序号`/`状态` 表头可点切换升/降。
  - 行点击 → 打开**详情抽屉**（从右滑出，不离开列表）；行尾 hover 显示快捷按钮（详情 / 取消）。
  - 空状态：`还没有 WorkItem。[+ WorkItem] 或 [+ 批量任务]`。
- **主视图右栏（待办）**分四段，每段带计数、可折叠：
  1. **需要你处理**：`role='user'` 且已到队首的 WI（review 型给【通过】【驳回】，普通型给【完成】【取消】）、`attention IN ('stalled','interrupted','error')` 的 WI（给【重试】【取消】）、"角色会话丢失/工作目录不存在"的修复提示。
  2. **进行中**：所有 `WRK` 的原子 WI + 其 role 会话（点击跳会话）+ 已运行时长。
  3. **等待人工闸口**：`user` 角色 WI 尚未到队首（说明前面还有任务），显示"等待前置任务"。
  4. **排队中**：就绪但未派发（含因调度暂停/并发上限而排队）的 WI。
- **树视图**：缩进递归树（参考 `FileTree.vue` 的懒展开/`Set` 展开态模式，这里是全量数据不需懒加载）；每行：展开箭头、`WI00123`、名称、角色徽章、状态徽章、序号；行尾 hover 快捷动作（详情/取消/重试）；`user` 待办行与停滞行左侧有高亮条。展开状态记 localStorage。迭代产生的同源 WI 用细连线/`↳` 前缀显示。
- **详情抽屉**内容：
  - 头部：`WI00123 · 名称`；状态徽章；`[编辑] [取消 WI] [删除]`（按权限启用/禁用）。
  - 基本字段：角色、序号、项目、创建/开始/完成时间、迭代次数、来源 WI（可点）、尝试次数、`last_error`（若有）。
  - 描述（多行文本；`ASN` 状态可编辑，`WRK` 后只读并提示"任务执行中不可改描述"）。
  - 动作区（按状态渲染）：`user` 待办动作、`重试`（清 `attention`/`state='stopped'` → `ASN`）、`强制完成`/`强制取消`（需二次确认 + notes）。
  - **子任务表**（非原子 WI）：`序号/角色/WI/名称/状态/会话`，可点跳转，可在此直接 `[+ 子任务]`。
  - **Notes 时间线**：作者（`you` / 会话角色 / `scheduler`）+ 时间 + 文本，新在下；用户可追加"评论"（写 note，不改变 WI 状态，供角色会话下次注入时读到）。
  - **迭代历史**：若 `iteration > 0`，链式列出 `WI00xxx → WI00xxx-iter 1 → …`。
- **创建 WI 对话框**（`[+ WorkItem]`），三个来源 Tab：`空白` / `批量` / `从模板`：
  - **空白**：`父 WI`（树选择器 + 搜索；空 = 顶层）、`名称`（≤200）、`描述`（≤2000，右下角计数）、`角色`（自由文本 + 常用值快捷选择 `builder`/`reviewer`/`user`；父已有子任务时以占位提示"该父下已有角色：builder, reviewer"）、`序号`（默认 = 当前兄弟最大序号 + 100）、`评审 WI`（checkbox，仅在有角色时可用）、`项目`（默认继承父/当前项目下拉）。
  - **批量**：多行输入（每行 `名称 | 角色 | 是否 review`），一次性创建同一父下的多个兄弟，序号自动 +100 递增（这是 WBS 的真实用法——一次列出十来个任务）。
  - **从模板**：左侧模板下拉（`GET /api/wbs/templates`，按 id 分组显示 `name`；无效模板标红并在下方列出 `errors` 只读提示），选中后右侧渲染参数表单（`params` 顺序：必填项标 `*`、`default` 预填、`description` 作 helper 文本），底部**结构预览**（缩进树：序号/名称/角色/`[review]`，占位符已替换成当前输入值），以及 `父 WI` / `项目` 选择。必填未填时按钮禁用并提示缺哪个参数。
  - 冲突提示：当父 WI 已有子任务而它自己是 `WRK/CLS/CAN` 时禁止添加（"非原子 WI 不可执行，且已开始执行的任务不可改造"）；父为 `ASN` 则允许，并提示"添加后该 WI 变为非原子，角色与评审标记将被清除"。
  - 成功后关闭对话框、刷新列表，并高亮/滚动到新建的根 WI（模板创建的一次会插入多个 WI，高亮根节点并在待办里显示"新增 N 个 WI"）。
- **模板提示条**：模板目录里存在无效模板时，`[+ WorkItem]` 按钮上带一个小琥珀点，对话框"从模板"Tab 里给出修复提示（"修改 `~/.config/trilobite/wi_template/<id>.yaml`，保存后自动重载"）。
- **评审操作**：
  - 驳回：弹确认框，必填 notes；文案明确"将复制上一评审之后的任务段作为第 N 轮迭代，后续任务序号顺延"。
  - 通过：可附 notes。
  - 通过/驳回后列表与待办即时刷新（本地 + 触发一次拉取）。
- **会话跳转**：待办/详情/表格里的会话链接 → `selectSession(id)` 并 `view='chat'`，与该会话对话（可 steering 正在跑的 WBS 会话）。
- **错误与通知**：顶部横幅（复用 `.sleep-banner` 样式位置）显示：库恢复事件（`db_health.status != 'ok'`）、调度暂停原因（并发上限/磁盘错误/停滞数量）、`SQLITE_FULL` 等致命错误。可关闭，刷新前保持。
- **权限**：`role='user'` 的 WI 与所有动作只对主会话可见（与本项目现有"文件管理器仅主 session"一致）。

### 7.3 状态与刷新

- 前端**轮询**而非 SSE：`GET /api/wbs/state?since=V` 每 3s（与 `loadSessionsRefresher` 同形），版本号变化才拉 `items`/`todo`；调度开关/评审等用户动作后立即拉一次。
- 复用 `state.fsRefreshTick` 之外新增 `state.wbsTick`；`App.vue` 中 WBS 视图打开时才启动轮询（离开即停，避免空转）。

## 八、API 设计

所有端点前缀 `/api/wbs`，受既有 token 中间件保护。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/state?since=<int>` | 轻量状态：`{version, scheduler_enabled, db_health, todo_count, running_count, attention_count, auto_sessions: {running, limit, queued}}`；`version` 未变时前端不拉全量（`auto_sessions` 每次都返回，因为它反映运行中的真实并发） |
| `POST` | `/scheduler` | `{enabled: bool}` 暂停/恢复调度（写 `wbs_meta` + event） |
| `GET` | `/items` | 列表 + 过滤：`name`（包含，不区分大小写）、`status`（可多次）、`is_atomic`、`project_id`、`role`、`parent_wi`（缺省不限）、`limit`/`offset` |
| `GET` | `/tree?project_id=&root_wi=` | 嵌套树（`children` 递归，深度上限 10） |
| `GET` | `/items/{wi}` | 详情：字段 + `children` + `role_sessions` + `notes` + `lineage` |
| `POST` | `/items` | 创建：`{parent_wi?, name, description?, role?, sequence_num?, is_review_wi?, project_id?}` |
| `POST` | `/items/{wi}/children` | 批量创建：`{items: [{name, description?, role, is_review_wi?}]}`（序号自动递增） |
| `POST` | `/items/tree` | 嵌套创建（`WI_create` 工具与"从模板"共用同一 store 方法）：`{parent_wi?, project_id?, items: [<节点，可带 children，深度≤6>]}` → `{created: [WbsItem 摘要…]}` |
| `GET` | `/templates` | 模板列表：`[{id, name, description, params:[{name, required, default, description}], tree_preview, errors: []}]`（`errors` 非空的模板由 UI 标红；每次请求重新扫盘） |
| `POST` | `/templates/{id}/apply` | 实例化：`{values: {…}, parent_wi?, project_id?}` → `{created: [WbsItem…], root_wi}`；缺参/模板非法返回 400 + `detail` 列出缺失项 |
| `PATCH` | `/items/{wi}` | 更新 `name` / `description` / `role`（仅 `ASN` 原子 WI）/ `sequence_num`（仅 `ASN`）/ `project_id` |
| `POST` | `/items/{wi}/close` | 人工完成：`{notes?}` |
| `POST` | `/items/{wi}/cancel` | 取消（级联未终态子孙）：`{notes?}` |
| `POST` | `/items/{wi}/review` | 人工评审：`{passed, notes}` |
| `POST` | `/items/{wi}/retry` | 清 `attention`、role 会话 `stopped→idle`、WI → `ASN` |
| `POST` | `/items/{wi}/comments` | 追加用户 note：`{text}` |
| `DELETE` | `/items/{wi}` | 删除子树（仅当子树内无 `WRK`/`CLS`；否则 409） |
| `GET` | `/todo` | 待办数据：`{need_you: [...], running: [...], gated: [...], queued: [...], issues: [...]}` |
| `GET` | `/events?limit=200&wi=` | 审计/活动流（排障与"最近发生了什么"） |

响应里的 WI 结构（`WbsItem`）：

```jsonc
{
  "wi_number": 423,
  "display": "WI00423",          // 服务端算好，前端不再格式化
  "parent_wi": 412,
  "sequence_num": 300,
  "name": "coding",
  "description": "…",
  "role": "builder",
  "status": "WRK",
  "is_atomic": true,
  "is_review_wi": false,
  "review_result": null,
  "project_id": "…",
  "iteration": 0,
  "iteration_of": 300,
  "attention": null,
  "attempts": 1,
  "last_error": null,
  "create_time": 1794801346.27,
  "start_time": 1794802000.1,
  "complete_time": null,
  "updated_at": 1794802000.1,
  "child_count": 0,
  "sessions": [{"role": "builder", "session_id": "…", "state": "running", "current_wi": 423}],
  "ready": false                 // 服务端算的就绪判定，供 UI 区分"排队中"与"等待前置"
}
```

错误约定沿用现有风格：`HTTPException(4xx, "人类可读的 detail")`；前端 `new Error(err.detail || '…')`。

## 九、前端实现要点

| 文件 | 内容 |
|---|---|
| `components/WbsView.vue` | 容器：顶部栏（项目/调度开关/新建/两个 Tab）、错误横幅、详情抽屉挂载、`wbsTick` 轮询生命周期 |
| `components/wbs/WbsTableView.vue` | 过滤器（chip + 添加面板）+ 总表（列/排序/hover 动作） |
| `components/wbs/WbsTreeView.vue` | 递归树（`Set` 展开态 + localStorage） |
| `components/wbs/WbsTodoPanel.vue` | 四段待办（需你处理/进行中/等待闸口/排队中 + issues） |
| `components/wbs/WbsDetailDrawer.vue` | 详情/编辑/动作/子任务表/notes 时间线/迭代链 |
| `components/wbs/WbsItemDialog.vue` | 新建对话框：`空白` / `批量` / `从模板` 三个 Tab，含父 WI 树选择器与校验 |
| `components/wbs/WbsTemplateForm.vue` | 模板实例化面板：模板下拉（含无效模板的 errors）+ 参数表单（required/default/description）+ 结构预览（占位符已替换） |
| `components/wbs/WbsStatusBadge.vue` | 状态/角色/attention 徽章（统一配色） |
| `App.vue` | `view` 三态切换（chat/files/wbs）；WBS 视图无需 `currentSession`；切换会话时 `view='chat'` |
| `components/SessionSidebar.vue` | 创建栏加 `[WorkItems]`；wbs 会话行徽章（角色 + 当前 WI）；`emit('open-wbs')` |
| `store.ts` | `state.wbs = { version, enabled, dbHealth, items, todo, templates, autoSessions: {running, limit, queued}, loadedAt }`；`loadWbs()` / `loadWbsTemplates()` / `ensureWbsPolling()` / `pauseWbs()` / 创建与模板实例化动作（动作后立即 `loadWbs()`）；`wbsTick` |
| `api.ts` | `wbsRequest<T>()` 通用包装 + §八全部端点的薄函数（含 `getWbsTemplates()` / `applyWbsTemplate(id, values, parentWi?, projectId?)` / `createWbsTree(...)`） |
| `types.ts` | `WbsItem`、`WbsNode`（含 `children`）、`WbsTodo`、`WbsState`、`WbsSessionRef`、`WbsEvent`、`WbsTemplate`、`WbsTemplateParam`；`Session` 增 `wbs_role?`、`wbs_owner_wi?`、`wbs_current_wi?` |

交互细节约定：

- 表格/树的行数少（WBS 通常几十到几百行），不做窗口化；沿用现有 `.table`/`.chip`/`.badge` 样式与 `--bg-*` 变量，Material Symbols 图标（`ms-add`、`ms-close`、`ms-expand`、`ms-description`、`ms-play-arrow`、`ms-pause`）。
- 所有会改数据的按钮在请求期间禁用并显示 spinner，失败 `alert(detail)`。
- 破坏性动作（取消 WI、驳回、删除、暂停调度）都要二次确认；驳回必须填 notes。
- 深色主题沿用现有 CSS 变量，不引入新色板（状态色：ASN=灰、WRK=绿、CLS=蓝、CAN=红、attention=琥珀）。

## 十、失败模式与边界情况清单

| 场景 | 行为 |
|---|---|
| 模型一轮结束但没调用关闭工具 | nudge（≤2 次）→ `attention='stalled'`，该任务列表停止派发，待办里等人处理 |
| 模型调错工具（普通 WI 用评审工具等） | 返回可读错误，模型自行纠正；不计 attempts |
| 同一会话重复调用关闭工具 | 幂等返回 `already closed` |
| 关闭别人的 WI（越权） | 拒绝，返回当前 WI 号提示 |
| 用户在 WBS 会话里闲聊/插话 | 允许（steering 语义）；只要 WI 未关闭，调度器照常按"是否已关闭"推进 |
| 用户中断正在跑的 WBS 会话 | WI 置 `attention='interrupted'`、会话 `state='stopped'`，不自动重派；待办给【重试】【取消】 |
| 用户删除被 WBS 引用的会话 | `409`，提示先处理 WI（避免悬空引用） |
| 删除 owner WI | 级联删除子孙、role 会话行、notes；会话目录保留（历史可读） |
| 项目 working_dir 被删/改名 | 该项目 WI 暂停派发 + 待办 issues 提示 |
| 全局并发上限 `max_auto_sessions`（默认 4）触及 | 调度器本轮不派发（WI 保持 `ASN`，下一 tick 重试），UI 顶栏显示 `自动会话 4/4` 且待办里标"因并发上限排队" |
| `task` 一次请求的 subagent 数超过剩余配额 | 前几个立刻跑，其余排在 `acquire()` 上（`queued` 状态），随配额释放依次启动 |
| 手工会话很多、同时又在跑自动会话 | 手工会话不计入配额、永不被阻塞；配额只约束 subagent 与 WBS 会话 |
| 配额在派发与 run 之间泄漏（异常/中断/停止） | `run()` 的 `finally` 统一归还；`run_once` 在派发抛异常时自己归还；`release()` 前清持有标记，重复释放无效 |
| 运行中改 `max_auto_sessions` | 不热生效（启动时读取）；重启后按新值，进行中的 run 不受影响 |
| 磁盘满 / 库写入失败 | 事务回滚 → 暂停调度 + 顶部横幅；恢复后用户手动开启调度 |
| 断电后重启 | 启动自检（§3.5）→ reconcile（§六.7）→ 调度恢复原状；调度开关状态按库中值恢复 |
| 时间/时钟倒退 | 无关（WBS 不依赖墙钟，只有展示用的时间戳） |
| WI 数量很大（>5000） | 列表分页 + 索引；树视图默认只展开到第 2 层 |
| 从未用过的用户 | `wbs.db` 首次启动时建空库、`scheduler_enabled=0`（不会自动跑） |
| 模板 YAML 语法错 / 校验不过 | 该模板在列举结果里带 `errors`（UI 标红、工具返回错误），其余模板照常可用；不影响库 |
| 模板缺必填参数 / 多传参数 | 工具与 `apply` 接口都返回 400 + 缺失/可用参数清单，UI 高亮缺的表单项 |
| 参数值过长（替换后 `name` > 200 或 `description` > 2000） | 在渲染后校验，报错指出是哪个参数导致的（不静默截断） |
| 参数值里含 `{{ … }}` | 单趟替换，不会被二次展开（避免注入其它占位符） |
| 模板实例化中途失败（深度/节点数/父 WI 已 WRK） | 整个 `create_tree` 在一个事务里，全建或全不建，库里不会留半棵树 |
| 模板文件被删除/改名 | 已创建的 WI 不受影响；下次列举不再出现该 id（`apply` 用旧 id 返回 404 并列出可用 id） |
| 手工会话被要求建 WI 但缺参数 | 工具返回缺失清单，`WBS_TOOLS_PROMPT` 要求模型先问用户再重试，不许猜 |

## 十一、实施计划

分四步落地，每步可独立验证（不要一次全推）：

**M1：库与领域层（无 UI、无调度）**

- `wbs_db.py`（PRAGMA/迁移/自检/备份/恢复阶梯/事务上下文）+ `jsonio.write_json_atomic` 替换。
- `wbs_store.py`：建/改/删 WI、`create_tree`（嵌套 spec → 整树单事务、序号自动编号）、`close/cancel/review`（含迭代复制）、`inspect`、`ready_items`、`todo`、filters、版本号。
- `wi_templates.py`：目录发现 + YAML 解析 + 校验 + `{{ param }}` 渲染 + `instantiate()`；空目录写 `example.yaml`。
- 单测：迭代复制（草稿例子逐条断言）、序号自动编号与显式序号混排、顺序/并行就绪判定、终态不可回退、不变量 §3.4、模板（合法/非法/缺参/替换后超长/深度与节点数上限/单趟替换）、断电模拟（`kill -9` 循环写 + 重启 `quick_check` 全 ok、备份轮转、损坏注入后恢复）。

**M2：会话与调度器（无 UI）**

- `wbs_session`（auto session 创建/恢复）、`WbsAgentPermission` + `PrimaryPermission.extra_tool_defs`、`extra_tool_defs` 通用机制、WBS 提示词（含 `WBS_TOOLS_PROMPT`）、六个虚拟工具定义 + Agent 分支 + `wi_closed` 终止语义。
- `WorkItemScheduler`：tick、dispatch、reconcile、nudge/stall、暂停开关、全局配额（`try_acquire` 不阻塞）。
- `concurrency.py` 的 `AutoSessionLimiter` 可以**先单独落地**（它只涉及 subagent + 一个配置项），先跑通"一次 `task` 请求 6 个 subagent、上限 4 时排队"再叠 WBS。
- 集成测试（假 LLM 客户端）：串行推进、同序号异角色并行、`user` 闸口阻塞、评审驳回生成迭代并继续跑到完、漏调关闭工具触发 nudge→stall→重试；主会话用 `WI_template_list`→`WI_template_apply` 建树后调度器能接着跑；WBS 会话拿不到创建类工具、主会话拿不到关闭类工具（广告集断言）。

**M3：REST + 前端**

- `server.py` 路由（含 `/templates`、`/items/tree`）+ startup/shutdown 装配 + `/interrupt` 的 WBS 分支 + 删除会话的 409。
- `WbsView` 全套组件（含 `WbsTemplateForm`）、store/api/types、sidebar 入口与徽章、`App.vue` 三态视图。
- 手动走查：手写创建树 → 从模板创建（改 YAML 热加载、缺参报错、非法模板标红）→ 开调度 → 停在 user 闸口 → 通过/驳回 → 迭代 → 取消/重试 → 暂停/恢复 → 断电重启（`kill -9` 后重启 server，确认状态与备份正常）。

**M4：文档与收尾**

- 提炼 `doc/product/wbs.md`（按产品文档风格：最终事实，不写变更过程），在 `doc/product/README`/`AGENTS.md` 的模块清单里补 `wbs_*.py` 与前端组件说明。
- `pyproject.toml` 第三位版本号 +1（相对最新 master）。
- 清理 `doc/draft_wbs.md`（实现完成后草稿删除，其内容由 `doc/product/wbs.md` 承载）。

## 十二、与草稿（`doc/draft_wbs.md`）的差异

| 草稿 | 本设计 | 原因 |
|---|---|---|
| `role_to_session` 是每个 WI 上的 dict | 规范化成 `wi_role_sessions(owner_wi, role)` 表，映射挂在 owner 上 | 多值关系 + 带状态机（idle/assigned/running/stalled）；并明确"跨 owner 不复用" |
| `tasks: List[wi_number]` | 由 `parent_wi` 反向索引出（`idx_wi_tree`） | 单一事实源，避免双写不一致 |
| 迭代次数靠正则从名字解析 | `iteration` / `iteration_of` 列 | 名字是可改的展示字段；次数与来源要可查、可排序 |
| 没有"卡住"的表达 | `attention` + `attempts` + `last_error` | 模型漏调关闭工具、run 出错、用户中断都必须落一个能恢复能展示的中间态 |
| `notes: str`（append） | `wi_notes` 行表（作者 + 时间 + 类型） | 需要区分"谁写的、什么时候、因为什么"，且不可变 |
| 状态只有 ASN/WRK/CAN/CLS | 保持四态 + 补充非原子 WI 的推导规则、祖先激活与收敛 | 四态不足以描述"非原子 WI 何时算完成"，用推导规则补齐（不新增状态值） |
| 待办面板未定义内容 | 定义为四段（需你处理/进行中/等待闸口/排队中 + issues） | 交互要可实施 |
| 「其他必要信息（TODO，需要设计）」 | §六.3 给出提示词骨架，§六.4 给出注入模板 | 补全草稿留白 |
| 未提持久化 | 单 SQLite 库 + WAL + FULL + 自检/备份/恢复阶梯 + JSON 原子写 | 抗断电是本设计的硬要求 |
| 未提 WI 模板 | `~/.config/trilobite/wi_template/` 的 YAML 模板 + 参数占位符 + 六个虚拟工具（主会话可建、WBS 会话只可关） | 让"常用分解"可复用，也让人与 agent 一起按流程建树 |
| 未提并发上限 | 全局配置项 `max_auto_sessions`（默认 4），只约束自动创建的会话（subagent / WBS 会话），手工会话不受限；调度器非阻塞预留配额 | 自动会话会被程序批量拉起，必须有闸门防止一次性打爆上游 |
