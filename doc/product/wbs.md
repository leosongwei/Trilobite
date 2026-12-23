# Work items (WBS)

任务树 + 自动调度：把一份工作拆成 **WorkItem（WI）** 树，让 agent 按顺序/并行自动执行，人在关键节点上审批。

## 数据

单个 SQLite 库 `~/.config/trilobite/wbs.db`（与 `config.yaml` 同级），WAL + `synchronous=FULL`，所有跨表状态迁移在**一个** `BEGIN IMMEDIATE` 事务里完成（事务内不出现 `await`），因此断电只会留下"前后两份完整状态"之一。

| 表 | 内容 |
|---|---|
| `work_items` | 树本身：`wi_number`（自增，显示 `WI00123`）、`parent_wi`（**永不 UPDATE**，结构上不可能成环）、`sequence_num`（顶层为 `NULL`，见下）、`name`、`description`、`role`、`lane`、`status`、`is_review_wi`、`review_result`、`project_id`、`work_dir`、`iteration`/`iteration_of`、`attention`/`attempts`/`last_error`、时间戳 |
| `wi_notes` | 只追加的备注（作者 / 类型 / 文本 / 时间） |
| `wi_deps` | 前置工作：`(wi_number, requires_wi)`，两端 `ON DELETE CASCADE`（schema v2） |
| `wi_lane_sessions` | `(owner_wi, lane) -> session_id` 映射 + 状态机（idle/assigned/running/stalled/stopped）、`current_wi`、`nudges`。顶层任务列表用 `owner_wi = 0` |
| `wbs_meta` | 运行时开关与 UI 状态：`scheduler_enabled`、`version_counter`（前端轮询的版本号）、`ui_filters`（列表过滤器：正在用的 filter 组 + 保存的 presets，JSON） |
| `wi_files` | WI 描述上挂的图片：`(wi_number, filename)` 主键 + `name`（缩略图旁显示的名字，默认 `image N`）+ `position`（插入顺序）；两端 `ON DELETE CASCADE`（schema v4）。**哪些图属于这个 WI 只以这张表为准**，绝不从描述文本里反解——描述里完全可能引用 `![图片x](/tmp/xxxx.png)` 这样的示例 |
| `wbs_events` | 调度决策/状态迁移审计日志（保留最近 5000 行） |

启动时：`quick_check` → 需要时迁移（迁移前备份）→ 备份轮转（`wbs.db.bak.1..3`，`VACUUM INTO`）。自检失败走恢复阶梯：把库整体移进 `wbs.corrupt-<ts>/` → 用最新的可用备份顶回 → 都不行就建空库并对 UI 报 `db_health.status = reset`。正常关闭时 `wal_checkpoint(TRUNCATE)` + 备份。

`session.json` / `history.json` / `todos.json` / `projects.json` 全部改走 `jsonio.write_json_atomic()`（`*.tmp` → fsync → `os.replace` → fsync 目录）。

**WI 图片**：WI 描述可以嵌图片，图片文件按内容寻址集中存放在 `~/.config/trilobite/wi_files/`（与 `wbs.db` 同级，`wi_files.py`）：文件名是内容 sha256 十六进制的前 10 位 + 按 mime 定的扩展名；该前缀若已被**另一张**图占用就把哈希加长一位直到不碰撞，**字节完全一致**则复用已有文件、不重复保存。图片与 WI 的归属是结构化记录（`wi_files` 表），描述里另外插一段 `![image 1](/tmp/<哈希>.<ext>)` 的 markdown 片段供人和模型阅读——caption 是用户可改的自由文本；`/tmp` 指会话草稿目录，由调度器在派发时铺好。描述文本里的片段只用于**展示与删除**（按已登记的文件名匹配，caption 被改写也能删掉），不用来发现图片：只读显示时片段渲染成 `/api/wbs/files/<文件名>` 的插图，编辑时仍是片段原文。

## 语义

