# WBS（Work Breakdown Structure）实施设计

> 状态：**设计稿，未实现**。本文是 `doc/draft_wbs.md` 的完整化设计，覆盖**数据语义、SQLite 数据库设计与抗断电方案、WI 模板与插入顺序、系统架构、Agent 集成（含单一 `wbs` 工具设计）、交互设计、API、典型用例、实施计划**。实现完成后应据此提炼产品文档 `doc/product/wbs.md`。

## 一、目标与非目标

### 目标

用典型项目管理上的 **Work Breakdown Structure（WBS）** 组织工作，并让 agent 自动按结构执行：

1. **递归工作分解**：一颗 WI 树，非原子 WI 只承载分解，原子 WI 才是可执行单元。
2. **多角色协作**：同一批任务由不同 `role` 的自动会话承担（builder / reviewer / …），`user` 是保留角色（人工节点）。
3. **自动调度**：调度器按 `sequence_num` 分档推进；同一档内按 `lane`（并行通道，缺省等于 `role`）分通道——不同 lane 同时运行，同 lane 串行。完成一个原子 WI 的会话保持存活，接着执行同 owner 同 lane 的下一个 WI。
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
| lane | 并行通道，原子 WI 的可选字段，缺省等于 `role`。同 owner 同 lane = 同一个会话 = 串行；同一序号组内不同 lane = 并行（§2.3） |
| 项目（project） | `projects.json` 里的轻量分组（`id`/`name`/`working_dir`）。WI 的 `project_id` 指向它，决定 WBS 会话在哪干活（§2.8） |
| auto session / WBS 会话 | 由 WBS 调度器创建、用于承担某 `(owner, lane)` 工作的会话，`kind = "wbs"` |
| 评审 WI | `is_review_wi = true` 的原子 WI，用 `wbs review` 关闭（带 `passed`），通过/驳回两种结果 |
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
  - 因此**向非原子父追加子 WI 时父状态自动重算**：CLS 的分解节点被追加任务后，`complete_time` 清空、状态回到 `ASN`（或 `WRK`，若新子里有已在跑的），并写一条 `kind='system'` 的 note（"追加 N 个任务，分解节点重新打开"）。这不算"终态回退"——回的只是**分解节点**的派生状态，子 WI 的完成历史一字不动；**原子 WI 的 `CLS`/`CAN` 仍然不可回退**。`CAN` 的父不接受追加（取消是明确决定，要重做请新建父 WI）。
- 已有子 WI 的 WI 被清空 `role`、`is_review_wi`（加第一个子任务时）；已有子 WI 的 WI 不允许再被当作任务派发。
- 原子 WI 的 `role` **缺省是 `user`**：创建时（工具、REST、UI）没给角色的叶子一律落成人工任务，不会出现无主可执行项；`update` 把角色清空则报错并提示用 `user`。
- **禁止把正在当原子任务执行的 WI 变成非原子 WI**：父 WI 无子且状态为 `WRK` 时拒绝追加子 WI（它此刻正被某个 lane 会话执行，改性质会让"谁在完成谁"说不清）；父无子且为 `ASN` 则允许（转成分解节点）。

### 2.2 顺序与并行

在同一个任务列表内，`sequence_num` 分**档**（串行），同一档内的 `lane` 分**通道**（并行）：

1. `sequence_num` 小的先执行：序号为 `S` 的档必须等所有 `sequence_num < S` 的兄弟都进入终态。
2. 同一 `sequence_num` 的 WI 属于**同一个并行档**：档内**不同 `lane`** 的 WI 同时运行（各自用各自的 lane 会话）——这是唯一的并行来源。
3. 同一档内**同一 `lane`** 的多个 WI 按 `wi_number` 升序依次执行（一个 lane 会话同一时刻只跑一个 run）。
4. `role = user` 的 WI 永远不派发：它进待办，并使其所在档在人工处理前不算完成（因此阻塞序号更大的档），人工闸口就是这样卡住流程的。同档其它 lane 不受它阻塞——要"人先看一眼再放行"，就把闸口单独放一个更小的序号（§十一 用例）。
5. 递归：判定一个叶子 WI 是否就绪，还要对它的**每一层祖先**重复规则 1/3。

所以"三个功能同时做"= 三项同 `sequence_num`、各自的 `lane`（`{seq:700, lane:"aaa"}` / `{seq:700, lane:"bbb"}` / `{seq:700, lane:"ccc"}`）；三项都不写 `lane` 时都等于 `builder`，落进同一个会话串行执行。

并行是**意图**，实际同时跑几个还受全局并发上限 `max_auto_sessions`（§六.9）约束：配额不够时同一档的多个 lane 按 `(sequence_num, wi_number)` 排队，配额一释放就补上（不会卡住整档）。

### 2.3 lane 与 session 归属

- 映射挂在 **owner WI** 上：`(owner_wi, lane) -> session_id`。同 owner 同 lane 的所有 WI（跨任意 `sequence_num`）复用同一个会话——所以一个 lane 天然串行。
- `lane` **缺省等于 `role`**：不写 lane 时就是"一个 owner 一个 role 一个会话"，与"角色会话"的直觉一致（评审者接着上一轮的上下文继续评审）。
- **同 lane 必须同 role**：lane 只在 role 内部切并行通道，不改变执行角色（`create`/`update` 写库前校验，冲突报错）。因此 `(owner, lane)` 实际等价于 `(owner, role, lane)`。
- **跨 owner 不复用**：不同 WI 的 `builder` 是两个独立会话。这条保证了不同任务分支的上下文隔离（评审者不会看到无关分支的内容）。
- 想并行 → 同 `sequence_num` + 不同 `lane`（§2.2）；想串行 → 不同 `sequence_num`，或同 lane。
- lane 名字只是标识（`aaa`/`bbb`/`1`/`2` 都行，≤32 字符、不可含空白），不进提示词、不影响工具集。**lane 是 agent/调度层的概念，不是用户的字段**：`wbs get`/`list` 对它可见（agent 需要判断哪几项会同时跑），前端界面不呈现、不可编辑，用户的表达方式是"这几项同时做"，由 agent 翻译成同序号 + 各自 lane。
- 会话在**第一次需要时**创建（lazy）；owner 下所有原子 WI 都终态后，会话保留（便于回看），调度器不再往它派活。
- 会话被删 / 目录丢失时的处理见 §六.7。

### 2.4 评审与迭代

评审 WI 由 `wbs review`（带 `passed`）关闭：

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

- 迭代 WI 的 `role`/`lane` 不变（拷贝保留这两个字段），因此**回到同一个 lane 会话执行**——评审会话天然带着上一轮的上下文与评审意见，`wbs get` 也能读到原 WI 的 notes。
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
- **并行通道**：节点可显式写 `lane`；不写则等于该节点的 `role`。同 `sequence_num` 且不同 `lane` 的兄弟会并行运行（例：模板里把三个 `lane: aaa/bbb/ccc` 的子节点都写成 `sequence_num: 700`）。lane 与 role 冲突按 §2.3 在实例化时整体校验失败。
- **项目**：只有**顶层**节点有意义——`template.apply` 的 `project` 参数（§2.8）决定整棵树归属；模板内的 `project` 字段不参与替换、也不被读取（避免模板与调用点各说一套）。
- **校验**（加载时逐条做，模板有错不影响其它模板）：`name` ≤200、`description` ≤2000；参数名唯一且非空、`required` 与 `default` 不矛盾；占位符引用的参数必须已声明；**有 `children` 的节点不得写 `role`/`is_review_wi`**（非原子 WI 不可执行）；`is_review_wi` 只出现在叶子；节点数 ≤ 200、深度 ≤ 6。校验失败的模板仍然出现在列举结果里（带 `errors`），UI 标红，工具返回错误提示让用户去改 YAML。
- **实例化落库与手写创建同一条路径**：模板渲染成节点 spec 列表，交给 `store.create_tree(specs, parent_wi, project_id)`，**一个事务**建整棵树（要么全建、要么全不建），叶子 `status = ASN`；`project_id` 缺省沿用入参（可为空；挂到已有父下时由父决定，§2.8）。
- **实例化时机**：调度器运行中也可以应用模板，新 `ASN` 的 WI 下一个 tick 就被派发（受顺序约束）。
- **模板不是数据**：模板本身不入库、不参与调度，只是"创建 WI 的脚本"；改名/删除模板不影响已创建的 WI。

### 2.7 追加与插入（控制顺序）

创建 WI 时"放在父 WI 的什么位置"是一等参数，工具、REST、UI 共用同一套语义（`store.create_tree(..., place=...)`）：

| `place` | 含义 | 序号计算 |
|---|---|---|
| `end`（缺省） | 追加到父的任务列表**末尾** | 从 `max(兄弟 sequence_num) + 100` 起，按入参顺序每项 +100 |
| `before_wi` | 插在某个兄弟**之前** | 在该兄弟与其前一个序号组之间开缝 |
| `after_wi` | 插在某个兄弟**之后** | 在该兄弟组与其后一个序号组之间开缝 |
| 显式 `sequence_num` | 逐项给序号 | 原样使用。同序号 = 同一并行档，档内**不同 `lane`** 才真并行（同 lane 仍串行），由创建者声明意图 |

- **开缝与重排**：缝隙不足（新序号会与相邻组撞车或差 < 1）时，在同一事务里**按组重排**父任务列表——把父的兄弟按 `(sequence_num, wi_number)` 分组（同序号的算一组，判定并列关系时保持并列），从 100 起以 100 为步长重新编号，然后再插入。重排只改 `sequence_num`，不动状态/历史/会话；因为判定只看"比它小的序号组是否全终态"，重排不改变任何已发生事实。
- **插入的点必须与插入的项同父**：`before_wi`/`after_wi` 必须是 `parent_wi` 的直接子；跨父移动不在创建路径上做（见下）。
- **移动既有 WI（改顺序）**：`PATCH`（REST）/ `wbs update` 可改 `seq`（`ASN` 才允许）或把某个 `ASN` 子树整体挂到另一个合法父下（`move_to` + `place`）；同样触发按组重排。`WRK`/终态的 WI 不可移动（正在跑的东西不挪）。
- **默认先经人确认**：调度器默认在跑，建树等于开工。所以建树时第一个子 WI 默认是一个 `role:"user"` 的闸口，命名 `confirm workitems`，description 写清这一步要做什么；它的序号最小，因此在人点【完成】之前后面的任务全部不可派发（§六.9 的顺序判定 + §十一 用例）。用户明说不用确认，或往已确认的树里追加时才省掉它。
- **`dry_run`**：创建/移动都支持 `dry_run=true`，只返回"将会创建/将会重排成什么样（含计算出的 `sequence_num`）"而不写库，供 agent 与用户先确认顺序。

### 2.8 项目归属

WI 树与"项目"的关系是**归属**而不是标签：一棵树整棵落在同一个项目下（项目的 `id`/`name`/`working_dir` 来自 `src/trilobite/projects.py` 的 `projects.json`）。