- **原子 WI**（没有子 WI）可执行，带 `role`；**role 缺省是 `user`**（人工任务），所以"没写角色"永远等于"这件事人来做"，不会出现无主的任务。带子 WI 的是分解节点，`role`/`lane` 为空，状态由子 WI 推导：所有子项进入终态即自动 `CLS`。向已关闭的**分解**节点追加任务会让它重新打开（`ASN`），原子终态不可回退。
- **状态**：`ASN`（待派发）→ `WRK`（执行中）→ `CLS`/`CAN`；`CLS`/`CAN` 是终态。
- **最近活动时间**：`work_items.updated_at`（列表的 Updated 列）记的是这个 WI 最近一次有动静的时间——状态迁移、字段改动、前置工作改动、调度器的 note/comment（`add_note` 一并推进它）都算；UI 的「最近活动时间」过滤器就是拿它跟一个时长比。
- **删除**：递归删除整棵子树，**已完成的（`CLS`）也可以删**（清理跑完的树就是靠它）；唯一被拒的是子树里存在正在执行的原子 WI（先取消或等它结束）。分组的 `WRK` 只表示子孙在跑，不阻止删除。删除会连带清掉 notes、lane 会话映射，并把迭代拷贝的 `iteration_of` 回指置空；会话目录保留。
- **序号**：`sequence_num` 是**同一个 WI 的子项之间**的执行档位，档内全部终态后下一档才开始。**只有 WI 的子项有号**：顶层 WI 的 `sequence_num` 恒为 `NULL`，互相之间没有任何顺序关系，默认全都可执行（受 lane 与前置工作约束）。默认步长 100，插到中间时在缝隙里取号，缝隙不够就整层重排（同序号的并行档保持成组，不会被拆散）。序号任何状态都能改（它只影响待派发项的先后，不打断在跑的会话）；改号直接取该值——**撞上已有档位就是加入那个并行档**（同号即并行，与已有同号子项一起跑），不改动任何兄弟的号（见 `update` / 子任务表）。自动取号（没给 seq，靠 `place`/`anchor` 插入）落不进缝隙时才整层重排。对顶层 WI 传 `seq` / `place` / `anchor` 一律报错。建库 schema v3 起 `sequence_num` 允许 `NULL`（迁移把已有顶层的号清掉，并重建 `work_items` 表，期间关闭外键避免 DROP 级联）。
- **lane（并行通道，agent 侧概念）**：`lane` 缺省等于 `role`。**同一序号 + 不同 lane = 同时跑**（各自的会话）；同 lane 串行——同序号兄弟之间只按 lane（缺省即 role）排先后。分组节点（非原子，没有 role/lane）**算作一个只属于自己的 role**，所以同序号下它与任何兄弟都并行（分组节点 vs 分组节点、分组节点 vs 原子 WI 都是如此）。同 owner 同 lane 的所有 WI 复用同一个会话，所以评审者天然带着上一轮的上下文；跨 owner 不复用（上下文隔离）。一个 lane 只能属于一个 role。**界面不呈现也不让用户填 lane**：用户说"这几个同时做"，由 agent 用同序号 + 各自 lane 表达（顶层没有序号可写，各自不同 lane 的顶层 WI 本来就并行）；`wbs get`/`list` 对 agent 可见。
- **项目**：一棵 WI 树整棵属于一个项目（`projects.json` 的 id/name/working_dir），只有**顶层**能选，子 WI 恒继承父的。创建时 `project` 接受完整 id / 唯一前缀 / 精确名字；歧义或未知会报错并列出候选。**未指定时顶层 WI 自动加入调用方所在的项目**——`wbs create` 取调用会话 `session.json` 的 `project_id`，UI 创建对话框取**当前会话所属项目**（侧边栏 session 所在项目，没有才退回 WorkItems 顶栏的项目过滤器——那个只是浏览过滤，常是「全部项目」），所以从某个项目的会话里建任务不会掉成无项目。项目被删后 `project_id` 被 reconcile 清空，不影响仍能跑的会话。
- **前置工作（`depends_on`）**：树之外还有一层 DAG —— 一个 WI 可以等任意几个 WI 完成（`wi_deps` 表，双向 `ON DELETE CASCADE`）。判定：**列表里每个 WI 都 `CLS`** 才算满足，否则不派发；前置被取消（`CAN`）时该项永远不会跑，待办的「问题」里会点名。允许跨树、跨项目；自己、不存在的 WI、会形成环的依赖都被拒绝（`Error: … 会形成循环`）。前置同样挡住人工闸口：没满足的闸口不进待办。UI 上表格/树给带前置的行加「前置 N」琥珀标，tooltip 列出全部前置与还没完成的那几个。
- **person 闸口**：`role = "user"` 的 WI 永不派发，进待办等人处理；它让所在档在人工处理前不算完成，从而阻塞更大的序号。闸口只在**可执行**时才出现在待办「需要你处理」里，判定与派发同一条：自身与所有祖先的更小序号档已全终态、同档同 lane 的更早项已终态（分组节点自成一 lane，不参与这条）、前置工作全 `CLS`。**顶层闸口挡不住任何东西**（顶层彼此无顺序），要挡就得是某个节点的第一个子 WI。
- **评审与迭代**：评审 WI 用 `review` 关闭（通过/驳回）。驳回时把"上一评审之后到本评审"这一段的每一项整棵复制到后面（`iteration + 1`，名字后缀 `-iter N`，驳回意见写进第一项的 description），其后的兄弟序号顺延，评审 WI 自身 `CLS(rejected)`。顶层评审 WI 没有序号可顺延，拷贝直接追加为新的顶层项。
- **顺序/并行判定**递归到每一层祖先：一个叶子可派发 = 自己与所有祖先的"更小序号档已全终态、同档同 lane 更早的项已终态"成立，且同 lane 没有在跑的项；顶层这一层没有顺序要求（只要自己不在别人的 lane 上跑）。