| 规则 | 说明 |
|---|---|
| 子树一致 | 子 WI 的 `project_id` 恒等于父的；`create_tree` 挂到已有父下时忽略/校验 `project` 入参，不一致直接报错 |
| 只有顶层能选 | `wbs create` / `template.apply` / `POST /items/tree` 的 `project` 参数只在**顶层创建**（无 `parent`）时生效；缺省 = 调用方所在项目（工具取会话 `session.json` 的 `project_id`，UI 取视图的项目过滤器），调用方也无项目时才是 `project_id = NULL` |
| 标识形式 | 完整 id（32 位 hex）、**唯一前缀**（≥4 字符）、或**项目名**（精确匹配、不区分大小写）。歧义/未知 → 报错并列出可用项目（`wbs project.list` 同一份数据） |
| 改项目 | 只能改顶层（`update`/`PATCH` 带 `project`，`ASN` 才允许），整棵子树级联更新 `project_id`（单事务）。把子树 `move_to` 到别的父下则跟随新父的项目，不能单独指定 |
| 项目被删 | `project_id` 成为悬挂引用 → reconcile 清成 `NULL` + 写 note（§六.7），会话按"无项目"的回退工作目录继续，不会因为分组被删而停摆 |
| 工作目录 | 见 §六.1：项目 `working_dir` 优先，否则用顶层 WI 记下的 `work_dir`（创建时取自调用会话） |
| 界面 | UI 顶部项目下拉、新建对话框的项目选择、`wbs list` 的 `project` 过滤都接受名字或 id，显示统一为项目名 |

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
  lane          TEXT,                          -- 并行通道；NULL = 用 role（§2.3）
  status        TEXT    NOT NULL DEFAULT 'ASN'
                CHECK (status IN ('ASN','WRK','CAN','CLS')),
  is_review_wi  INTEGER NOT NULL DEFAULT 0 CHECK (is_review_wi IN (0,1)),
  review_result TEXT    CHECK (review_result IN ('passed','rejected')),
  project_id    TEXT,                          -- 对应 projects.json 的 project id（子树内一致，§2.8）
  work_dir      TEXT,                          -- 仅顶层 WI：无项目时 WBS 会话的工作目录（§六.1）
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

-- lane -> session 映射（挂在 owner WI 上；一个 lane 恒对应一个 role）
CREATE TABLE wi_lane_sessions (
  owner_wi   INTEGER NOT NULL,             -- 0 = 顶层任务列表（没有 owner WI，故无外键；删子树时显式清理）
  lane       TEXT    NOT NULL,
  role       TEXT    NOT NULL,
  session_id TEXT    NOT NULL,
  state      TEXT    NOT NULL DEFAULT 'idle'
             CHECK (state IN ('idle','assigned','running','stalled','stopped')),
  current_wi INTEGER REFERENCES work_items(wi_number) ON DELETE SET NULL,
  nudges     INTEGER NOT NULL DEFAULT 0,
  created_at REAL    NOT NULL,
  updated_at REAL    NOT NULL,
  PRIMARY KEY (owner_wi, lane)
);
CREATE INDEX idx_wls_session ON wi_lane_sessions(session_id);
CREATE INDEX idx_wls_current ON wi_lane_sessions(current_wi);

-- 运行时开关（schema 版本用 PRAGMA user_version，这里放业务开关）
CREATE TABLE wbs_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- 初始行：('scheduler_enabled','1'), ('version_counter','0')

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
- `role_to_session` 落地为独立表（草稿把它写作 WI 上的 dict）——它是多值关系且带状态机（idle/running），单表更利于调度器查询与恢复。键是 `(owner_wi, lane)`，行内冗余 `role` 供派发直接用，并保证"一个 lane 只跑一种角色"。
- `notes` 落地为 append-only 表：草稿要求"append 到 notes 字段"，行化后天然不可变、可显示作者与时间；API/UI 上仍以"notes 列表"呈现。
- `attention` + `attempts` + `last_error` 是新增的必要字段：模型漏调关闭工具、run 报错、用户中断都需要落一个可恢复、可展示的"为啥卡住"。
- `review_result` 让"评审通过/驳回"成为可查询事实（草稿的 passed 只出现在返回值里）。
- `wbs_events` 用 `DELETE FROM wbs_events WHERE id <= (SELECT MAX(id) - 5000 FROM wbs_events)` 在每个 tick 起点裁剪（极少写，开销可忽略）。
- 若 SQLite ≥ 3.37 可用 `STRICT` 表（Python 3.11+ 自带 3.37+，但保守起见不强制，仍按上述类型声明）。

### 3.4 不变量（store 层强制 + 单测覆盖）