## 会话

**调度默认开启**（`wbs_meta.scheduler_enabled` 缺省为 `1`）：建了 WI 就会派发（同层按序号，顶层各自立刻可跑），顶栏开关用于暂停派发（进行中的 run 不被打断）。

调度器为 `(owner, lane)` 懒创建会话（普通会话目录，`session.json` 带 `wbs_role` / `wbs_lane` / `wbs_owner_wi`）：名称是 `<owner 的 WI 号> <owner 的标题路径> . <role>`，标题的层级分隔符统一为 ` . `（`WorkItemStore.title_path`），lane 不进名字。工作目录取项目的 `working_dir`，无项目时用根 WI 记下的 `work_dir`（创建时取自调用会话），都没有就报 `attention='error'` 不派发。WBS 会话的权限是 `WbsAgentPermission`：全量文件工具 + `task`（可派生 subagent）+ `wbs` 工具，**没有** `sleep_until`。

run 结束但没关闭 WI → 每 tick nudge（最多 2 次），仍不关则 `attention='stalled'` 等人处理。用户点"停止"会把该 WI 标 `interrupted` 并把 lane 置 `stopped`，不会被自动催活。lane 处于 `assigned` 但会话未运行（预留后、启动前崩溃）时，reconcile 把 lane 归回 `idle`、`current_wi` 清空，并将仍 `WRK` 的 WI 退回 `ASN`（清除 attention）重新进入就绪派发。

派发时把该 WI 关联的图片（`wi_files` 表里的文件）从 `wi_files/` 拷进会话看得见的 `/tmp`（`sandbox.session_tmp_dir`：开沙箱是会话自己的 `tmp/`，关沙箱是宿主 `/tmp`），新会话与已存在会话注入下一个 WI 都做；`<WI_scheduler>` 任务消息多一段 `images` 列出 **`/tmp/<哈希>.<ext>`**（与描述里的 markdown 片段同一条路径，且隐式授权、不走权限审批），提示模型自己用 `read` 打开查看。登记了但文件已不存在的直接跳过，不影响派发；评审迭代拷贝子树时图片记录一并复制。

## 唯一工具：`wbs`

因为调度器默认就在跑，建树等于开工：`WBS_TOOLS_PROMPT` 与 `help create` 要求 agent **默认把「confirm workitems」当作其父节点的第一个子 WI**（`role: "user"`，description 写清这一步会做什么），真正的任务排在它后面——人在待办里点【完成】之后才放行。因为顶层 WI 之间没有顺序，顶层放闸口挡不住任何东西，所以默认形状是一个根节点 + 它的第一个子 WI 是闸口。只有用户明说"直接跑/不用确认"，或往一棵已确认的树里追加时，才省掉这个闸口。

模型侧只有一个虚拟工具 `{cmd, args}`，子命令靠 `help` 自描述（不常驻 schema）：

| 命令 | 主会话 | WBS 会话 |
|---|:--:|:--:|
| `help [cmd]` / `get` / `list` | ✓ | ✓ |
| `complete` / `review` | — | ✓ |
| `create` / `update` / `cancel` | ✓ | — |
| `project.list` | ✓ | — |

- `args` 可以是具名对象或位置数组；参数名容忍别名（`seq`/`sequence_num`、`lane`/`channel`、`desc`/`description`、`project`/`project_id`…），WI 号 `WI00423` 与 `423` 等价。
- `help <cmd>` 支持 `{cmd:"help",args:{cmd:"create"}}`、`args:["create"]`、`"help create"`、`"help.create"` 等写法；`help all` 一次看全；对当前会话不可用的命令只报错、不给用法。
- `complete`/`review` 成功返回 `{"wi_closed": true}`：结果照常落盘与广播，但**不再发起下一次 LLM 请求**，run 到此结束。
- `get` 打印该 WI 的 `description`（任务简报本身，不截断到看不见）以及每个子 WI 的一行描述摘要，外加状态、lane、评审标记、挂的图片、lane 会话与 notes——复刻/核对一棵树不需要绕去查库。
- `list` 的每行带一列 `session`：**此刻正在派发该 WI 的 lane 会话状态**（`assigned`/`running`/`stalled`…，没有会话持有它时为 `-`），一眼看出哪个 WI 在跑。状态取自 `wi_lane_sessions.current_wi`，整表一次查询，不逐行查库。
- `create` 的 `items` 每项支持 `name`/`description`/`role`/`seq`/`lane`/`review`/`append_images`/`children`；返回的输出**按父节点分块**描述新建项（每个父节点一块，块内再按序号档分组，同档多子项才写「in parallel」）——序号只在同一个父节点下才有意义，跨层同名序号不会再被混成一行并行档。
- 图片（`create` 的节点里、`update` 的参数里都是 `append_images` 列表）：给的是**会话 `/tmp` 下的路径**（如 `/tmp/images/<哈希>.png`，用户贴入聊天的图已经在那里，见 `doc/product/vlm.md`），由 `wbs` 工具把文件拷进 WI 图片库（`wi_files/`，与 UI 上传同一个内容寻址存储）、登记成 `image N`，并在描述末尾追加 `![image N](/tmp/<哈希>.<ext>)` 片段——与编辑器的行为一致。只接受 `/tmp/...`：这个工具没有自己的权限审批，越界路径（含 `..`）直接拒绝，非图片、超 20MB 也拒绝。`update` 的 `append_images` 是**追加**（已挂的保持不动，同一份字节不重复挂）；`create` 的 `append_images` 按节点各自归属。要解除已挂的图片用 `update` 的 `remove_images`（列 `"image N"` 或存储文件名，也接受裸数字与 `/tmp/<文件名>`）：同时把 `wi_files` 里那条关联移除、并删掉描述里嵌着该文件的那行 `![image N](/tmp/<文件名>)`（caption 被改写过也按 `/tmp/<文件名>` 匹配；行里还有别的文字就只摘掉片段）。
- `create` 的 `dry_run: true` 只返回算出来的序号计划，且是**整棵树的缩进预览**：每层都按「自己会被分配的序号 + 名称 + 角色/lane/评审标记（+ 前置）」渲染到底，末尾点出哪些层的哪个序号档是并行的（多会话同时启动）。子项序号按与实际写入同一套规则算出（默认步长 100、显式 `seq` 生效）。顶层项没有序号：给它 `seq` 或 `place`/`anchor` 会被拒绝。创建本身不启动 run，但调度器默认在跑，所以任务轮到时会被自动派发（这就是建树默认先放 `confirm workitems` 闸口的原因）。
- `update` 改名称/描述/角色/lane/序号/项目/评审标记/前置/换父/加图/移除图：描述不再整段覆盖，改成 edit 工具的替换语义——`desc_find` + `desc_replace`（字面匹配；`desc_find` 默认要求只出现一次，否则报错让调用方给更多上下文或传 `replace_all: true`；**搜不到就原样不改**并在结果里说明），所以调用方改描述文字时无须理会描述里已有的图片片段；`append_images` 追加附件（/tmp 路径），`remove_images` 解除附件并清掉描述里的对应片段。`seq` 直接取该值，与已有兄弟同号即并入那个并行档（与 UI 同一套取号规则；顶层 WI 没有序号，传 `seq` 报错），`review: true|false` 只能在原子 WI 上开或关，带子 WI 的节点拒绝，`project` 只对顶层有效；序号/项目/评审标记任何状态都能改，角色/lane/换父仍要求 `ASN`。
- 子任务表的批量保存走 `WorkItemStore.save_children()`：**单事务**写完「字段编辑 + 顺序 + 新增子 WI」。顺序调整是把现有序号做一次置换（不重排无关兄弟，并行组不拆），只有 ASN 项能这样调序；行的 `seq` 也可以直接给（任何状态），此时按 `update_item(seq=…)` 的规则取号（同号即并入并行档，不重排邻居）；角色只能在「原子 + ASN」时改；名称/描述随时可改。一次事务的意义是调度器只看到最终状态，不会在执行中途看到应用了一半的重排。
- 所有拒绝都返回 `Error: …` + 正确用法，让模型自我纠正。