1. `parent_wi` 不可变；`role IS NULL` ⇔ 存在子 WI（加第一个子时清空 `role`/`is_review_wi`；删除最后一个子时也不会自动恢复）。
2. 原子 WI 必须有非空 `role`；`is_review_wi = 1` 只对原子 WI 有意义（非原子 WI 上恒为 0）。
3. `review_result` 只在 `is_review_wi = 1` 且 `status = 'CLS'` 时非空。
4. `WRK` 的原子 WI 必须有一个 `wi_lane_sessions.current_wi = wi_number` 且 `state IN ('running','stalled')` 的行（派发与状态写入在同一事务）。
5. 终态（`CLS`/`CAN`）的 WI 不再被派发；已终态 WI 的 `role` 不可改。
6. 同一 `(owner_wi, lane)` 的行数 ≤ 1（主键保证）；对同一 lane 会话，同一时刻至多一个 `current_wi` 处于 `WRK`。
7. 同 `(parent_wi, COALESCE(lane, role))` 下的所有原子 WI 的 `role` 相同；非原子 WI 的 `lane` 恒为 `NULL`（加第一个子任务时与 `role` 一起清空）。
8. 子 WI 的 `project_id` 恒等于父的（顶层可 `NULL`，`project_id` 指向的项目必须存在于 `projects.json`）。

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
        · 扫 sessions/*/session.json，凡带 wbs_role 的会话按 (wbs_owner_wi, wbs_lane ?? wbs_role)
          重建 wi_lane_sessions 行（session 本身完好，工作不丢）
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

WBS 库之外只有两类事实：`sessions/<id>/session.json`（本会话属于哪个 lane/role/owner）与 session 目录本身。二者的写入顺序固定为**先库后文件**、且都是幂等操作，因此崩溃只会留下可修复的中间态（§六.7 reconcile 规则表）：

- 派发时：事务提交（`wi_lane_sessions.state='assigned'`）→ 确保会话目录与 `session.json` 存在（幂等）→ `agent.start()` → 第二个事务置 `state='running'`。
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
│   ├─ nudge / stall 策略                        │    · 虚拟工具 wbs（子命令）由 Agent 执行    │
│   └─ 观察 run 结束（broker.is_running）        └─ 普通会话 / subagent（手工会话不限并发）     │
│                                                                                             │
│  AutoSessionLimiter（concurrency.py，全局一份）：try_acquire / acquire / release              │
│   ← 调度器派发前 try_acquire（不阻塞）；subagent 与 WBS 会话的 run 在结束时 release           │
└───────────────┬──────────────────────────────▲──────────────────────────────────────────────┘
                │ 读写（同步、单连接、事务）     │ 工具调用（wbs: get/list/create/complete/review…）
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
| `src/trilobite/wbs_store.py` | 领域层：`create_tree(specs, parent_wi, place, project_id, dry_run)`（整树单事务，模板/`wbs create`/UI 共用，含序号计算与按组重排）、`update_item`（名字/描述/角色/序号/lane/项目/换父）、`list_items`、`close_item`、`cancel_item`、`review_item`（含迭代复制）、`inspect_item`、`dispatch_item`（WRK 迁移 + attempts/nudges）、`resolve_project()`（id/前缀/名字 → project，供创建与过滤复用）、`lane_session_*`、`ready_items()`（就绪判定 SQL）、`todo()`、`filters` 查询、`bump_version()`（供前端轮询） |
| `src/trilobite/wi_templates.py` | 模板发现与渲染：`get_template_dir()`、`discover_templates()`（扫 `*.yaml`/`*.yml`，热加载）、`parse_template()`（YAML → 树 spec + 校验错误）、`render(item, values)`（`{{ param }}` 单趟替换 + 缺参校验）、`instantiate(id, values, parent_wi, project_id)`（调 `store.create_tree`）、空目录写 `example.yaml` |
| `src/trilobite/wbs_scheduler.py` | `WorkItemScheduler`：`start()/shutdown()`、`_tick()`（1s）、`dispatch_ready()`、`reconcile()`、`create_lane_session()`、`compose_task_prompt()`、nudge/stall 策略、`on_wi_closed()`（工具回调后的补动作：置会话 idle、触发下一次 tick） |
| `src/trilobite/wbs_session.py`（可选，也可并入 scheduler） | 自动会话的创建/恢复：写 `session.json`（含 `wbs_*` 字段）、构造 `Agent`、注册进 `agents` |
| `src/trilobite/tool_call.py` | 新增**一个**虚拟工具定义 `WBS_TOOL_DEF`（`{cmd, args}` 松散 schema；具体参数校验在 `wbs_tools.py`） |
| `src/trilobite/wbs_tools.py` | `wbs` 工具的洋葱层：子命令 registry（名字、一句话摘要、可见的会话种类、参数归一化、handler）+ `help` 渲染（本会话可用命令 / 单命令用法+例子）+ 别名与 `WI00123`/`423` 归一化 + 统一错误文案（`unknown command/argument`、越权、缺参都给 usage） |
| `src/trilobite/permission.py` | `WbsAgentPermission`（文件类工具 + `task` + `WBS_TOOL_DEF`；`exposes_sleep = False`）；`AgentPermission.extra_tool_defs` 通用机制；`PrimaryPermission.extra_tool_defs = (WBS_TOOL_DEF,)`（工具同款，差异在子命令可见性） |
| `src/trilobite/prompts.py` | `WBS_SESSION_PROMPT`（系统提示词追加段）、`WBS_TASK_TEMPLATE`（任务注入）、`WBS_REVIEW_FEEDBACK_TEMPLATE`（驳回意见注入）、`WBS_TOOLS_PROMPT`（主会话的模板/创建工具用法段） |
| `src/trilobite/agent.py` | `wbs_role` / `wbs_owner_wi` / `wbs_service` 参数（`wbs_service` 注入**所有** server 会话，`wbs` 工具据此可用）；`limiter` 参数（§六.9）+ `is_auto_session` + run 起始 acquire / `finally` release；`kind` 增加 `'wbs'`；提示词追加（主会话追加 `WBS_TOOLS_PROMPT`）；`extra_tool_defs` 广告；**单个** `tool_name == "wbs"` 路由分支 → `wbs_tools.dispatch()` + `wi_closed` 终止语义；`snapshot` 增加 wbs 与并发字段 |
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
    if self.limiter.waiting:      # 有 run 在排队等配额（父会话等 subagent）→ 让路，不派新活
        return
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
owner, role, lane = item.parent_wi, item.role, item.lane or item.role
row = self.store.get_lane_session(owner, lane)
session_id = row.session_id if row else None

# 1) 事务：占位 + 状态迁移（durable 之后才开始真正跑）
with self.store.transaction() as tx:
    tx.set_wi_working(item.wi_number)          # ASN→WRK, start_time, attempts+1, 祖先激活
    row = tx.ensure_lane_session(owner, lane, role, state='assigned', current_wi=item.wi_number)
    tx.write_note(item.wi_number, author='scheduler', kind='start', text=…)
    tx.bump_version()

# 2) 会话就绪（幂等；新会话 = 新 session 目录 + session.json + Agent + agents[session_id]）
agent = await self.ensure_agent(row.session_id, owner, lane, role, item.project_id)

# 3) 注入任务（普通用户消息）；配额已由调用方预留
prompt = self.compose_task_prompt(item, agent)
await agent.start(prompt)                      # 内部 set_running(True) + create_task(run)

# 4) 事务：确认已开跑
with self.store.transaction() as tx:
    tx.set_lane_session_state(owner, lane, 'running', current_wi=item.wi_number)
    tx.bump_version()
```

注意：

- `agent.start()` 之前必须确认 `not agent.is_running()`（`_get_or_create_agent` 出来的 Agent 若正在跑，说明上一条任务未收尾，改为 nudge 而不是新的 start）。
- 事务内不做 `await`（DB 是同步调用；`agent.start()` 等异步动作一律在事务外）。
- 一次 tick 内多个 WI 的派发互相独立，逐个 await（不是 gather）；可同时派发多少由全局配额决定（§六.9）。
- **派发口径**：每个 `(parent_wi, lane)` 同时只跑一个 run——`ready_items()` 对同 lane 只返回 `wi_number` 最小的那个可派发项，所以并行只发生在 lane 之间，跨 lane 的派发顺序不影响正确性。
- 配额是"预留 → run 结束时释放"的所有权转移：`try_acquire()` 成功后的那个 run 一定会在 `finally` 里 `release()`，路径上不会泄漏（派发抛异常时由 `run_once` 还回去）。

## 五、事务与并发规则

1. **单写者**：只有 server 进程写库；CLI 不打开库（若非要用，只读 `file:wbs.db?mode=ro`）。
2. **单连接**：`sqlite3.Connection` 在事件循环线程内使用，所有写操作串行，用 `threading.Lock` 之外再加 `asyncio.Lock` 兜住"读-改-写"跨 await 的窗口。
3. **事务边界**：一个用户动作 = 一个事务；一个调度决策 = 至多两个事务（占位、确认开跑）。绝不"跨 await 持有事务"。
4. **粗粒度**：宁可让一次事务多写几行（WI 状态 + lane 会话状态 + note + event + version），也不要分多次提交——断电时的中间态越少越好。
5. **读**：HTTP GET 全部读同一连接（WAL 模式下读写不打架），小表 + 索引，单次查询亚毫秒级。
6. **版本号**：任何写事务都给 `wbs_meta.version_counter` 自增，前端轮询 `GET /api/wbs/state?since=N` 时只在版本变化时拉全量（省一次全表拉取）。
7. **跑多少个**：与"写"无关的第二类并发——同时运行的自动会话 run 数由 `max_auto_sessions` 全局闸门控制（§六.9），调度器只做非阻塞预留，绝不阻塞在配额上。

## 六、Agent 集成

### 六.1 会话种类与 `session.json` 字段

auto session 就是一个普通会话目录（`sessions/<uuid32>/`），`session.json` 追加字段：

```json
{
  "name": "WI00431 实现功能aaa · builder",
  "working_dir": "/home/leo/dev/site",
  "titled": true,
  "created_at": 1794801346.27,
  "wbs_role": "builder",
  "wbs_lane": "aaa",
  "wbs_owner_wi": 412,
  "project_id": "…"
}
```

- `wbs_role` 存在即 `kind = "wbs"`（`Agent.kind` 的第三态：`main | subagent | wbs`）。
- `titled: true` + 名称直接给定，跳过 `_maybe_auto_title`（否则标题会变成 `<WI_scheduler>` 的前 50 字）。
- `wbs_lane` 记录会话所属通道（缺省等于 `wbs_role`）。`session.json` 是库之外唯一的归属事实，降级重建靠它恢复映射（§3.5）。
- `wbs_current_wi` **不写进 session.json**（易与库冲突）：当前任务以 `wi_lane_sessions.current_wi` 为唯一事实源，运行时经 `Agent` 暴露给前端。
- **工作目录与项目归属**（按优先级，`ensure_agent` 里算一次）：
  1. owner 树的 `project_id` 指向的项目存在 → 用项目 `working_dir`，会话 `project_id` 也归到该项目，sidebar 里自然归位；
  2. 无项目 → 用根 WI 上记的 `work_dir`（顶层 WI 创建时写入调用会话的 `working_dir`）；
  3. 两者都没有 / 目录已不存在 → 不派发，置 `attention='error'` + note，待办里提示（§六.7）。

### 六.2 权限

```python
class WbsAgentPermission(AgentPermission):
    tool_names = ALL_TOOL_NAMES                       # read/glob/grep/edit/write/bash/TodoList/skill
    advertised_tool_names = ALL_TOOL_NAMES
    extra_tool_defs = (WBS_TOOL_DEF,)                  # 唯一 WI 入口；子命令的可见范围见 §六.5
    exposes_task = True; exposes_sleep = False          # 可派生 subagent；不可挂起（没有自主时间）
    block_message = "Error: {tool} tool is not available to a WBS session."
```

WBS 会话的 `task` 派生与主会话完全一致：子 agent 固定用 `ExploreSubagentPermission` / `GeneralSubagentPermission`（无 `task`、无 WI 工具），`depth` 校验照旧生效（WBS 会话 depth=0 → 子 agent depth=1 → 不可能三层）。子 agent 的 `parent_session` 指向 WBS 会话，sidebar 里自然是它的子节点，删除会话时按既有规则级联删除。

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

`PrimaryPermission` 增加 `extra_tool_defs = (WBS_TOOL_DEF,)`——**两个权限广告同一个工具**，差别只在 `wbs` 的 `help` 与命令可见性（§六.5）；两个 subagent 权限**不**广告 `wbs`（subagent 更不该造任务、也不该看到 WBS 结构）。

### 六.3 提示词

`Agent.__init__` 的 role_prompt 选择处多一个分支（与 subagent 完全同构）：

```python
if self._subagent_type: role_prompt = subagent_system_prompt(...)
elif self._wbs_role:    role_prompt = SYSTEM_PROMPT + "\n\n" + wbs_system_prompt(self._wbs_role)
else:                   role_prompt = SYSTEM_PROMPT + "\n\n" + WBS_TOOLS_PROMPT   # 主会话
```

`prompts.py` 新增 `WBS_SESSION_PROMPT`（所有 WBS 会话共用）+ `WBS_ROLE_PROMPTS`（可选的角色补充，如 builder/reviewer 的默认职责）+ `wbs_system_prompt(role)` + `WBS_TOOLS_PROMPT`（主会话的创建类工具用法）。

`WBS_TOOLS_PROMPT`（主会话）要点——**刻意短**：只讲"有这个工具 + 怎么自学 + 几条纪律"，参数细节全部留给 `wbs help`，不在系统提示词里重复一遍。

- WBS 是什么、WI 树/角色/序号/评审的极简说明（两三句，够用即可）。
- **唯一入口**：所有 WI 操作都走 `wbs` 工具。**先用 `{cmd:"help"}` 看本会话可用的子命令**，再用 `{cmd:"help", args:{cmd:"<cmd>"}}` 看某个子命令的参数与例子；不确定就查 help，不要凭记忆猜参数名（工具会报 `unknown argument` 并给出用法）。
- **什么时候用**：用户要求"拆解/规划/按流程建任务""用模板建一套任务""往某个父 WI 里加几个任务"时；不要因为任何编码任务就顺手建 WI。
- **先查再改**：动手前用 `list` / `get` 找到目标（父 WI 号、它现有的最后一个序号、哪些兄弟还在跑），不要凭猜的编号写库。
- **先看模板**：`template.list` → 选模板 → **缺的必填参数先问用户**，不猜；参数值来自用户原话。
- **顺序就是语义**：缺省 `place:"end"`；要插中间用 `place:"before"/"after"` + `anchor`；一次建多个同一父下的任务时**顺序即 `items` 顺序**。涉及顺序的写操作先 `dry_run:true`，把算出来的序号念给用户听，确认后再真写。
- **并行就是同序号 + 不同 lane**：用户说"这三个可以同时做"时，给这几项同一个 `seq`、各自的 `lane`（如 `aaa`/`bbb`/`ccc`）；不写 lane 它们会落进同一个会话排队，是用户不想看到的。lane 只是一种 role 内部的分通道，**别用 lane 表达不同角色**（`help create` 有例子）。
- **项目**：WI 树整棵属于一个项目，只有顶层能选。顶层创建不写 `project` 时自动加入当前会话的项目；要建到别的项目下就 `project.list` 确认名字再带 `project`。挂到已有父 WI 下的新任务**不用也不能**指定项目（继承父的）。
- **默认先经人确认**：第一个子 WI 默认是 `confirm workitems`（`role:"user"`），人确认后后面的任务才开跑；用户说"直接跑/不用看"时才省掉（§十一 用例）。
- **纠错用 `update` / `cancel`**（前者挪位置/改名，后者软取消保留历史）；真删除只在 UI 里做。
- 创建/修改后把 `WI` 号与生效序号报给用户，并说明"闸口一旦清掉就会自动开跑"（没有闸口就说已经在派发）。

系统提示词追加段要点（草稿"其他必要信息（TODO）"的落地）：

- **身份**：你是一个 WBS 自动会话，角色 `{role}`，为一个原子 WI 工作；你是可复用会话——完成一个 WI 后进入空闲，等待被派下一个 WI。
- **树与顺序概念**：WI 树、非原子/原子、`sequence_num` 分档与同档内 `lane` 并行、`user` 角色由人完成；这些只是让你理解上下文，**你只对自己被指派的那个 WI 负责**。
- **收尾纪律（硬性）**：工作结束时**必须**调用 `wbs {cmd:"complete"}`（普通 WI）或 `wbs {cmd:"review"}`（评审 WI，带 `passed`）。不调用即视为未完成，调度器会提醒你；提醒后仍不调用，该 WI 会被标记停滞并等人介入。参数忘了就 `{cmd:"help", args:{cmd:"complete"}}`。
- **reviewer 角色**：以批判视角核对上游交付物，给出可执行的驳回理由（写进 `notes`），不要直接改代码——除非该 WI 描述里明确要求。
- **边界**：不修改与自己 WI 无关的文件；`wbs` 的 `get`/`list` 只读（你**没有** `create`/`update`/`cancel`/`template.*`/`project.list`），不要试图绕过去改结构。
- **可以用 `task` 派生 subagent**：适合把当前 WI 里**可并行的细粒度探查**外包出去（reviewer 同时核对 3 个模块、builder 同时摸清 3 处调用点）。要点：subagent **看不到本会话历史与 WI 上下文**，prompt 必须自包含（要查什么、在哪、返回什么格式）；它**不能**关闭 WI（没有 WI 工具），结论只回到你这里；不要把整个 WI 甩给 subagent 来逃避收尾责任；一次调用的并行度受全局配额（`max_auto_sessions`）约束，超出的会排队。
- **没有** `sleep_until`（没有可被唤醒的自主时间）。

### 六.4 任务注入（普通 user 消息，非 system）

```
<WI_scheduler version="1">
Role: {role}
Lane: {lane}            # 仅在 lane != role 时出现：你与同序号的其它 lane 并行
Iteration: {n}          # 仅 n>0 时出现
Project: {project_name | (none)}
Working dir: {working_dir}

Parent WI:
  wi_number: WI00412
  name: content page
  description:
{父 description | (none)}
  siblings (sequence_num, lane, wi_number, status, role):
    100 -       WI00420 CLS reviewer
    200 -       WI00422 CLS reviewer (review: passed)
    300 -       WI00423 WRK builder        <- 你之前做的
    400 -       WI00424 ASN reviewer (review)
    700 aaa     WI00430 ASN builder
    700 bbb     WI00431 ASN builder        <- 与你并行（另一条 lane）
    ...

Current Task:
  wi_number: WI00423
  name: coding
  description:
{task description | (none)}
  notes:
{该 WI 的历史 notes（含上一轮评审意见），无则 (none)}

Closing:
  完成后调用 wbs {cmd:"complete", args:{wi:423, notes:"…"}}；
  若这是评审 WI，改用 wbs {cmd:"review", args:{wi:423, passed:true|false, notes:"…"}}。

Delegation (optional):
  可并行拆分的探查可用 task 派生 subagent；它们看不到本会话历史，
  prompt 必须自包含，结论以 <task_result> 回填。它们不能关闭 WI。
</WI_scheduler>
```

补充规则：

- 任务列表用**全量兄弟**（含状态）而不是只列未完成项，便于模型理解自己在流程中的位置。
- 驳回意见走 `WBS_REVIEW_FEEDBACK_TEMPLATE`，作为**同一条注入消息的追加段**（不额外发一条消息，避免一条派发触发两个 run）。
- 模型可以自行读文件/跑命令，历史里此前的轮次天然保留（同一个 lane 会话复用）——这是把会话按 `(owner, lane)` 复用的最大收益：评审者记得上一轮的争点。

### 六.5 唯一入口：虚拟工具 `wbs`（子命令式）

WI 操作**只有一个工具**：`wbs`。它是虚拟工具（仅 LLM 可见、执行在 Agent），与 `task`/`sleep_until` 同构，但内部是**子命令 + 自由参数**，靠 `help` 自描述——而不是每件事一个工具定义。

为什么不拆成多个工具：十个近似名字（`WI_complete` / `WI_review_complete` / `WI_inspect` / `WI_list` / `WI_update` / `WI_cancel` / `WI_template_list` / `WI_template_apply` / `WI_project_list` / `WI_create`）常驻上下文要上百行 JSON schema，模型还极易挑错；合并后顶层 schema 只有两个键，子命令的细节**按需**才付 token，且每个会话种类看到的能力天然收窄。

#### 工具定义（顶层 schema 刻意做小）

```jsonc
{"name":"wbs",
 "description":"Work-item (WBS) operations: inspect/search items, create or modify them, close your own task, apply YAML templates. Available commands differ per session type — call {\"cmd\":\"help\"} first, and {\"cmd\":\"help\",\"args\":{\"cmd\":\"<command>\"}} for one command's arguments and example.",
 "parameters":{"type":"object","properties":{
   "cmd":{"type":"string","description":"command name, e.g. \"get\", \"create\", \"complete\"; use \"help\" when unsure"},
   "args":{"type":["object","array"],
           "description":"free-form arguments for the command: an object of named args, or a positional list"}},
  "required":["cmd"]}}
```

参数约定（"输入相对自由"的具体含义）：

- **只有 `cmd` + `args` 两个顶层键**。`args` 可以是**具名对象**，也可以是**位置数组**：`{cmd:"cancel", args:[423,"做错了"]}` ≡ `{cmd:"cancel", args:{wi:423, notes:"做错了"}}`；每个子命令的位置顺序写在 `help` 里（`create` 的数组形态直接就是 `items` 列表，`parent`/`place` 这种可选项走具名对象）。
- **别名容忍**：`wi` / `wi_number` / `id`、`parent` / `parent_wi`、`seq` / `sequence_num`、`lane` / `channel`、`review` / `is_review_wi`、`desc` / `description`、`project` / `project_id`、`anchor` / `before_wi` / `after_wi` 都接受，归一化后再交给 store。
- **WI 号两种写法**：`WI00423` 与 `423` 等价（字符串/整数都行）。
- **未知参数报错并给用法**（不静默忽略），这样模型能自我纠正：`Error: unknown argument "sequence" for wbs.create (did you mean "seq"?). Usage: wbs {cmd:"help", args:{cmd:"create"}}`
- `cmd` 缺失 / 空串 / `help` / `?` → 渲染 help。

#### 子命令与可见性

| `cmd` | 作用 | 主会话 | WBS 会话 | 位置参数 |
|---|---|:--:|:--:|---|
| `help [cmd]` | 列出本会话可用子命令 / 看一个子命令的完整用法 | ✓ | ✓ | `[cmd]` |
| `get` | 看一个 WI（子任务、可选 notes、可选深度） | ✓ | ✓ | `[wi]` |
| `list` | 按父/名字/状态/角色/lane/项目搜索 | ✓ | ✓ | `[parent]` |
| `complete` | 关闭当前原子 WI（完成） | — | ✓ | `[wi, notes]` |
| `review` | 关闭评审 WI（通过/驳回） | — | ✓ | `[wi, passed, notes]` |
| `create` | 建树 / 往父里追加 / 插到指定位置（含 `dry_run`） | ✓ | — | `[items]` |
| `update` | 改名/描述/角色/lane/序号/项目/换父（含 `dry_run`） | ✓ | — | `[wi]` |
| `cancel` | 软取消（含未完成的子孙） | ✓ | — | `[wi, notes]` |
| `template.list` | 列出 `~/.config/trilobite/wi_template/` 里的模板 | ✓ | — | `[]` |
| `template.apply` | 按模板建树（含 `dry_run`） | ✓ | — | `[template]` |
| `project.list` | 列出项目（id/名称/工作目录），创建时用它选项目 | ✓ | — | `[]` |

- WBS 会话**看不到** `create`/`update`/`cancel`/`template.*`/`project.list`：`help` 里不列，直接调用返回"不可用 + 列出它可用的命令"。
- subagent 完全没有 `wbs`（权限层不广告）。
- 子命令与 REST 端点共用同一批 store 方法（工具是给模型的粗入口，REST 是给 UI 的细入口）。

#### `help` 渲染（模型的主要学习入口）

`{cmd:"help"}`（等价于 `args` 为空 / `cmd:"?"`）在主会话返回：

```
wbs — work-item operations (user session)
  help [cmd]        this list, or one command's usage
  get  [wi]         show one item with its tasks        args: wi, notes, depth
  list [parent]     search items                        args: parent, name, status, role, lane, project, limit
  create [items]    create / append / insert items      args: parent, place, anchor, project, items, dry_run
  update [wi]       rename / re-order / move an item    args: wi, name, desc, role, lane, seq, move_to, place, dry_run
  cancel [wi]       cancel an item and unfinished kids  args: wi, notes
  template.list     list YAML templates under ~/.config/trilobite/wi_template
  template.apply    create a tree from a template       args: template, values, parent, place, dry_run
  project.list      list projects (id / name / working dir)

Item numbers: WI00123 or 123. Always find numbers with get/list — never guess.
For one command's full arguments + example: {cmd:"help", args:{cmd:"<cmd>"}}   (or {cmd:"help all"})
```

**`help <cmd>`：看单个子命令的用法。** 为了"输入相对自由"，下面这些写法全部等价（都能查到 `create` 的用法），解析顺序是：`args` 里的 `cmd`/`name`/`command`/`topic` 键 → `args` 位置数组的第一个元素 → `cmd` 字符串里的第二个词（`"help create"` / `"help.create"` / `"create help"`）：

```
{cmd:"help",   args:{cmd:"create"}}      ← 推荐写法（也是错误信息里给出的那一种）
{cmd:"help",   args:{name:"create"}}
{cmd:"help",   args:["create"]}          ← 位置数组
{cmd:"help create"}   /  {cmd:"help.create"}  /  {cmd:"create help"}
```

`{cmd:"help", args:{cmd:"create"}}` 返回该子命令的完整说明 + 一个例子：

```
wbs.create — create work items under a parent
available in: user session
args:
  parent    int    parent WI (omit → top-level tree)
  place     str    "end" (default) | "before" | "after"
  anchor    int    sibling WI used by place=before/after
  project   str    project id / unique prefix / name — top-level items only (children inherit)
  dry_run   bool   preview the sequence numbers, nothing is written
  items     list   [{name, description?, role?, seq?, lane?, review?, children?}]  order = sequence order
                   · same seq + different lane → run in parallel
                   · lane defaults to role; one lane = one role = one session
positional form:
  {cmd:"create", args:[<items>]}
notes:
  · a node with children is not executable and must not carry role/review
  · creating never starts a run — put a role="user" item first to gate the rest
  · same lane + same parent ⇒ same session, run in sequence order
  · same seq + different lane ⇒ separate sessions, run at the same time
  · a lane belongs to exactly one role under a parent (lane is a channel inside a role)
  · project only applies to top-level items; children inherit the parent's project
  · a top-level WI joins the calling session's project unless project says otherwise
examples:
  append three sequential tasks:
  {cmd:"create", args:{parent:1000, place:"end", dry_run:true, items:[
     {name:"看一眼前三期计划", role:"user", review:true},
     {name:"实现功能aaa", role:"builder"}]}}
  three features in parallel (same seq, different lanes):
  {cmd:"create", args:{parent:1000, items:[
     {name:"看一眼前三期计划", role:"user", review:true},
     {name:"实现功能aaa", role:"builder", seq:700, lane:"aaa"},
     {name:"实现功能bbb", role:"builder", seq:700, lane:"bbb"},
     {name:"实现功能ccc", role:"builder", seq:700, lane:"ccc"}]}}
```

`help` 的其它形态：

| 写法 | 输出 |
|---|---|
| `{cmd:"help"}`／空 `args`／`{cmd:"?"}` / `{cmd:"help", args:{}}` | 本会话可用命令一览（上一段那种紧凑表，附"怎么查单个命令"的提示） |
| `{cmd:"help", args:{cmd:"<cmd>"}}` | 该子命令的完整用法（`args` 表 + 位置参数形式 + `notes` + 可直接改用的 `example`） |
| `{cmd:"help", args:{cmd:"all"}}` | 本会话所有命令的完整用法（一次看全，token 多，只在模型想通读时用） |
| `help <本会话不可用的命令>`（如 WBS 会话查 `create`） | `Error: wbs.create is not available to a WBS session. This session has: help, get, list, complete, review.`（**不**返回该命令的用法，避免模型误以为可调） |
| `help <不存在的命令>` | `Error: unknown command "remove". Available: help, get, list, create, update, cancel, template.list, template.apply, project.list.` |

`help` 的实现是"一个 registry 条目一份用法文本"，所以新增子命令只要补一条 registry + 一段 help 文本，permission / 广告层 / 提示词都不用动。

#### 返回约定

结果都是**纯文本**（短、可读）；失败一律 `Error: …` 且尽量带上正确用法，便于模型自我纠正。

| 情况 | 返回 |
|---|---|
| 未知子命令 | `Error: unknown command "remove". Available here: help, get, list, create, update, cancel, template.list, template.apply, project.list.` |
| 子命令对本会话不可用 | `Error: wbs.create is not available to a WBS session. Available: help, get, list, complete, review.` |
| 未知参数 | `Error: unknown argument "sequence" for wbs.create (did you mean "seq"?). Usage: wbs {cmd:"help", args:{cmd:"create"}}` |
| 缺必需参数 | `Error: wbs.cancel needs "wi". Example: {cmd:"cancel", args:{wi:423, notes:"建错了"}}` |
| `create` 成功 | `Created WI00430 … with 6 descendants: WI00431…WI00436 (sequence 600…900). Scheduler picks them up when their turn comes.` |
| `create` 成功（含并行档） | `Created WI00431…WI00434. seq 600: WI00431 (user, gate); seq 700 in parallel: WI00432 aaa · WI00433 bbb · WI00434 ccc (3 builder sessions).` |
| `create`/`update` 的 `dry_run` | `Dry run (nothing written): WI01000 tasks 100,200,300,400,500 → inserting 4 items at end: 600 看一眼前三期计划 (user, review), 700 实现功能aaa (builder), 800 实现功能bbb (builder), 900 实现功能ccc (builder). No renumbering needed.` |
| `create` 的 `dry_run`（并行档） | `Dry run (nothing written): WI01000 → 600 看一眼前三期计划 (user, review); 700 in parallel: 700 实现功能aaa (builder, lane aaa), 700 实现功能bbb (builder, lane bbb), 700 实现功能ccc (builder, lane ccc). These 3 will start together (3 sessions).` |
| 父 WI 是 `CAN` | `Error: WI00412 is cancelled; append to a live parent instead.` |
| 父无子且 `WRK`（正被当原子任务执行） | `Error: WI00412 is being executed as an atomic task; adding tasks would turn it into a decomposed item mid-flight.` |
| 父是 `CLS` 的**原子** WI | 同上（终态不可改造）；父是 `CLS` 的分解节点则允许，父状态自动重算（§2.1） |
| `anchor` 不是该父的直接子 | `Error: WI00421 is not a direct task of WI00412.` |
| 深度/节点数超限 | `Error: depth limit 6 exceeded.` / `Error: node limit 200 exceeded.` |
| 结构非法 | `Error: node "design" has children, so it cannot have a role.` |
| lane 与已有 lane 的角色冲突 | `Error: lane "aaa" is already used by role "builder" under WI01000; WI00435 has role "reviewer" and cannot join it.` |
| 顶层创建时项目不存在/歧义 | `Error: project "web" matches 2 projects: web-shop, web-admin. Use a longer prefix or the full name.` |
| 挂到已有父下却指定了别的项目 | `Error: WI01000 belongs to project "web-shop"; a child WI cannot move to "web-admin".` |
| `update` 改 `WRK`/终态的 role/seq/父 | `Error: WI00412 is WRK; only description and notes can change now.` |
| `update` 成功 | `Updated WI00423: sequence_num 300 → 350 (siblings renumbered).` |
| `cancel` 成功 | `WI00423 and 2 unfinished descendants are cancelled.` |
| `list` 无匹配 | `No work items match (parent=WI00100, name~"管理"). Try a broader query.` |
| `template.apply` 缺必填参数 | `Error: missing parameter(s): feature. Available: feature (required), repo_path (default "src/").` |
| `project.list` 无项目 | `No projects yet. Create one in the sidebar, or omit "project" to build an unassigned tree.` |
| `template.*` 模板不存在 / 非法 | `Error: template "web/feature" not found. Available: …` / `Error: template "web/feature" is invalid: …` |
| `complete`/`review` 的 `wi` ≠ 本会话当前 WI | `Error: WI00124 is not assigned to this session (current: WI00123).` |
| 已关闭（幂等重放） | `WI00123 is already closed as completed.` |
| 普通 WI 用 `review`（或反之） | `Error: WI00123 is a review item, use wbs review.` / `Error: WI00123 is not a review item, use wbs complete.` |
| 服务未注入（CLI / subagent） | `Error: wbs is only available in server sessions.` |

写库成功的子命令都 `bump_version()`（前端 3s 内刷新）并写 `wbs_events`（`type='create'|'update'|'cancel'`）。

`get` 的输出（纯文本，模型好读）：

```
WI00412 content page  [WRK]  role: -  atomic: no   next free sequence: 600
children:
  100 WI00420 CLS reviewer  understand context
  100 WI00421 CLS builder   design
  200 WI00422 CLS reviewer (review passed)  design review
  300 WI00423 WRK builder   coding
  400 WI00424 ASN reviewer (review)        code review
  500 WI00425 ASN user (review)            final review
  700 WI00430 ASN builder [aaa]  实现功能aaa
  700 WI00431 ASN builder [bbb]  实现功能bbb
  700 WI00432 ASN builder [ccc]  实现功能ccc
notes: (notes=true 时逐条追加)
parallel: seq 700 → aaa, bbb, ccc   # 同序号不同 lane 的并行档，仅在存在时出现
```

（`lane` 与 `role` 不同时在角色后显示 `[lane]`；`parallel:` 行让模型一眼看出哪几项会同时跑，追加任务时不会误判成串行。）

`list` 的输出：每行一个 WI（`WI / 名称 / 状态 / 角色[·lane] / 序号 / 父 / 项目`，项目与 lane 缺省时省略），父查询时额外给 `last sequence_num` 与 `next free`。

`project.list` 的输出（创建前先查项目用）：

```
projects (2):
  a1b2c3d4e5f6  web-shop      /home/leo/dev/shop      WIs: 12
  b7c8d9e0f1a2  content-page  /home/leo/dev/site      WIs: 3   [missing dir]
Pass any of: full id, unique id prefix, or exact project name.
```

**终止语义**：`complete` / `review` 成功的结果与兄弟工具结果一并 `insert_result` 落盘、并发 `tool_result` 事件，但**不再发起下一次 LLM 请求**——Agent 看到子命令返回 `{"wi_closed": true}` 就在结果处理完后 `break`（等价于 `done`）。草稿要求"不将结果发送到 API，但正常保存结果以确保会话信息完整"即指此。会话转 `idle`，不封存（不是 subagent 的 `sealed`）。

### 六.6 run 结束的判定、nudge 与停滞

调度器不订阅 broker，改为**每 tick 主动观察**（省一套订阅生命周期，且断电恢复天然打到同一条路径）：

```
对每条 wi_lane_sessions.state IN ('assigned','running') 的行：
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

- 用户点"停止"（`/interrupt`）→ 该 run 以 `interrupted` 结束，WI 仍是 `WRK` 且 `agent.is_running()==False` → 走上面的 nudge 路径。为避免"用户主动中断却被自动重新催活"，`interrupt` 路由对被 WBS 引用的会话额外做一件事：把该 WI 置 `attention='interrupted'`、lane 会话 `state='stopped'`，调度器不 nudge，等用户在待办里点【重试】或【取消 WI】。
- run 以 `error` 结束（`_final_state=='error'`）→ `attention='error'` + `last_error` 文本、`state='stalled'`，同上等人。
- 全局配额（`max_auto_sessions`，§六.9）没有空位 → 本轮不派发（下一 tick 再来），不算失败。

### 六.7 reconcile 规则表（启动时 + 每 tick）

| 观察到的中间态 | 修复动作 |
|---|---|
| `state='assigned'` 但会话目录不存在 | 重建会话目录/`session.json`（同一 `session_id`），保持 assigned 再派发 |
| `state` 引用 `session_id`，但该会话已被删除 | 新建一个 auto session 替换（新 `session_id`），note 记"通道会话丢失，已重建"，WI 回 `ASN` |
| `current_wi` 指向的 WI 已 `CLS`/`CAN` | 归位 `idle`、`current_wi=NULL`、`nudges=0`，并触发祖先收敛 |
| WI `WRK` 但没有任何 lane 会话指向它（库被部分恢复/手工改库） | WI 回 `ASN`，写 note + `attention='error'`，等人工点【重试】 |
| `attention='stalled'` 但对应 lane 会话已 idle | 保持 stalled（等人处理），仅刷新 `updated_at` |
| WI 的 `project_id` 在 `projects.json` 里已不存在 | 清成 `NULL` + note"所属项目已删除，改为无项目"；有 `work_dir` 则继续派发，否则按 §六.1 的第 3 条报 `attention='error'` |
| 项目的 `working_dir` 已不存在 | 该项目的 WI 全部暂停派发（`attention='error'`，note 写明），UI 待办里提示 |
| 库里存在的 owner WI 已删除（`ON DELETE CASCADE` 级联过） | lane 会话行随 cascade 消失；会话目录保留（不删，用户可回看） |

调度器在 reconcile 期间**不派发**，保证修复先于推进。

### 六.8 与既有机制的边界

- **历史/压缩**：WBS 会话就是普通会话，压缩照旧。压缩后仍能继续（当前 WI 由库记录，不依赖历史）。
- **文件权限**：WBS 会话访问工作区外路径时照旧触发 `permission_request`，复用既有全局审批横幅；WBS 视图额外显示"等待审批"计数（从 `pendingRequests` 读）。
- **JSON 原子写**（本功能附带的小改动，抗断电必需）：新增 `jsonio.write_json_atomic()`，替换 `history.py:85`、`agent.py:1007/1034/1728`、`server.py:318/329/344/407/429`、`cli.py:354` 的直接 `write_text`。
- **删除会话**：`DELETE /api/sessions/{name}` 若该会话被 `wi_lane_sessions` 引用（且对应 WI 未终态），返回 `409`，提示"请在 WorkItems 视图中先取消/完成该 WI"。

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

主会话（用户手工创建，`kind='main'`）恒为 `False`——用户自己的对话永远不进闸门，也不会被自动任务挤掉。深度只有两层：WBS 会话（depth 0）可派 subagent（depth 1），subagent 没有 `task`，所以不会出现第三层。

**实现（`src/trilobite/concurrency.py`）**：

```python
class AutoSessionLimiter:
    def __init__(self, limit: int):  self._sem = asyncio.Semaphore(limit); self.limit = limit
                                     self.running = 0   # 已持有配额的 run 数
                                     self.waiting = 0   # 阻塞在 acquire() 上的 run 数
    def try_acquire(self) -> bool:   # 非阻塞（调度器用：没空位就下一 tick 再来）
    async def acquire(self) -> None: # 阻塞等待（一次 task 调用里的 subagent 排队）
    def release(self) -> None:       # 幂等保护：只释放自己持有的
    def yield_slot(self) -> None:    # 父会话等子 agent 时先让出自己那份（防死锁）
```

- server 与 CLI 各创建一个实例（`create_limiter(config)`），与 `timer_service` / `wbs_service` 一样**注入 Agent**（`Agent(..., limiter=...)`）。单进程内全局唯一，两个入口各自独立。
- **每个自动会话的 run 在返回前持有一个配额**：`Agent.run()` 的 `finally` 里 `if self._auto_slot_held: release()`；`_run_as_subagent()` 在 `await self.run()` 之前 `await limiter.acquire()`（阻塞排队）。主会话的 run 不 acquire。
- **WBS 调度器不阻塞**：`try_acquire()` 失败就 `break` 出本轮派发循环（WI 保持 `ASN`，下一 tick 再来），绝不在 tick 里 `await` 配额——否则 1s 心跳被卡死。派发成功时配额所有权移交给那个 run（`agent` 侧置 `_auto_slot_held=True` 后 `start()`）。
- **一次 `task` 调用请求 N 个 subagent**（N > 剩余配额）：前几个立刻跑，其余在 `await acquire()` 上排队；父 agent 的 `asyncio.gather` 自然等全部完成，`<task_result>` 聚合顺序不变。前端把排队的 subagent 显示为 `queued`（`subagents` 事件里 `state: "queued"`，跑起来后 `subagent_state` 推 `running`）。
- **父会话等待 subagent 时先让出自己的配额（防死锁）**：WBS 会话自己占一份配额，它派出的 subagent 还要额外配额；若所有配额都被"正在等子 agent 的父会话"占着，就会互相等死。所以 `_run_subagents()` 在 `gather` 前 `limiter.yield_slot()`（归还自己那份、清 `_auto_slot_held`），子 agent 全部结束后再 `await limiter.acquire()` 取回（排队）。这样配额永远被"真正在跑 LLM/工具"的 run 持有，等待者不占配额，进度必然前进。
- **调度器给等待者让路**：`run_once()` 在 `limiter.waiting > 0` 时不派发新 WI，避免新派发的任务抢走刚释放的配额、把等恢复的父会话（以及它的 subagent）饿死。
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

- **顶部栏**：项目下拉（全部/某项目，数据源 `GET /api/wbs/projects`；仅前端过滤也能用，但列表接口支持 `project_id` 下推）、调度开关（`运行中`/`已暂停`，即 `wbs_meta.scheduler_enabled`；暂停时进行中的 run 不被打断，只是不再派发新任务）、**并发指示**（`自动会话 2/4`，取自 `state.auto_sessions`；达到上限时变琥珀色并带 tooltip"已达 max_auto_sessions，排队中的 WI 会在有空位时派发"）、`[+ WorkItem]`、Tab（主视图/树视图，选择记 localStorage）、刷新状态点（上次数据版本）。
- **主视图左栏**：
  - `Filters: [+]`：点 `+` 弹出小面板：先选类型（`名称包含` / `状态` / `项目` / `角色`），再填值，可勾**「非」**取反（`状态 ≠ CLS` = 未完成），确认后成为一枚 chip；chip 尾部的 `×` 移除。**只有 AND 逻辑**。过滤器（含 `negate`）写入 localStorage（键 `trilobite.wbs.filters`），刷新后保持。
  - 表格列：`WI`（`WI00123`，等宽字体）、`名称`、`角色`、`状态`（彩色徽章：ASN 灰 / WRK 绿闪 / CLS 蓝 / CAN 红）、`序号`、`项目`、`会话`（有 lane 会话则显示可点的会话状态，点击跳转到该会话）、`更新时间`。lane 不出现在界面（内部概念）。默认按 `wi_number DESC`；`WI`/`序号`/`状态` 表头可点切换升/降。
  - 行点击 → 打开**详情抽屉**（从右滑出，不离开列表）；行尾 hover 显示快捷按钮（详情 / 取消）。
  - 空状态：`还没有 WorkItem。[+ WorkItem] 或 [+ 批量任务]`。
- **主视图右栏（待办）**分四段，每段带计数、可折叠：
  1. **需要你处理**：`role='user'` 且已到队首的 WI（review 型给【通过】【驳回】，普通型给【完成】【取消】）、`attention IN ('stalled','interrupted','error')` 的 WI（给【重试】【取消】）、"通道会话丢失/工作目录不存在"的修复提示。
  2. **进行中**：所有 `WRK` 的原子 WI + 其 lane 会话（点击跳会话）+ 已运行时长；同序号多行即并行档，行内标 lane 名以便区分。
  4. **排队中**：就绪但未派发（含因调度暂停/并发上限而排队）的 WI。
- **树视图**：缩进递归树（参考 `FileTree.vue` 的懒展开/`Set` 展开态模式，这里是全量数据不需懒加载）；每行：展开箭头、`WI00123`、名称、角色徽章、状态徽章、序号；行尾 hover 快捷动作（详情/取消/重试）；`user` 待办行与停滞行左侧有高亮条。展开状态记 localStorage。迭代产生的同源 WI 用细连线/`↳` 前缀显示。
- **详情抽屉**内容：
  - 头部：`WI00123 · 名称`；状态徽章；`[编辑] [取消 WI] [删除]`（按权限启用/禁用）。
  - 基本字段：角色、序号、项目、创建/开始/完成时间、迭代次数、来源 WI（可点）、尝试次数、`last_error`（若有）。
  - 描述（多行文本；`ASN` 状态可编辑，`WRK` 后只读并提示"任务执行中不可改描述"）。
  - 动作区（按状态渲染）：`user` 待办动作、`重试`（清 `attention`/`state='stopped'` → `ASN`）、`强制完成`/`强制取消`（需二次确认 + notes）。
  - **子任务表**（非原子 WI）：`序号/角色/WI/名称/状态/会话`，可点跳转；同序号的行缩进标记为并行档（左侧一条竖线把它们连起来）；行尾 hover 有 `[↑↓ 调序]`（`ASN` 才可用，触发按组重排）与 `[移动到…]`（换父）；表尾 `[+ 子任务]` 直接以该 WI 为父打开创建对话框（默认插到末尾）。
  - **Notes 时间线**：作者（`you` / 会话角色 / `scheduler`）+ 时间 + 文本，新在下；用户可追加"评论"（写 note，不改变 WI 状态，供角色会话下次注入时读到）。
  - **迭代历史**：若 `iteration > 0`，链式列出 `WI00xxx → WI00xxx-iter 1 → …`。
- **创建 WI 对话框**（`[+ WorkItem]`），三个来源 Tab：`空白` / `批量` / `从模板`：
  - **空白**：`父 WI`（树选择器 + 搜索；空 = 顶层）、`名称`（≤200）、`描述`（≤2000，右下角计数）、`角色`（自由文本 + 常用值快捷选择 `builder`/`reviewer`/`user`；**留空 = `user`**，即"我自己做"）、`序号`（默认 = 当前兄弟最大序号 + 100）、`评审 WI`（checkbox；有子 WI 行时禁用，因为那时它是分解节点）、**子 WI 表格**（一行一个子任务：名称/描述/角色/序号/评审，可增删行；每行默认是**原子**任务，角色留空 = `user`。填了行之后该 WI 变成分解节点，提交时不带 role/review 标记）、`项目`（默认继承父/当前项目下拉；选了父 WI 时禁用并显示"继承父：<项目名>"）。UI 不提供 lane 输入：并行由 agent 在 `wbs create` 里用同序号 + 不同 lane 表达。
  - **批量**：多行输入（每行 `名称 | 角色 | 序号 | 是否 review`，后三列可省略），一次性创建同一父下的多个兄弟；序号留空则自动 +100 递增（这是 WBS 的真实用法——一次列出十来个任务）。
  - **从模板**：左侧模板下拉（`GET /api/wbs/templates`，按 id 分组显示 `name`；无效模板标红并在下方列出 `errors` 只读提示），选中后右侧渲染参数表单（`params` 顺序：必填项标 `*`、`default` 预填、`description` 作 helper 文本），底部一个【创建】按钮直接写入（不做预览确认步），以及 `父 WI` / `项目` 选择。必填未填时按钮禁用并提示缺哪个参数。
  - **插入位置**（三个 Tab 共有，紧挨 `父 WI` 下方）：`末尾`（缺省）/ `在 … 之前` / `在 … 之后`（后两者用一个"兄弟 WI"选择器，只列该父的直接子）；下面实时显示"本次将使用的序号：600, 700, 800, 900"以及"将重排兄弟（如果缝不够）"的提示。
  - 冲突提示（按 §2.1 规则渲染，不写死一句话）：
    - 父是 `CAN` → 禁止（"已取消的 WI 不接受追加"）；
    - 父无子且 `WRK`（正被当原子任务执行）→ 禁止（"正在执行，改成分解节点会让归属说不清"）；
    - 父是 `CLS` 的**原子** WI → 禁止（终态不可改造）；父是 `CLS` 的**分解节点** → 允许，并提示"追加后该父将重新打开（状态回到 ASN/WRK）"；
    - 父无子且 `ASN` → 允许，提示"添加后该 WI 变为非原子，角色、lane 与评审标记将被清除"。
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
| `GET` | `/items` | 列表 + 过滤：`name`（包含，不区分大小写）、`status`（可多次）、`is_atomic`、`project_id`（接受 id/前缀/名字）、`role`、`lane`、`parent_wi`（缺省不限）、`limit`/`offset` |
| `GET` | `/tree?project_id=&root_wi=` | 嵌套树（`children` 递归，深度上限 10） |
| `GET` | `/items/{wi}` | 详情：字段 + `children` + `lane_sessions` + `notes` + `lineage` |
| `POST` | `/items` | 创建：`{parent_wi?, name, description?, role?, lane?, sequence_num?, is_review_wi?, project_id?, place?, before_wi?, after_wi?, dry_run?}`（`place` 语义见 §2.7，项目语义见 §2.8） |
| `POST` | `/items/{wi}/children` | 批量创建：`{items: [{name, description?, role, lane?, sequence_num?, is_review_wi?}], place?, before_wi?, after_wi?, dry_run?}`（序号按 `place` 计算，项目继承父） |
| `POST` | `/items/tree` | 嵌套创建（`wbs create`、"从模板"、UI 共用同一 store 方法）：`{parent_wi?, project_id?, place?, before_wi?, after_wi?, dry_run?, items: [<节点，可带 children，深度≤6>]}` → `{created: [WbsItem 摘要…], renumbered: bool}`；`dry_run=true` 时返回 `{planned: [...]}` 不写库 |
| `GET` | `/projects` | 项目列表（`projects.json` 的直读 + 统计）：`[{id, name, working_dir, wi_count, exists}]`；`exists=false` 表示 `working_dir` 已不在盘上 |
| `GET` | `/templates` | 模板列表：`[{id, name, description, params:[{name, required, default, description}], tree_preview, errors: []}]`（`errors` 非空的模板由 UI 标红；每次请求重新扫盘） |
| `POST` | `/templates/{id}/apply` | 实例化：`{values: {…}, parent_wi?, project_id?, place?, before_wi?, after_wi?, dry_run?}` → `{created: [WbsItem…], root_wi}`；缺参/模板非法返回 400 + `detail` 列出缺失项 |
| `PATCH` | `/items/{wi}` | 更新 `name` / `description` / `role` / `lane`（仅 `ASN` 原子 WI）/ `sequence_num`（仅 `ASN`，触发按组重排）/ `project_id`（仅顶层，级联子树） |
| `POST` | `/items/{wi}/move` | 移动：`{parent_wi, place?, before_wi?, after_wi?, dry_run?}`（仅 `ASN` 子树；换父后按 §2.7 计算序号） |
| `POST` | `/items/{wi}/close` | 人工完成：`{notes?}` |
| `POST` | `/items/{wi}/cancel` | 取消（级联未终态子孙）：`{notes?}` |
| `POST` | `/items/{wi}/review` | 人工评审：`{passed, notes}` |
| `POST` | `/items/{wi}/retry` | 清 `attention`、lane 会话 `stopped→idle`、WI → `ASN` |
| `POST` | `/items/{wi}/comments` | 追加用户 note：`{text}` |
| `DELETE` | `/items/{wi}` | 递归删除整棵子树（含 `CLS`/`CAN`）；子树里只要没有正在执行的原子 WI 就允许，否则 409 |
| `GET` | `/todo` | 待办数据：`{need_you: [...], running: [...], queued: [...], issues: [...]}` |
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
  "lane": "aaa",              // null = 跟随 role
  "status": "WRK",
  "is_atomic": true,
  "is_review_wi": false,
  "review_result": null,
  "project_id": "…",
  "project_name": "web-shop",     // 服务端解析好，UI 直接显示；无项目为 null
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
  "sessions": [{"role": "builder", "lane": "aaa", "session_id": "…", "state": "running", "current_wi": 423}],
  "parallel_peers": [431, 432],  // 同 sequence_num 的其它 WI（并行档成员），无则为 []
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
| `components/wbs/WbsTodoPanel.vue` | 四段待办（需你处理/进行中/排队中 + issues） |
| `components/wbs/WbsDetailDrawer.vue` | 详情/编辑/动作/子任务表（与创建对话框共用 `WbsChildTable`；编辑、调序、新增都先存在本地，点【保存】一次提交 `PUT /items/{wi}/children`）/notes 时间线/迭代链 |
| `components/wbs/WbsItemDialog.vue` | 新建对话框：`空白` / `批量` / `从模板` 三个 Tab，含父 WI 树选择器与校验 |
| `components/wbs/WbsTemplateForm.vue` | 模板实例化面板：模板下拉（含无效模板的 errors）+ 参数表单（required/default/description）+ 结构预览（占位符已替换） |
| `components/wbs/WbsStatusBadge.vue` | 状态/角色/attention 徽章（统一配色） |
| `App.vue` | `view` 三态切换（chat/files/wbs）；WBS 视图无需 `currentSession`；切换会话时 `view='chat'` |
| `components/SessionSidebar.vue` | 创建栏加 `[WorkItems]`；wbs 会话行徽章（角色 + 当前 WI）；`emit('open-wbs')` |
| `store.ts` | `state.wbs = { version, enabled, dbHealth, items, todo, templates, projects, autoSessions: {running, limit, queued}, loadedAt }`；`loadWbs()` / `loadWbsTemplates()` / `loadWbsProjects()` / `ensureWbsPolling()` / `pauseWbs()` / 创建与模板实例化动作（动作后立即 `loadWbs()`）；`wbsTick` |
| `api.ts` | `wbsRequest<T>()` 通用包装 + §八全部端点的薄函数（含 `getWbsTemplates()` / `getWbsProjects()` / `applyWbsTemplate(id, values, parentWi?, projectId?)` / `createWbsTree(...)`） |
| `types.ts` | `WbsItem`（含 `lane`、`project_name`、`parallel_peers`）、`WbsNode`（含 `children`）、`WbsTodo`、`WbsState`、`WbsSessionRef`（含 `lane`）、`WbsEvent`、`WbsTemplate`、`WbsTemplateParam`、`WbsProject`；`Session` 增 `wbs_role?`、`wbs_lane?`、`wbs_owner_wi?`、`wbs_current_wi?` |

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
| 删除 owner WI | 递归删除子孙（含已完成的）、lane 会话行、notes；迭代拷贝的 `iteration_of` 回指先置空；会话目录保留（历史可读） |
| 删除含正在执行的原子 WI 的子树 | 拒绝（409）：先取消或等它结束；分解节点的 `WRK` 不算（那只是子孙在跑） |
| 项目 working_dir 被删/改名 | 该项目 WI 暂停派发 + 待办 issues 提示 |
| 全局并发上限 `max_auto_sessions`（默认 4）触及 | 调度器本轮不派发（WI 保持 `ASN`，下一 tick 重试），UI 顶栏显示 `自动会话 4/4` 且待办里标"因并发上限排队" |
| `task` 一次请求的 subagent 数超过剩余配额 | 前几个立刻跑，其余排在 `acquire()` 上（`queued` 状态），随配额释放依次启动 |
| 手工会话很多、同时又在跑自动会话 | 手工会话不计入配额、永不被阻塞；配额只约束 subagent 与 WBS 会话 |
| WBS 会话派 subagent（配额被自己占满） | 父会话 `gather` 前 `yield_slot()` 让出自己那份，子 agent 依次拿配额；全部结束后父再取回，因此不会互等死锁 |
| 有 run 在排队等配额 | `run_once` 本轮不派发新 WI（给等待者让路），避免新任务抢走刚释放的配额导致父会话饿死 |
| WBS 会话的 subagent 想再派 subagent | 不可能：subagent 没有 `task`（depth 校验），只有两层 |
| 配额在派发与 run 之间泄漏（异常/中断/停止） | `run()` 的 `finally` 统一归还；`run_once` 在派发抛异常时自己归还；`release()` 前清持有标记，重复释放无效 |
| 运行中改 `max_auto_sessions` | 不热生效（启动时读取）；重启后按新值，进行中的 run 不受影响 |
| 磁盘满 / 库写入失败 | 事务回滚 → 暂停调度 + 顶部横幅；恢复后用户手动开启调度 |
| 断电后重启 | 启动自检（§3.5）→ reconcile（§六.7）→ 调度恢复原状；调度开关状态按库中值恢复 |
| 时间/时钟倒退 | 无关（WBS 不依赖墙钟，只有展示用的时间戳） |
| WI 数量很大（>5000） | 列表分页 + 索引；树视图默认只展开到第 2 层 |
| 同序号同 lane 的多个 WI（想要并行却没给 lane） | 不报错：按 `wi_number` 串行进同一个会话（§2.2 规则 3）；`dry_run` 输出会显示它们落在同一档同一 lane，模型据此提醒用户 |
| 并行档里有一项是 `user` 角色 | 该项进待办不派发，其余 lane 照常跑；该档在人工处理前不算完成，后续档被阻塞 |
| 并行档里各 lane 争抢同一批文件 | 不由系统仲裁：WBS 只保证「谁在什么时候跑」，冲突靠 WI 描述/顺序划分；用户可把任务改成不同序号来串起来 |
| 顶层建树时项目名歧义/不存在 | 返回候选清单，模型/用户重新选；不猜、不静默置空 |
| 用户把子树移到另一个项目下的父 | 跟随新父的项目（级联更新整棵子树的 `project_id`），不允许单独指定项目 |
| 从未用过的用户 | `wbs.db` 首次启动时建空库、`scheduler_enabled=1`（建了任务就会按序自动跑） |
| 模板 YAML 语法错 / 校验不过 | 该模板在列举结果里带 `errors`（UI 标红、工具返回错误），其余模板照常可用；不影响库 |
| 模板缺必填参数 / 多传参数 | 工具与 `apply` 接口都返回 400 + 缺失/可用参数清单，UI 高亮缺的表单项 |
| 参数值过长（替换后 `name` > 200 或 `description` > 2000） | 在渲染后校验，报错指出是哪个参数导致的（不静默截断） |
| 参数值里含 `{{ … }}` | 单趟替换，不会被二次展开（避免注入其它占位符） |
| 模板实例化中途失败（深度/节点数/父 WI 已 WRK） | 整个 `create_tree` 在一个事务里，全建或全不建，库里不会留半棵树 |
| 模板文件被删除/改名 | 已创建的 WI 不受影响；下次列举不再出现该 id（`apply` 用旧 id 返回 404 并列出可用 id） |
| 手工会话被要求建 WI 但缺参数 | 工具返回缺失清单，`WBS_TOOLS_PROMPT` 要求模型先问用户再重试，不许猜 |
| 向**已 `CLS` 的分解节点**追加任务 | 允许：父按 §2.1 重新推导（`complete_time` 清空、回 `ASN`/`WRK`），写"追加 N 个任务，分解节点重新打开"的 note；子 WI 的完成历史不动 |
| 向 `CAN` 的父追加 | 拒绝（取消是明确决定），提示新建父 WI |
| 向"无子且 `WRK`"的父追加（它正被当原子任务执行） | 拒绝（会中途把它变成分解节点，归属说不清）；等它关闭或先取消该任务 |
| 插入位置缝隙不足（相邻序号差 ≤ 1） | 同一事务里按组重排父的任务列表（从 100 起步长 100，同序号组保持并列），返回 `renumbered: true`，UI 提示"已重排本层序号" |
| 重排时父下存在 `WRK`/终态兄弟 | 允许：重排只改 `sequence_num`，不改状态与历史；判定只看"序号更小的组是否全终态"，已发生事实不受影响 |
| agent 重复创建（重试导致两份） | 写操作返回已创建的 `WI` 号；建议先 `dry_run`；发现重复用 `wbs cancel` 软取消（保留历史），不让 agent 真删 |
| agent 想改正在跑/已关闭的 WI 结构 | `wbs update` 只允许改 `ASN` 的 `role`/`lane`/`seq`/项目/父；`WRK`/终态只能改描述与追加 note |
| 改 `lane` 后会话归属变化 | 该 WI 从旧 lane 的会话转到新 lane 的会话（新 lane 首次需要时新建会话）；旧 WI 的历史留在旧会话里，不回灌。改 lane 只影响尚未派发的 WI（`ASN`） |
| 模型记不清子命令/参数 | `wbs {cmd:"help"}`（本会话可用命令一览）或 `{cmd:"help", args:{cmd:"create"}}`（单命令完整用法+例子，也接受 `args:["create"]` / `"help create"` 等写法）；系统提示词要求"不确定就查 help" |
| 模型写错子命令/参数名 | 返回 `Error: unknown command/argument …` + 可用清单/正确用法（不静默忽略），模型据此自我纠正，不消耗调度机会 |
| 模型用了当前会话没有的子命令（WBS 会话调 `create`） | 返回 `not available to a WBS session` + 该会话可用命令清单 |
| 模型一次 `wbs` 调用想干多件事 | 一次调用只执行一个子命令；多步就多次调用（写入工具均为单事务，重复调用不会半途） |

## 十一、典型用例走查

### 11.0 前置工作（DAG）

`wi_deps(wi_number, requires_wi)`，schema v2 迁移加入（`MIGRATIONS[2]`，打开时先备份再迁移，老库原样保留数据）。就绪判定在原「序号档 + 祖先档」之上再加一条：`depends_on` 里每个 WI 都是 `CLS`。写入路径 `set_deps()`：单事务替换整份列表、拒绝自依赖/不存在/成环（用可达性检查），一次 `_bump()` + 一条 `deps` 事件。UI 的编辑在 `WbsDepEditor`（搜索框 `WbsItemSearch` 复用 `itemFilter.ts` 的条件语言）。

### 11.1 追加任务 + 人工闸口（要覆盖的目标用例）

用户对主会话说：

```
创建这么几个WI：
1. 实现功能aaa
2. 实现功能bbb
3. 实现功能ccc

这几个WI都插入到项目管理WIxxxx的最后，不要自动启动（放一个我的人工review WI在前面，我先看一眼）。
```

走查（设"项目管理" = `WI01000`，现有 5 个任务，最后 `sequence_num = 500`，调度器当前**已开启**）：

1. **定位父 WI**：`wbs {cmd:"list", args:{name:"项目管理"}}`，或直接用用户给的号 `wbs {cmd:"get", args:{wi:1000}}`。返回里带 `last sequence_num: 500 / next free: 600`（§六.5），模型不用自己算。
2. **预览**：`wbs {cmd:"create", args:{parent:1000, place:"end", dry_run:true, items:[{name:"看一眼前三期计划", role:"user", review:true}, {name:"实现功能aaa", role:"builder"}, {name:"实现功能bbb", role:"builder"}, {name:"实现功能ccc", role:"builder"}]}}`
   → `Dry run: inserting 4 items at end of WI01000 → 600 看一眼前三期计划 (user, review), 700 实现功能aaa (builder), 800 实现功能bbb (builder), 900 实现功能ccc (builder). No renumbering needed.`
   把这段念给用户确认（用户可以顺手改措辞/顺序）。
3. **真写**（去掉 `dry_run`）：一个事务建 4 个 WI，返回 `WI01006…WI01009`（全部 `ASN`）。父 `WI01000` 若此前已 `CLS`（子任务全完成）→ 按 §2.1 自动重开为 `ASN`；若还在跑则保持 `WRK`。
4. **不自动启动**：创建从不触发 run；且 `WI01006`（`user`）= 700/800/900 的前置组 → 无论调度器开没开，三个 feature 都不会先跑。若 `WI01000` 里 600 之前的组还有没跑完的，它们照常跑完才会轮到 600——这正是"插到末尾"。
5. **用户看一眼**：WBS 视图待办出现 `WI01006 看一眼前三期计划 [通过][驳回]`；700/800/900 在闸口通过前不派发。
6. **放行**：点【通过】→ `WI01006` `CLS` → 下一 tick 派发 `WI01007`（builder 会话，owner=`WI01000` 的那个 builder，可能复用它之前跑过任务的上下文）→ 关闭后依次 800、900。
7. **事后纠错**：顺序不对 → `wbs {cmd:"update", args:{wi:800, seq:…}}` 或 UI 子任务表行尾 `↑↓`；任务写错 → `wbs {cmd:"update"}` 改名/改描述，或 `wbs {cmd:"cancel"}` 软取消。

需求 → 机制对照：

| 用户要什么 | 由什么满足 |
|---|---|
| 找到既有父 WI（可能只记得名字） | `wbs list`（按名字）/ `wbs get`（按号）；UI 过滤器同样可用 |
| 追加到任务列表**最后** | `place:"end"`：`max(兄弟序号) + 100` 起 |
| 三个 feature 的**先后**就是 1→2→3 | `items` 顺序即序号顺序（600/700/800/900） |
| **默认先经人确认** | 建树时第一个子 WI 是 `confirm workitems`（`role:"user"`），人点【完成】才放行（`review` 可选：带它 = 通过/驳回；不带它 = 完成/取消） |
| 我先**看一眼** | 闸口 WI 进"待办"→【通过】放行、【驳回】触发迭代（§2.4） |
| 插入**任意位置** | `place:"before"/"after"` + `anchor` + 缝隙不够时按组自动重排 |
| 建到**某个项目**下 | 先 `wbs {cmd:"project.list"}` 用名字确认（用户常只记得项目名）→ 顶层 `create` / `template.apply` 带 `project`；挂到已有父 WI 下的新任务继承父的项目、**不能**指定 |
| 三个 feature 想**同时**跑 | 同一 `seq` + 各自 `lane`（§2.2）；想同时又要先后约束，就只能拆成两组不同序号 |
| 改既有 WI | `wbs update`（名字/描述/角色/序号/换父，`ASN` 才可动结构） |
| 建错了 | `wbs cancel`（软取消、保留历史）；真删除只在 UI |

注意两个语义后果（写进提示词，避免模型误判）：

- 三个 feature 同 `role`、同 owner、**都没写 `lane`** ⇒ 落在同一个 builder 会话里串行执行（上下文连续）。要并行就给它们同一个 `seq` + 各自的 `lane`（`aaa`/`bbb`/`ccc`）——注意并行后三个会话互不知情，别让它们的 WI 描述指向同一批文件。
- 闸口用 `review: true` 时，"驳回"会触发**迭代复制**（复制闸口自身 + 顺延后续序号）；只想当纯开关就用不带 `review` 的 `user` WI（动作是【完成】）。

### 11.2 其它典型用例（速查）

| 用例 | 步骤要点 |
|---|---|
| 三个功能并行执行 | `wbs {cmd:"create", args:{parent:P, items:[…{name:"实现aaa", role:"builder", seq:700, lane:"aaa"}, {…"bbb", seq:700, lane:"bbb"}, {…"ccc", seq:700, lane:"ccc"}]}}`：三项同档不同 lane ⇒ 三个 builder 会话同时跑；先 `dry_run` 确认输出里写着 `700 in parallel: … (3 sessions)`（事后 `wbs get` 会在末尾给一行 `parallel: seq 700 → aaa, bbb, ccc`）|
| 建到指定项目下 | `wbs {cmd:"project.list"}`（得到 id/名称/工作目录）→ `wbs {cmd:"create", args:{project:"web-shop", items:[…]}}` / `template.apply` 带 `project`；挂到已有父下时不指定项目（继承父的） |
| 一套标准流程建整棵树 | `wbs {cmd:"template.list"}` → 缺参问用户 → `wbs {cmd:"template.apply", args:{template, values}}`；先 `dry_run` 给用户看 |
| 在 300 与 400 之间插一个评审 | `wbs {cmd:"create", args:{parent:P, place:"before", anchor:四号WI, items:[{name:"中间评审", role:"reviewer", review:true}]}}`；缝不够自动重排 |
| 把某任务挪到另一个父下 | `wbs {cmd:"update", args:{wi:X, move_to:Y, place:"end"}}`（仅 `ASN` 子树） |
| 忘了某子命令怎么用 | `wbs {cmd:"help"}` / `wbs {cmd:"help", args:{cmd:"create"}}` |
| 临时全停 | WBS 顶栏调度开关（`scheduler_enabled=0`）：不打断在跑的 run，只是不再派发 |
| 单个 WI 卡住 | 待办【重试】（清 `attention` 回 `ASN`）/【取消】 |

## 十二、实施计划

分四步落地，每步可独立验证（不要一次全推）：

**M1：库与领域层（无 UI、无调度）**

- `wbs_db.py`（PRAGMA/迁移/自检/备份/恢复阶梯/事务上下文）+ `jsonio.write_json_atomic` 替换。
- `wbs_store.py`：建/改/删 WI、`create_tree(specs, parent_wi, place, project_id, dry_run)`（嵌套 spec → 整树单事务、序号计算 / 按组重排 / 干跑预览）、`update_item`（改名/描述/角色/序号/lane/项目/换父，按 §2.7/§2.8 校验）、`resolve_project()`（id/前缀/名字 → project）、`cancel_item`、`close/cancel/review`（含迭代复制）、`inspect`、`list_items`、`ready_items`、`todo`、filters、版本号。
- `wi_templates.py`：目录发现 + YAML 解析 + 校验 + `{{ param }}` 渲染 + `instantiate()`；空目录写 `example.yaml`。
- 单测：迭代复制（草稿例子逐条断言）、序号计算（`end` 追加、`before_wi`/`after_wi` 开缝、缝隙不足触发按组重排且并行组不拆散）、显式序号混排、`dry_run` 不写库、向 CLS 分解节点追加后父状态重开、向 CAN/无子 WRK 父追加被拒、顺序/并行就绪判定（同档不同 lane 并行、同 lane 串行、`user` 项只阻塞后续档）、lane 与 role 冲突校验、项目解析与子树一致性（未知/歧义/前缀/名字/挂到父下时被拒）、终态不可回退（原子 WI）、不变量 §3.4、模板（合法/非法/缺参/替换后超长/深度与节点数上限/单趟替换）、断电模拟（`kill -9` 循环写 + 重启 `quick_check` 全 ok、备份轮转、损坏注入后恢复）。

**M2：会话与调度器（无 UI）**

- `wbs_tools.py`（**唯一** `WBS_TOOL_DEF` + 子命令 registry + `help` 渲染 + 参数别名归一化 + 每命令的用法文本），`wbs_session`（auto session 创建/恢复）、`WbsAgentPermission`/`PrimaryPermission.extra_tool_defs = (WBS_TOOL_DEF,)`、`extra_tool_defs` 通用机制、WBS 提示词（含刻意精简的 `WBS_TOOLS_PROMPT`）、Agent 的**单一路由分支**（`tool_name == "wbs"` → `wbs_tools.dispatch(cmd, args, agent=self)`）+ `wi_closed` 终止语义。
- `WorkItemScheduler`：tick、dispatch、reconcile、nudge/stall、暂停开关、全局配额（`try_acquire` 不阻塞）。
- `concurrency.py` 的 `AutoSessionLimiter` 可以**先单独落地**（它只涉及 subagent + 一个配置项），先跑通"一次 `task` 请求 6 个 subagent、上限 4 时排队"再叠 WBS。
- 集成测试（假 LLM 客户端）：串行推进、同序号不同 lane 并行（两个 builder lane 同 tick 起两个 run）、同 lane 排队、`user` 闸口阻塞、评审驳回生成迭代并继续跑到完、漏调关闭工具触发 nudge→stall→重试；主会话 `wbs template.list → template.apply` 建树后调度器能接着跑；**§11.1 用例端到端复现**（`wbs list` 找父 → `create` + `dry_run` 预览 → 真写 → 闸口阻塞 → 通过后依次跑完）；WBS 会话只读不可写、主会话不可关闭、两边都能用 `task`、subagent 两边都用不了（广告集断言）。
- `wbs` 工具单测：`help` 按会话种类过滤（WBS 会话只列 5 个命令，`create`/`project.list` 调了返回不可用）；**`help <cmd>` 的 5 种等价写法都解析到同一子命令**；`help all` 输出本会话全部用法；`help <不可用命令>` 只报错不给用法；未知子命令/未知参数/缺参数都返回带 `usage` 的错误；`args` 对象与位置数组两条路径等价；别名与 `"WI00423"`/`423` 两种写法等价；每个 registry 的 `cmd` 都有一份 help 文本（测试守卫：新增子命令忘了写 help 会失败）。
- 并发测试：上限 4 时 6 个 subagent 排队；**2 个 WBS 会话各派 2 个 subagent 不死锁**（父让出配额路径）；`limiter.waiting > 0` 时调度器不派发；中断/停止后配额正常归还（连续多轮不漂移）。

**M3：REST + 前端**

- `server.py` 路由（含 `/templates`、`/items/tree`）+ startup/shutdown 装配 + `/interrupt` 的 WBS 分支 + 删除会话的 409。
- `WbsView` 全套组件（含 `WbsTemplateForm`）、store/api/types、sidebar 入口与徽章、`App.vue` 三态视图。
- 手动走查：手写创建树 → 从模板创建（改 YAML 热加载、缺参报错、非法模板标红）→ **§11.1 用例**（往在跑的父 WI 末尾追加 3 个功能 + 1 个人工闸口，闸口没通过前不启动）→ 插入到中间（缝隙不足触发重排的提示）→ 子任务表 `↑↓` 调序/移动到别的父 → 开调度 → 停在 user 闸口 → 同序号三个 lane 并行（确认是三个会话同时跑，配额不足时看到排队）→ 建到指定项目下（下拉/工具两条路径，含项目名歧义报错） → 通过/驳回 → 迭代 → 取消/重试 → 暂停/恢复 → 断电重启（`kill -9` 后重启 server，确认状态与备份正常）。

**M4：文档与收尾**

- 提炼 `doc/product/wbs.md`（按产品文档风格：最终事实，不写变更过程），在 `doc/product/README`/`AGENTS.md` 的模块清单里补 `wbs_*.py` 与前端组件说明。
- `pyproject.toml` 第三位版本号 +1（相对最新 master）。
- 清理 `doc/draft_wbs.md`（实现完成后草稿删除，其内容由 `doc/product/wbs.md` 承载）。

## 十三、与草稿（`doc/draft_wbs.md`）的差异

| 草稿 | 本设计 | 原因 |
|---|---|---|
| `role_to_session` 是每个 WI 上的 dict | 规范化成 `wi_lane_sessions(owner_wi, lane)` 表（行内带 `role`），映射挂在 owner 上 | 多值关系 + 带状态机（idle/assigned/running/stalled）；键取 lane 才支持"同角色并行"，并明确"跨 owner 不复用" |
| `tasks: List[wi_number]` | 由 `parent_wi` 反向索引出（`idx_wi_tree`） | 单一事实源，避免双写不一致 |
| 迭代次数靠正则从名字解析 | `iteration` / `iteration_of` 列 | 名字是可改的展示字段；次数与来源要可查、可排序 |
| 没有"卡住"的表达 | `attention` + `attempts` + `last_error` | 模型漏调关闭工具、run 出错、用户中断都必须落一个能恢复能展示的中间态 |
| `notes: str`（append） | `wi_notes` 行表（作者 + 时间 + 类型） | 需要区分"谁写的、什么时候、因为什么"，且不可变 |
| 状态只有 ASN/WRK/CAN/CLS | 保持四态 + 补充非原子 WI 的推导规则、祖先激活与收敛 | 四态不足以描述"非原子 WI 何时算完成"，用推导规则补齐（不新增状态值） |
| 待办面板未定义内容 | 定义为三段（需你处理/进行中/排队中 + issues） | 交互要可实施 |
| 「其他必要信息（TODO，需要设计）」 | §六.3 给出提示词骨架，§六.4 给出注入模板 | 补全草稿留白 |
| 未提持久化 | 单 SQLite 库 + WAL + FULL + 自检/备份/恢复阶梯 + JSON 原子写 | 抗断电是本设计的硬要求 |
| 未提 WI 模板 | `~/.config/trilobite/wi_template/` 的 YAML 模板 + 参数占位符 + `wbs template.*` 子命令（主会话可建、WBS 会话只可关） | 让"常用分解"可复用，也让人与 agent 一起按流程建树 |
| 未提"往既有父 WI 追加任务" | 查询/修改/取消类子命令（`wbs list`、`wbs update`、`wbs cancel`）+ 插入位置语义（`place=end/before/after` + `anchor`、缝隙不足按组重排、`dry_run` 预览）+ 向 CLS 分解节点追加会自动重开父 WI | 真实用法是"往在跑的项目父 WI 里继续加任务"，只建新树不够用（见 §十一 用例） |
| 每个 WI 操作一个工具（9 个） | 合成**一个** `wbs` 工具：`{cmd, args}` + 子命令 `help` 自描述，子命令可见范围按会话种类过滤（现有 10 个子命令） | 9 份 schema 常驻上下文既贵又让模型挑错名字；一个入口 + 按需 help 更省也更准 |
| 并行只按 `role` 区分（同序号异角色并行，同角色只能串行） | 引入 `lane`（并行通道，缺省 = `role`）作为会话归属键：同序号 + 不同 lane 即并行，同 lane 串行 | 真实需求是"这三个功能同时做"，而它们通常同角色；用角色当并行维度就得造 `builder-1/2/3` 这种假角色，把执行角色和并行度混成一个字段 |
| 未提项目归属（只有 `project_id` 字段） | §2.8 定义项目归属：子树一致、只有顶层可选、id/前缀/名字三种标识、顶层 WI 记 `work_dir` 作无项目时的回退、`wbs project.list` 可查、项目被删按悬挂引用清理 | agent 必须在创建时说明"建到哪个项目下"，而这要求它能先查询现有项目；否则只能靠猜 id 或落到无项目 |
| 未提并发上限 | 全局配置项 `max_auto_sessions`（默认 4），只约束自动创建的会话（subagent / WBS 会话），手工会话不受限；调度器非阻塞预留配额 | 自动会话会被程序批量拉起，必须有闸门防止一次性打爆上游 |