## 并发闸门

新配置项 `max_auto_sessions`（默认 4）：**自动创建**的会话（subagent + WBS 会话）同时运行的上限，全局一份，手工会话不计入。调度器用非阻塞 `try_acquire()`，没空位就下一 tick 再来；父会话在 `gather` 子 agent 前先 `yield_slot()` 让出自己那份，避免互相等死。

## API

`/api/wbs` 下：`GET /state?since=`（版本号 + 调度开关 + `db_health` + 并发计数）、`POST /scheduler`、`GET /filters` / `PUT /filters`（`{active, presets}` 整体读写，落 `wbs_meta.ui_filters`，不推进版本号——只是浏览器侧视图状态）、`GET /items`、`GET /search?q=&limit=&exclude_subtree=`（选择器用的 WI 搜索：`q` 命中 WI 号（`111`/`WI00111`）或名称片段，SQL 里筛完只回 `limit` 条（默认且封顶 10 条），`exclude_subtree` 用递归 CTE 排掉某 WI 及其子树；不跑就绪扫描、不逐行查询，WI 再多也不卡）、`GET /tree`、`GET /items/{wi}`、`POST /items`、`POST /items/{wi}/children`、`POST /items/tree`、`PATCH /items/{wi}`、`POST /items/{wi}/move`、`POST /items/{wi}/close`、`/cancel`、`/review`、`/retry`、`/comments`、`DELETE /items/{wi}`、`PUT /items/{wi}/children`（整张子任务表一次提交：改名/描述/角色/序号 + 顺序 + 新行）、`GET /todo`（每个 bucket 的行都带 `title_path`：`上级标题 . 本级标题`，根 WI 只有自己的标题）、`GET /events`、`GET /projects`、`POST /files`（上传描述内嵌的图片：`{mime_type, data_url, original_name}`，只收 `image/*`、单张 20MB 上限，返回 `{filename, path}`——`path` 就是插进描述的 `/tmp/<哈希>.<ext>`）、`GET /files/{filename}`（按哈希名校验后读盘，顺带挡住目录穿越；文件名是内容哈希，同类图片共用同一 URL，`/api/*` 响应一律 `Cache-Control: no-store`，不会缓存成旧图）。前端 3 秒轮询 `/state`，版本变了才拉全量。`list_items` 的过滤与分页（`parent`/`name`/`status`/`role`/`lane`/`project`/`atomic_only` + `LIMIT/OFFSET`）全部下推到 SQL，返回的那一页才补 `display`/`is_atomic`/`lane_effective`/`depends_on`。`PATCH /items/{wi}` 带 `depends_on` 时走 `set_deps`（环检测），其余字段（名称/描述/图片/角色/lane/`sequence_num`/`project_id`/`review`）走 `update_item`；`images` 是**完整列表** `[{filename, name}]`（空列表 = 全部解除关联，省略 = 不动），文件名必须是上传端点返回过的哈希名；`create` 的节点里也接受 `depends_on`（只能引用已存在的 WI）与 `images`。列表/树的每一项都带 `images`（`wi_files` 表的行，按插入顺序）。列表/树的每一项都带 `sessions`（该 WI 名下各 lane 的会话行）与 `session`（`{state, session_id}`：`created` 会话目录还在 / `removed` 已删除 / `none` 没在会话里跑过——非原子 WI 恒为 `none`）。

## 前端

`WbsView.vue` 容器（顶栏：项目下拉 / 调度开关 / 并发指示 / `[+ WorkItem]` / 主视图·树视图 Tab；库健康与错误横幅；过滤器区分两行——第一行 `presets:` 列出保存的 preset 组，每组形如 `[条件… ✓ ✕]`，绿色 ✓ 应用（覆盖当前 filter 组）、灰色 ✕ 删除（无确认）；第二行是当前 filter 组的 chip，`[+]` 里可勾「非」取反——`状态 ≠ CLS` 即未完成——多项之间是 AND，条件除了 name/status/role/project 还有**日期过滤器「最近活动时间」**：值是一个时长，填数字 + 选单位（分钟/小时/天），存成 `30m`/`6h`/`7d` 这样的字符串，chip 写作 `last activity < 30m`（勾「非」即 `>`），比的是 WI 的 `updated_at`（也就是列表里的 Updated 列）；行末的软盘图标按钮把当前组合存成 preset（已存在的组合按钮禁用）；正在用的组与 presets 都存进 `wbs_meta.ui_filters`，每次改动即 PUT，换浏览器/重启后照旧），子组件在 `components/wbs/`：`WbsTableView`（排序 + 并行档标记 + 会话跳转，顶层 WI 的 Seq 列显示 `-`；行内按钮：详情、未终态给「取消」、已终态给「删除」）、`WbsTreeView`（递归树 + 展开态：整棵树是一张网格、每行 subgrid 共享轨道，**只有首列（箭头 + WI 号 + 名称）按层级缩进**，后面的 role / 状态 / 前置 / 序号 / 操作列在所有行里垂直对齐——没有前置的行也留着那个格子占轨道）、`WbsTodoPanel`（需要你处理 / 进行中 / 排队中 + issues；每行的 WI 标题显示为标题路径 `上级标题 . 本级标题`，取自 `/todo` 每行的 `title_path`，根 WI 只有自己的标题）、`WbsDetailDrawer`（右侧抽屉，**号码前的 ↑ 按钮跳到父 WI**（顶层 WI 没有父，按钮不显示）、字段区的 **Session** 显示该 WI 背后的会话状态 `created` / `removed` / `none`——取自分派审计日志（只有原子 WI 在会话里跑，分解节点永远是 `none`），`created` 可点击跳到那个会话，`removed` 指会话目录已被删除、**左边缘可拖动改宽度**、记 localStorage；**名称与描述任何状态都可改**——详情的正文块按 `Title:` / `Description:` 两行排布，label 在只读与编辑两种状态下一律常驻：只读时标题接在 `Title:` 后一行，描述在 `Description:` 下方另起一块正文（`Title:` 与描述正文都可以双击），双击任一即同时把两处变成输入框（【Image】/图片缩略图、角色与【保存】/【取消】仍在描述下方；序号不在这里改，只在字段区改）；字段区的**序号**（有父 WI 的项才有，顶层显示 `-` 不可编辑）、**项目**（顶层）、**评审标记**（原子）也支持双击就地编辑，任何状态都能改，序号按回车提交、两个下拉选完即提交、Esc 放弃，改号即取该值、与已有兄弟同号就是并行档，仅自动取号落不进缝隙时才整层重排；角色只在「原子 + ASN」时可改；子任务调序与移动/前置工作/notes 时间线/迭代链；**移动的目标父 WI 是搜索框**——输入 WI 号或名称即向 `GET /search` 查询，列出前 10 个匹配（WI 号 + 名称 + 状态徽章），选中一个再按 Confirm，请求带上被移动的 WI 作为 `exclude_subtree`，所以自己和自己的子树不会出现在结果里）、`WbsItemDialog`（插入位置，提交即写入——没有 dry run 确认步；父 WI 留空即顶层，此时隐藏「Insert at」与序号输入，改成一句"顶层 WI 没有序号、各自独立可跑"的提示；带一张**子 WI 表格**，一行一个默认原子的子任务），`WbsDescriptionEditor`（描述编辑框，详情抽屉与创建对话框共用，`v-model` 描述 + `v-model:images` 图片列表：底部【Image】按钮上传的多张图片按顺序把 `![image N](/tmp/<哈希>.<ext>)` 追加到描述**底部**，在编辑框里粘贴图片则插到**光标处**（只有获得焦点的编辑框才收粘贴）；按钮后面平铺这个 WI **已关联**的图片（来自 item 的 `images`，不从描述文本解析）——缩略图 + 名字（点击开大图，`WbsLightbox`）与 ✕（同时把该图从关联列表移除、删掉描述里指向它的片段——caption 被用户改写过也能按 `/tmp/<文件名>` 匹配到，`descriptionImages.ts` 只做这层文本编辑）；图片关联随描述一起保存（创建对话框随 item 提交、抽屉随 PATCH 的 `images` 提交）；详情抽屉的只读描述把正文当**纯文本**显示，只把**已关联图片**的 markdown 片段换成那张图本身（`descriptionImages.ts` 的 `splitImageSnippets` 按已登记的文件名切分，片段就地变成插图、点开大图——插图同样 cap 到一半（`max-width: 50%` 描述框宽的一半、`max-height: 50vh`），两屏高的长图只占半个描述框高，正文其余文字不动、不做 markdown 渲染）——没关联上的片段（例如描述里举例引用的语法）仍是文本，因此不会出现坏图；已关联图片另在文本下方排一行缩略图（点开大图）；子任务表的行内描述格仍是纯文本输入，图片编辑走抽屉/对话框）、`WbsChildTable`（**唯一的子任务编辑器，创建对话框与详情抽屉共用**：已存在的子 WI 以只读行列在上方（序号/状态/会话，ASN 行的 ↑↓ 调序按钮就排在序号格内、行尾是「移动」），下面逐行输入新子任务（名称/描述/角色/序号/评审），角色留空即 `user`；抽屉里**所有改动都是本地草稿**：每格默认只读，**双击才进入编辑**——序号格同样如此，改完即按新档位就地重排；只有**单击 Name 格**才打开该 WI（名字上鼠标为手型），延迟一个双击窗口（220ms）生效，双击进编辑时不会顺手把子 WI 的详情打开，编辑时格尾出现绿色 ✅（确认这一格进草稿）与灰色 ↩（放弃这一格）；改过的格子与行带黄框，表头显示「未保存」。↑↓ 调序、新增行同样只改本地，底部【保存】才把整张表一次写完 —— 建树时则随底部的【创建】一并写入；抽屉里另有【添加子任务（详细）】，关掉抽屉改用完整创建对话框、以该 WI 为父——这是加分解节点（非原子子任务）的唯一入口）、`WbsStatusBadge`（状态徽章：ASN 蓝、WRK 绿、CLS 灰、CAN 红，attention 另挂琥珀色徽章；主表格与树视图里 WRK 或有 attention（等人工处理）的行铺淡绿底，选中行蓝色底，两者同时成立时蓝绿斜条纹）、`WbsDepEditor`（前置工作编辑：chip 列表 + 可删除，创建对话框里是纯 v-model、详情抽屉里带自己的【保存前置】）、`WbsItemSearch`（可复用 WI 搜索框，语言与过滤器一致）、`itemFilter.ts`（过滤器模型与 `matchesFilters`，顶栏与搜索框共用）。侧边栏有 `[WorkItems]` 入口，WBS 会话行显示角色与当前 WI 徽章（lane 不显示）。顶栏（chat 上方）的几条横幅叠成一列 `.top-bars`：subagent 栏 / **WBS 会话的 WI 横幅**（显示该会话当前的 WI 号码 + 标题路径，点一下切到 WorkItems 并打开它的详情抽屉；标题路径是祖先标题用 ` . `（英文句号加空格）连到自己，根 WI 只有自己的标题，取自 `GET /api/sessions` 的 `wbs_current_wi_title`）/ sleep_until 挂起横幅，可以同时出现。

窄屏（≤768px）：顶栏折成两行——上行 `[Back]`、主视图·树视图 Tab、`[+ WorkItem]`，下行项目下拉、调度开关、并发指示、重载按钮（隐藏标题与同步时间戳）；Todo 面板从右侧栏改为停在列表下方、占满整宽并按内容定高（上限 45%，内部滚动）；子任务表格与主表格横向滚动而不压缩列宽；过滤器编辑器与前置工作搜索框换行。

## 代码

后端 `src/trilobite/`：`wbs_db.py`（连接/PRAGMA/迁移/自检/备份/恢复/事务）、`wbs_store.py`（领域层：建树、追加插入、重排、关闭、评审迭代、lane 会话、项目解析、就绪判定）、`wbs_scheduler.py`（1s tick：reconcile → dispatch）、`wbs_tools.py`（`wbs` 工具 registry + help 渲染 + 参数归一化）、`wi_files.py`（WI 描述图片的哈希存储与派发前铺进会话 `tmp/`）、`concurrency.py`（`AutoSessionLimiter`）、`jsonio.py`。配置项：`max_auto_sessions`。
