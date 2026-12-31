我们来造一个简单的coding agent。

# 项目架构

Trilobite 是一个 coding agent，通过 OpenAI 兼容 API 调用 LLM（默认 DeepSeek），分为 **后端 (Python/FastAPI)** 和 **前端 (Vue 3/TypeScript)** 两部分。
## 后端 (`src/trilobite/`)

* `server.py` - FastAPI 应用入口。会话级 REST API：`POST /api/sessions/{name}/message` 启动/转向 agent（返回 JSON，agent 作为独立 asyncio task 运行，关闭浏览器不取消）、`GET /api/sessions/{name}/stream` SSE 订阅实时输出；另有会话 CRUD、permission 审批、`/revert`、`/compact`、`/interrupt`、`/bwrap`（切换会话沙箱开关）、`/wake`（唤醒 sleep_until 挂起的会话）、`/api/sessions/disk-usage` 与 `/api/sessions/cleanup`（清理旧 session）、additional_dirs 增删、`/history`、`/info`、图片 serve、文件管理器 `fs/list`/`fs/file`/`fs/image`/`fs/diff`/`fs/file`(PUT)、项目 `projects` CRUD（`PUT /api/projects/{id}` 更新名称/主目录/副目录）与 session 归属等端点；startup 装配 `TimerService`（加载 `session.json` 的 `sleep_until` 挂起字段、每秒 tick 到点唤醒）；挂载静态前端文件。token 访问控制：启动时生成随机 key（写入配置目录 `token` 文件并打印带 `?token=` 的链接），`/api/auth/status`、`/api/auth/login` 换取 HttpOnly cookie，其余 `/api/*` 由中间件校验。`main()` 只负责启动服务器：同时监听 TCP（浏览器，地址/端口由配置 `host`/`port` 决定，默认 127.0.0.1:2345）与配置目录下的 **unix socket** `trilobite.sock`（CLI 用，权限 0600，归属记录在 `trilobite.pid`，退出时删除）；关闭 access log；参数解析与模式分发在 `main.py`。启动时按 `_claim_socket` 处理残留：**socket 能否连接是唯一事实来源**（关机 / 崩溃 / `kill -9` 留下的 `trilobite.sock` + `trilobite.pid` 直接清掉重绑；重启后 pid 被复用也不影响），只有真的有监听时才拒绝第二个实例。详见 `doc/product/security.md`、`doc/product/file_manager.md`、`doc/product/projects.md`、`doc/product/session_clean.md`。
* `main.py` -- `trilobite` 入口：`argparse` + 模式分发（`-t`/`-c` -> `cli.run_cli`，默认 `-s` -> `server.main`）。独立成模块并按需 lazy import，让 CLI 模式不付 FastAPI/uvicorn/agent 的导入时间（约 1.2s）。
* `cli.py` -- 命令行交互模式（`trilobite -t [dir]` 新建 / `-c` 续接当前目录最新主 session）。**本地服务器客户端**：agent 只在服务端跑，终端经配置目录的 unix socket 连接。启动时探测 `GET /api/version`（unix socket 优先，TCP 回退；单次 timeout 0.6s），本机无服务器则 fork 一个分离的后台服务器进程（`start_new_session`，CLI 退出后继续跑）并每 50ms 轮询到就绪；`-t` 走 `POST /api/sessions`，`-c` 走 `GET /api/sessions` 取当前目录最新 session（无则新建）。类 bash 行式 REPL：IDLE 用 `input()` 读输入、RUNNING 消费事件到结束（Ctrl+C 发 `POST /cancel`），运行中不做 steering；每轮 run 一条 `GET /stream` SSE 订阅 + `POST /message`，权限走 `POST /permission`。会话因此与 web 端共享同一份运行状态（浏览器能看到终端的 run，反之亦然）。详见 `doc/product/cli.md`。
* `agent.py` -- `Agent(ABC)` 会话基类：会话身份与目录、history/broker、run 主循环（续跑判定 → 流式回合 → 工具批 → 压缩状态机）、取消/中断路径（`CancelledError` 抢救 + 总结）、revert、SSE 订阅。**会话种类靠继承**（`KIND`/`USES_QUOTA`/`WBS_TOOL_KIND` 类属性 + `build_role_prompt()`/`create_permission()`/`virtual_tools()`/`on_first_user_message()`/`on_run_finished()`/`session_snapshot()` 钩子），run 循环不再按「我是哪种会话」分支。
* `agent_primary.py` -- `PrimaryAgent(Agent)`：主会话，全量权限 + `task`/`sleep_until`/`wbs` 虚拟工具 + 首条消息自动命名 + 持有 `SubagentSpawner`。
* `agent_wbs.py` -- `WbsAgent(PrimaryAgent)`：WBS lane 会话（`KIND="wbs"`、计配额、WBS 流程提示词、`WbsAgentPermission`、`wbs` 工具按 `wbs` 视角、无 timer service、无 sleep 虚拟工具）。
* `agent_subagent.py` -- `SubagentAgent(Agent)`：subagent（explore/general 角色表、角色提示词与权限、无虚拟工具、权限请求经父广播、`fs_changed` 经父广播、run 结束即封口只读、`run_as_subagent()`）。
* `llm_transport.py` -- OpenAI 兼容 SSE 传输层（无会话状态）：`StreamChunk`/`Choice`/`Delta`/`ToolCallDelta`/`FunctionDelta`/`Usage` 数据类、`StreamAttemptError`（统一失败信号，带 `retryable`/`status_code`/`body`）、`build_request_headers`、`chat_completion_stream`（[DONE] 检测、tool call 分片、一切失败归一为 `StreamAttemptError`）。详见 `doc/product/llm_transport.md`。
* `model_client.py` -- `ModelClient`：一个会话的模型端点（httpx client、api key/url、`model`/`max_context_tokens`/`max_tokens`/`compaction_trigger_ratio`/`enable_vl`/`extra_body`、`apply_model` 切换）+ `chat_completion` + `stream_turn`（统一重试门：丢弃部分输出重发相同请求、`finish_reason` 一致性校验、线性退避）+ `_drain_stream`。
* `virtual_tools.py` -- `VirtualTool(ABC)` + `TaskTool`/`SleepUntilTool`/`WbsTool`：模型看得见、由 agent 自己执行的工具（定义在 `tool_call.py`，实现在此），按名注册进 `ToolRunner`，新增虚拟工具不必改 run 循环。详见 `doc/product/subagent.md`、`doc/product/timer.md`、`doc/product/wbs.md`。
* `agent_tools.py` -- `ToolRunner`：执行一条模型消息的工具批（`sleep_until` 稳定排最后）：permission 拦截 → 压缩轮拦截 → 虚拟工具按名分派 → 真实工具丢工作线程（`asyncio.to_thread`）→ 权限审批握手 + 重试 → sleeping 哨兵跳结果 → 发 `tool_result`、`fs_changed`、`history.insert_result`；返回 `BatchOutcome`（`closed_work_item`）。详见 `doc/product/streaming.md`。
* `agent_sleep.py` -- `SleepController`：一个会话的 `sleep_until` 挂起态（`until` 目标、`arm`、延迟结果 `deliver`（历史扫描定位未答调用）、run 序言的用户打断 `on_run_start`、循环闸门 `gate`、硬取消清理 `on_hard_cancel`、`wake`/`abort`）。详见 `doc/product/timer.md`。
* `agent_spawn.py` -- `SubagentSpawner`：`task` 工具的实现——`create_child`（建会话目录 + `session.json` + 子 `SubagentAgent` + 注册表）、`run_task_batch`（pydantic 校验、单层嵌套限制、并行 `gather` + 逐个 `subagent_state`、等待期间归还配额、聚合 `<task_result>`）。详见 `doc/product/subagent.md`。
* `agent_state.py` -- `SessionState`：`session.json` 里「这个会话能在哪工作、怎么工作」的全部内容——project（含副目录）、session 授权目录、config `allowed_dirs`、`use_bwrap` 开关，以及 token 数与自动命名。Agent 负责把授权变更往下推给子会话。详见 `doc/product/file_access.md`、`doc/product/projects.md`。
* `messages.py` -- 类型化对话消息层（v3 扁平表示，与 completions API 消息序列同构）。`Message` 基类（带 `_id`，紧凑 uuid，revert 按 id 寻址）及 `SystemMessage`/`UserMessage`/`ModelMessage`（think/content/calls）/`ToolResults`/`CompactMarker`/`Image`/`ToolCall`/`ToolResult` 类型，每个对象三向投影：`to_api_dicts`（发 LLM）、`to_storage_dict`（v3 JSON：`type` 字段 + `id`，tool_calls 存 OpenAI 形状）、`to_frontend_dicts`（role-based 扁平 dict 给前端，带 `id`）。一条 model turn 在扁平列表里是 `ModelMessage` + 紧跟的 `ToolResults` 两条；"整批工具结果先于任何后续 user 消息"的顺序不变量由 `history.py` 的写入原语保证，而非对象嵌套。`from_v1`/`from_v2`/`message_from_storage` 三版 loader 把旧格式惰性升级到 v3（load 时补发 id，首次 save 写 v3）。详见 `doc/product/history.md`。
* `history.py` -- 对话历史管理。`MessageList` 是扁平事实源：语义原语 `append`/`append_model`/`close_model`/`insert_result`/`insert_results`/`truncate_at(message_id)` 封装顺序不变量，`get_api_messages` 从最后一个 `CompactMarker` 之后取消息、合并连续同 role 的 UserMessage（`<multi_message/>` 分隔，避免 API 报错）；`TurnsView` 是 turn 分组视图（`turns` 折叠、`find_user` 按 id 定位），领域操作拆解成 MessageList 原语，从不直接改列表。
* `broker.py` - 流式事件总线（StreamBroker）。解耦 agent 运行与 HTTP 请求：事件广播到所有订阅者，维护当前 run 的回放缓冲和已提交历史长度（`persisted_len`），支持浏览器多开、关闭重开、切 tab 恢复。终态事件 `done`/`cancelled`/`error`/`interrupted` 推进 `persisted_len` 并清空缓冲。详见 `doc/product/streaming.md`。
* `tool_call.py` - 工具注册与分发。维护全局工具列表，三个**虚拟工具**定义（仅 LLM 可见，执行逻辑在 `virtual_tools.py`）：`TASK_TOOL_DEF`（`task`，派生并行 subagent）、`SLEEP_UNTIL_DEF`（`sleep_until`，挂起会话到指定时间）、`WBS_TOOL_DEF`（`wbs`，工作项命令）；`execute_tool` 执行具体工具；`NON_WRITING_TOOLS` 声明不改工作区的工具集，其余工具执行后由 `ToolRunner` 发布 `fs_changed` 让前端重载文件树与打开的文件。
* `tools/tool.py` -- `Tool` 抽象基类（ABC），声明 `name`/`description`/`parameters` + 抽象 `execute` + `to_openai_tool`，所有具体工具继承它。
* `permission.py` - Agent 权限策略抽象。`AgentPermission` 基类承担两个职责：声明工具列表（`filter_definitions`）+ 拦截调用（`intercept`）。`tool_names` 声明**允许集**，通用 `intercept` 以它为唯一依据拦截调用；`advertised_tool_names` 声明**暴露集**，缺省值为允许集（暴露即允许）。主 agent 用 `PrimaryPermission`（全量工具 + `task`/`sleep_until` 虚拟工具），WBS 会话用 `WbsAgentPermission`，subagent 用**角色**（`ExploreSubagentPermission` 只读 / `GeneralSubagentPermission` 可编辑，派生时固化）。`task` 工具仅主 agent 暴露（硬性限一层嵌套）。详见 `doc/product/subagent.md`。
* `compaction.py` -- 上下文压缩。`should_compact` 用上次 API 返回的真实 token 用量（`token_count`，不做本地估算）与 `max_context_tokens * compaction_trigger_ratio` 阈值比较；`build_compact_prompt` 构建 kimi 风格第一人称 handoff 请求，自动附带 TODO 列表（不转录）。详见 `doc/product/compact.md`。
* `timer.py` -- 会话定时器（sleep_until）。`TimerService` 持有全部挂起（内存 pending 表 + `session.json` 的 `sleep_until` 字段，epoch 秒），每秒 tick 到点唤醒：追加 `⏰ 定时唤醒（<当前时间>）` 合成 user 消息并启动新 run，同一会话续跑；`parse_sleep_until` 解析相对/绝对时间（错误附当前时间），服务重启后过期目标立即补唤醒。详见 `doc/product/timer.md`。
* `wbs_db.py` -- WBS 的 SQLite 层：连接与 PRAGMA（WAL + `synchronous=FULL` + `busy_timeout` + `foreign_keys`）、`transaction()`（`BEGIN IMMEDIATE`，嵌套用 SAVEPOINT；事务内禁止 await）、`user_version` 迁移、`quick_check` 自检、`VACUUM INTO` 轮转备份（`wbs.db.bak.1..3`）与损坏恢复阶梯（隔离 `wbs.corrupt-<ts>/` → 用备份顶回 → 建空库报 `db_health: reset`）。详见 `doc/product/wbs.md`。
* `wbs_store.py` -- WBS 领域层（含 `wi_deps` 前置工作 DAG：`set_deps`/`deps_of`/环检测，就绪判定要求前置全部 `CLS`）（UI/REST/工具/调度器共用）：`create_tree`（整树单事务、序号计算、缝隙不足时按组重排且不拆散并行档）、`update_item`（改名/描述/角色/lane/序号/项目/换父）、`close_item`/`cancel_item`/`review_item`（含迭代复制：拷贝"上一评审之后到本评审"整段并顺延后续序号）、`retry_item`、`delete_subtree`、`dispatch_begin`/`dispatch_confirm`、lane 会话映射、`resolve_project`（id/唯一前缀/名字）、`ready_items`/`todo`（顺序与并行就绪判定）。不变量：`parent_wi` 不可变、同 lane 同 role、子树项目一致。
* `wbs_scheduler.py` -- `WorkItemScheduler`：1s tick（与 `TimerService` 同构），先 `reconcile()`（比对 `wi_lane_sessions` 与实际 run 状态，处理崩溃窗口、run 未关闭 WI 的 nudge→stall、会话目录丢失）再 `dispatch()`（按 lane 懒建会话、`try_acquire` 全局配额、注入 `<WI_scheduler>` 任务消息）。调度器自己不通过 HTTP 驱动会话，失败/停滞落 `attention` 等人处理。
* `wbs_tools.py` -- 虚拟工具 `wbs` 的实现：子命令 registry（`help`/`get`/`list`/`create`/`update`/`cancel`/`complete`/`review`/`project.list`）+ 按会话种类过滤可见性（主会话只建/改，WBS 会话只关自己的 WI）+ `help` 渲染（总览 / 单命令用法含例子 / `help all`）+ 参数别名归一化（`seq`/`sequence_num`、`lane`/`channel`、`WI00423`≡`423`）+ 统一 `Error: …` 文案。`complete`/`review` 返回 `wi_closed` 让 run 直接结束。`create` 未指定 `project` 时，顶层 WI 加入调用会话所在项目（`ToolContext.project_id`）。
* `concurrency.py` -- `AutoSessionLimiter`：自动创建会话（subagent / WBS 会话）的全局并发闸门（配置 `max_auto_sessions`，默认 4）。`try_acquire()` 非阻塞供调度器 tick 使用，`acquire()` 阻塞供 subagent 排队；`yield_slot()` 让父会话等子 agent 时先归还自己的配额，避免死锁。
* `jsonio.py` -- `write_json_atomic()` / `write_text_atomic()`：`*.tmp` → fsync → `os.replace` → fsync 目录，`session.json`/`history.json`/`todos.json`/`projects.json` 全部走它，断电不会留下半个 JSON。
* `image_storage.py` -- 图片存储。`save_image` 把图片字节存到 `session_dir/images/<sha256前12位>.<ext>`，返回 `Image` 元数据；提供 MIME↔扩展名映射。供 `read` 工具读图片和用户上传图片复用。详见 `doc/product/vlm.md`。
* `config.py` -- 配置管理。首次运行自动从包内 `config_example/` 复制默认配置（仅 `config.yaml`）。
* `skills.py` -- Skill 发现与加载（Agent Skills 格式：`SKILL.md` + YAML frontmatter）。按优先级扫描：内置（`create-skill`，源码在包内 `builtin_skills/`，最低、磁盘同名可覆盖）→ `.agents`（`.agents/skills`、`~/.agents/skills`，跨工具共享、最高）→ trilobite（`.trilobite/skills`、`~/.config/trilobite/skills`、`skill_dirs`）→ opencode（`.opencode/{skill,skills}`）→ kimi（`.kimi-code/skills`、`$KIMI_CODE_HOME`）→ claude（`.claude/skills`），同名先到先得（`.agents` > trilobite > opencode > kimi > claude）；支持目录形式 `<name>/SKILL.md` 和平铺形式 `<name>.md`；`format_skill_listing` 渲染 `<available_skills>` 清单注入 system prompt（只含 name/description/path，正文由 `skill` 工具按需加载）。详见 `doc/product/skills.md`。
* `builtin_skills/` -- 内置 skill 的源码目录（标准 `<name>/SKILL.md`，随包分发，经 `skills.py` 的 `_load_builtin_skills` 加载，与磁盘 skill 同解析路径）。
* `prompts.py` -- 所有提示词的代码常量，硬编码不可配置：`SYSTEM_PROMPT`、`COMPACTION_PROMPT`（压缩摘要）、`SUBAGENT_ROLE_PREFIX` + `SUBAGENT_ROLE_PROMPTS`（explore/general 角色）、`IMAGE_READ_PROMPT`（VLM）。
* `file_access.py` -- 文件路径解析和安全检查（敏感文件过滤）。详见 `doc/product/file_access.md`。
* `file_ops.py` - 文件工具的实际磁盘操作层（read/write/edit/glob/grep 的实现，含行尾处理、diff、文件发现）：纯标准库、不依赖包内其它模块，既能被工具类在当前进程直接调用（沙箱关闭），也能作为脚本在 bwrap 内的系统解释器中运行（沙箱开启，见 `sandbox.py`）。文件发现：git 仓库用 `git ls-files` 尊重 .gitignore，否则 `os.walk` 跳过噪音目录；不依赖 ripgrep。
* `sandbox.py` - bubblewrap 沙箱：共享的 bwrap 参数构造（全盘只读 + 工作区/授权目录/session `/tmp` 可写 + GPU 设备透传）、可用性探测、`clean_env()`（剔除 venv/conda/PYTHON* 变量并滤掉 PATH 里的 venv 目录）、`system_python()`（沙箱 worker 用系统解释器），以及 `FileSandbox`（文件操作在进程内执行还是在沙箱 worker 中执行）。
* `projects.py` - 项目（session 分组）持久化：`projects.json`（与 session 目录同级）存储项目列表（id/name/working_dir/additional_dirs/created_at），提供增删查改与副目录查询（`update_project` 规范化副目录、`project_additional_dirs` 解析成员 session 的有效副目录）；session 归属通过 `session.json` 的 `project_id` 字段记录（subagent 继承父 session 的 project_id），删除项目只解除归属不删 session。项目副目录是给成员 session 额外增加的允许访问目录，写入 system 消息的 `<env>` 块。详见 `doc/product/projects.md`。
* `git_ops.py` - 文件管理器的 git 封装：`list_dir`（单目录条目 + porcelain 变更状态，被 ignore 目录不出现）、`list_branches`/`current_branch`、`show_base_content`（`git show <base>:<path>`，文件不在基线返回空）、`build_diff_rows`（difflib 全文件对比生成 DiffRow）。
* `tools/` -- 八个具体工具（均继承 `tools/tool.py`）：
  * `read.py` -- 读取文件（支持 start_line/limit_lines/limit_chars 分页）；`enable_vl` 时读图片存入 session images 目录并返回 `<image/>` marker。实际磁盘操作在 `file_ops.read_file`（沙箱开启时跑在沙箱 worker 里），write/edit/glob/grep 同理
  * `glob.py` -- 按文件名模式查找（尊重 .gitignore，按 mtime 倒序）
  * `grep.py` -- 正则搜索文件内容（content/files_with_matches/count 模式、上下文行、glob/路径过滤）
  * `edit.py` -- 精确字符串替换（行尾归一化检测、replace_all、上下文 diff）
  * `write.py` -- 整文件创建/覆盖/追加（overwrite/append，自动建父目录）
  * `bash.py` -- 执行 shell 命令（进程组 + reader 线程逐行流式输出，输出默认截断尾部 100 行/10k 字符；session 开启 `use_bwrap` 时套 bubblewrap 沙箱，工作区 + 授权目录外只读，被拒时附 `[sandbox]` 提示引导走 read 审批）
  * `todo.py` -- 任务列表管理（JSON 持久化在 session 目录 `todos.json`）
  * `skill.py` -- 按名加载 skill 的 SKILL.md 全文（`<skill_content>` 输出，含 base 目录说明）；调用时重新发现，会话中途新增的 skill 也可加载

## 前端 (`frontend/`)

Vue 3 + TypeScript，构建后输出到 `src/trilobite/static/`，由 FastAPI 直接 serve。

* `main.ts` -- 入口
* `App.vue` -- 根组件，布局 sidebar + chat + token bar；chat 上方的顶部状态条叠成一列（`.top-bars`：subagent 栏（返回父 session、类型标签、sealed 只读）、WBS 会话的 WI 横幅（点 WI 号码跳 WorkItems 详情）、sleep_until 挂起横幅，可同时出现）；permission/subagent_permission 审批横幅
* `store.ts` - 全局状态：sessions、chat items、SSE 订阅流处理（`init` 重建对话、事件驱动 isStreaming、断线自动重连）、subagent 状态、VLM 开关、`fs_changed` 触发的文件刷新 tick；session 列表 3s 轮询
* `api.ts` -- HTTP API 封装（会话 CRUD、消息/图片、mode、permission、revert、interrupt、stream 订阅等）
* `types.ts` -- TypeScript 类型定义（SSEEvent 联合、HistoryMessage、SubagentChild、DiffRow 等）
* `components/` -- ChatView（窗口化渲染长历史）、ChatInput（自适应 textarea、`/compact` 补全、图片粘贴上传）、SessionSidebar（会话列表 + 项目分组 + subagent 子树 + 可折叠信息面板（展开时含 model 行、`Use bwrap` 沙箱开关、授权目录、待审批请求；折叠后只剩 session / cwd / project，状态记在 localStorage）+ 文件管理器入口）、TokenBar、TurnBlock、ThinkingBlock（可折叠、活气泡 tail-f 跟随）、ToolEntry（task 工具显示 subagent 树、read 可折叠、diff 展示）、DiffView（分屏/统一双视图响应式切换）、UserMessage（编辑重发 revert、图片缩略图 + lightbox）、FileManager（文件管理器面板：查看/图片/diff/编辑视图，highlight.js 只读高亮，图片查看带缩放条与拖动平移，跟随 `fs_changed` 自动重载打开的文件）、FileTree（懒加载目录树，展开时按目录请求、git 状态徽章）、SessionCleanDialog（清理旧 session 的悬浮小窗：总占用统计 + 按最后活动时间批量删除）、ProjectConfigDialog（项目配置面板：名称 / 主目录 / 副目录增删）
* `utils/markdown.ts` -- Markdown 渲染（marked + GFM，LaTeX 占位符保护）
* `utils/mathjax.ts` -- 数学公式渲染（懒加载 vendored MathJax）

## Subagent

主 agent 通过虚拟 `task` 工具一次调用派生多个子 agent 并行运行（`asyncio.gather`），子 agent 上下文隔离、只拿主 agent 给的 prompt 不继承历史，结果聚合为 `<task_result>` 回填。Subagent 是**角色**非**模式**：`ExploreSubagentPermission`（只读）/ `GeneralSubagentPermission`（可编辑）派生时固化；子 agent 工具白名单不含 `task`，硬性限制单层嵌套。子 agent 是有界任务，以总结结束不再响应；可被用户 steering 或 interrupt（中断后立即产出总结退出）。侧边栏树状展示父子 session，子 agent 权限请求全局可见。详见 `doc/product/subagent.md`。

## Timer（sleep_until 定时挂起）

主 agent 的虚拟 `sleep_until` 工具把**当前会话**挂起到指定时间（相对时长 `+30m` 或绝对本地时间 `YYYY-MM-DD HH:MM` 两种格式，5 秒~365 天）。模型视角它是一个执行得特别慢的普通工具：调用**不产生结果**，结果延迟到唤醒时构造（文案标注准点/提前/迟到/被打断，携带当前时间）并插入本批 ToolResults，与兄弟调用的结果一起在唤醒后的第一个请求里交给模型——无合成 user 消息。同一批内 `sleep_until` 总是最后执行（稳定重排），挂起在其他调用完成后开始。本轮 run 结束（挂起零 token 消耗），到点由 `TimerService` 触发唤醒 run，模型在**同一上下文**续跑。挂起状态持久化在 `session.json` 的 `sleep_until` 字段，重启后重载、停机期间错过的唤醒立即补触发；延迟结果靠扫描历史定位（无内存态依赖）。挂起中的会话侧边栏显示蓝点（`has_sleep`）、排序置顶，顶栏有挂起横幅 + 立即唤醒按钮；**停止按钮保持可按**（按下即中断挂起——交付"已中断"工具结果、不启动唤醒 run，会话回到等待输入，与普通工具调用被停止同构）；用户发消息（含运行中 steer）即打断挂起、当轮响应，是否再睡由模型自决。仅主 agent 可用，subagent 与 CLI 不可用。取代已移除的定时 subagent（cron），旧规格存档于 `doc/product/archived/scheduled_subagent.md`。详见 `doc/product/timer.md`。

## VLM 图片输入

`config.yaml` 设 `enable_vl: true` 开启。开启后前端出现图片按钮（多选 + 粘贴 + 缩略图 + lightbox）；用户消息图片以元数据存于 `session_dir/images/`、作为 OpenAI 兼容 `image_url` content part 发送。`read` 工具读到图片时返回 `<image/>` marker 并把图片挂到触发该调用的 user 消息上，下轮 LLM 可见。关闭后新图片不保存、旧图片不进 LLM 请求但保留在持久化历史。仅主 session 显示按钮、运行中禁用。回复正文里写标准 markdown 图片（`![caption](/tmp/x.png)`，或项目里的 `![caption](docs/x.png)`）就能把会话里的图展示给用户：回合定稿时把回复引用的会话图片按内容哈希存档进会话 `images/`（`image_refs`，历史与导出因此始终显示当时那张图），前端渲染时命中的指向 `GET /api/sessions/{name}/images/<hash>.<ext>`，未命中的把不带 scheme 的路径改写成 `GET /api/sessions/{name}/fs/image?path=...`（`/tmp` 是会话 scratch，其余按工作区解析，与文件管理器的图片查看同一端点；`/api/*` 一律 `no-store`），系统提示词的 `IMAGE_REPLY_PROMPT` 告知模型可以这么写。正文图片按比例 cap 到所在框的一半（`max-width: 50%` + `max-height: 50vh`），点开看原图。详见 `doc/product/vlm.md`。

## 文件访问权限

`read`/`edit`/`write`/`glob`/`grep` 工具在 working_dir（存于 `session.json`）范围内操作；访问工作区以外路径时前端弹出权限请求横幅（Grant/Deny）。批准后目录加入 `additional_dirs` 并持久化到 `session.json`，重启保留。config 的 `allowed_dirs` 配置全局固定授权目录（所有会话生效、UI 不可移除，侧边栏灰色展示）。project 的副目录（`projects.json` 的 `additional_dirs`）对成员 session 及其 subagent 生效，也在 `<env>` 块列出、侧边栏灰色 `project` 标签展示。沙箱由 **session 级开关** `use_bwrap` 控制（侧边栏 `Use bwrap` 复选框，默认开启，存 `session.json`，旧 session 视为开启，subagent 继承父会话）：开启时 `bash` 与五个文件工具的磁盘访问都在 bubblewrap 内执行（文件工具经 `file_ops.py` 的系统解释器子进程），沙箱内仅工作区 + 授权目录（全局 + project 副目录 + 按会话）可写；关闭后全部直接访问宿主。沙箱子进程一律用净化后的环境（不继承 trilobite 的 venv）。敏感文件直接拒绝。详见 `doc/product/file_access.md`。

## 文件管理器

用户主动操作工作区文件的轻量 IDE 界面（仅主 session，sidebar 入口），与 agent 完全解耦：查看文件（highlight.js 高亮）、对比文件与指定 git 分支（默认 master，复用 `DiffView` 渲染 `DiffRow[]`）、textarea 编辑后直接落盘。文件树按目录懒加载（展开时请求 `fs/list`），git 仓库中被 ignore 的目录不出现，条目带 M/A/U/D 状态徽章。编辑保存不受 agent 运行状态限制，不产生对话历史、不走 permission 审批（用户操作，与终端改文件同语义）；路径统一走 `resolve_file_path` 边界检查，二进制/超 512KB/敏感文件拒绝。详见 `doc/product/file_manager.md`。

## 导出会话为网页

sidebar 信息面板 `Use bwrap` 那一行的右侧有 `Export HTML` 按钮（与 `Model Conf` 同款填色按钮，仅主 session 显示），点击即把当前 session 的**对话**（用户消息 + 图片、思维链、模型回答、工具调用与结果/diff）打包成 zip 下载。压缩包解压得到一个文件夹：`index.html` + `source/style.css` + `source/images/*`（页面只引用相对路径，纯静态、无脚本，折叠用原生 `<details>`）。导出完全在浏览器侧拼装：HTML 由 `utils/exportHtml.ts` 复用 chat 视图的 `renderMarkdown` 渲染，样式模板在 `utils/exportStyle.ts`，zip 由 `utils/zip.ts`（无第三方依赖，`CompressionStream('deflate-raw')` 压缩、无该 API 时按 store 方式写入）生成，图片字节经 `GET /api/sessions/{name}/images/{filename}` 取回。只包含对话内容，工作区文件、session `tmp/` 与 `agent.log` 都不进包。详见 `doc/product/export.md`。

## 清理旧 session

sidebar 标题行（主题切换旁边）的垃圾桶图标打开 `Session clean` 悬浮小窗：`Session file total disk usage` 每次打开窗口时由后端**子进程**异步统计（`GET /api/sessions/disk-usage`，未算完显示 `Calculating…`）；`Remove sessions older than: [数字][days|months]` 按最后活动时间（`history.json` mtime，回退 `created_at`）筛出 session，点 `Remove` 先弹不可逆转警告确认，确认后 `POST /api/sessions/cleanup` 批量删除（级联 subagent 子会话；运行中、`sleep_until` 挂起中、WBS lane 而 WI 未完成的跳过）。详见 `doc/product/session_clean.md`。

## 上下文压缩

Token 超过 `compaction_trigger_ratio` 阈值时触发压缩：插入 `CompactMarker`（无内容裁剪标记）+ 重建的 SystemMessage，`get_api_messages` 从最后一个 marker 之后取消息发给 LLM，marker 之前仍在 `history.json` 供前端展示（前端历史与 API 上下文分离，不丢消息）。提示词采用 kimi 风格的第一人称 handoff note。TODO 列表自动附带，不转录。详见 `doc/product/compact.md`。

## 配置 (`src/trilobite/config_example/`)

* `config.yaml` -- `model`、`api_key`、`api_url`、`reasoning_effort`、`max_context_tokens`（上下文窗口）、`max_tokens`（单次输出上限）、`log_level`、`compaction_trigger_ratio`、`enable_vl`、`host`（服务监听地址，默认 127.0.0.1 仅本机可访问）、`port`（服务监听端口）、`skill_dirs`（额外的 skill 搜索目录，相对路径基于工作目录，支持 `~` 展开）、`allowed_dirs`（全局固定授权目录，所有会话默认可访问，不走权限审批、UI 不可移除，支持 `~` 展开、相对路径基于各会话工作目录解析）、`max_stream_retries`（单回合 LLM 流式请求最大尝试次数，含首次，默认 10：任意 HTTP 错误/流无完成信号断开/空完成（无正文无工具调用）都丢弃部分输出重发，详见 `doc/product/llm_transport.md`）

提示词（系统提示词、压缩摘要、subagent 角色）不在配置里，而是硬编码在 `src/trilobite/prompts.py`，不可配置。

# 构建

一条命令打包成 pip 包（先构建前端，再打 wheel/sdist）：

```bash
./build.sh
```

`build.sh` 做三件事：

1. `frontend/scripts/fetch-material-icons.sh` -- 确保 Material Symbols 图标子集字体就位（`frontend/public/vendor/material-symbols/`，gitignore 的生成物；缺失或与 `public/icons.json` 不匹配才去 Google Fonts 抓取并子集化，全量字体缓存在 `~/.cache/trilobite/material-symbols/`，指纹一致时整步跳过）。必须在 `npm run build` 之前跑，否则 vite 拷贝的 `public/` 里没有字体，装出来的包不带图标。
2. `cd frontend && npm ci && npm run build` -- 前端产物输出到 `src/trilobite/static/`（vite `outDir` 配置），含 `assets/`、`mathjax/`、`vendor/` 等；构建后校验图标字体确实在 `static/vendor/material-symbols/` 里。
3. `uv build` -- 生成 sdist + wheel 到 `dist/`（`trilobite_code-<ver>-py3-none-any.whl` 和 `.tar.gz`）。

## 数据文件如何进包

`src/trilobite/static/` 被 `.gitignore` 忽略且不在 git 追踪中，所以**不能**依赖 `include_package_data` 的 VCS 机制（会漏掉 static）。改用：

* `MANIFEST.in` 的 `recursive-include` 把 `src/trilobite/static/` 和 `src/trilobite/config_example/` 塞进 sdist（纯文件系统 glob，不读 `.gitignore`）。
* `pyproject.toml` 设 `include-package-data = true`，wheel 从 sdist 构建时一并带上这些数据文件。

`config_example/` 在包内（`src/trilobite/config_example/`），`config.py` 用 `Path(__file__).parent / "config_example"` 定位，`server.py` 同理用 `__file__` 定位 `static/`，所以装进 site-packages 后路径天然正确，后端代码无需感知安装位置。

## 安装与运行

```bash
uv tool install dist/trilobite_code-1.1.2-py3-none-any.whl
trilobite   # entry point，启动 uvicorn（默认 127.0.0.1:2345）
```

首次运行会从包内 `config_example/` 把默认配置 seed 到 `~/.config/trilobite/`。

# 风格和注意事项

## 项目管理

注意：
* 永远从远程更新master，基于最新的origin/master开分支，不要在master分支中编写代码。
* 开发时，在你的/tmp中创建git worktree目录，不要动主目录，否则可能会影响其它session的工作！
  - 阅读你worktree中的代码，不要阅读项目文件夹的代码，避免受到其他session干扰！
* 一般来说我用trilobite开发trilobite，所以你其实就运行在这个trilobite里面，这个进程占据了2345端口，当功能开发完后你可以叫我来重启进程。
* gh已经配备，可以查看github的issues和PRs。
* 编辑完成后，记得创建github PR。

流程：
* 进行任何修改前，扫描产品文档`doc/product`
* 进行修改前，先拉最新的master分支，然后专门的特性分支
* 修改后，如果流程发生变更，记得更新产品文件：每次修改agent的工作方式后，需要在`doc/product`的相应文件中说明
* 更新完功能后，修改pyproject.toml中包版本的第三个数字。比如当前是1.1.2，那就改为1.1.3。注意，版本号需要相对于最新版master进行bump，避免一个PR内多次bump。
* 完成后提交PR

## 反模式

一些常见错误做法。

* 凭空否定
  * 常见问题：当删除某一功能时，虽然移除了代码，但是留下了注释或者在文档里面说“aaa不是bbb”，“删去了xxx功能”，或者“之前是xxx，现在是xxx”
    * 错误范例，当移除subagent的最大步数限制时增加了注释：`src/trilobite/agent.py ： No step cap at all: subagents are never killed mid-work; runs end when the model stops calling tools.`
  * 正确做法：当前删除某一功能时，将相关代码路径、注释、文档清理干净，就像它从未存在过一样。

## 发布release

一般用户在github上合并PR到master后会需要发布release。

1. git checkout master && git pull，就应该能看到分支合并了
2. 基于master分支全量构建
3. gh上传构建产物发布release
4. 询问用户是否安装新版

## 后端

* 3.3后的现代python不应该用__init__.py
* 全篇采用绝对引用`from src.trilobite.xxxx import yyyy`，禁止使用相对引用

## 后端测试

用 `pytest`（dev 依赖在 `pyproject.toml` 的 `[dependency-groups] dev`，`uv sync` 装上；跑 `.venv/bin/python -m pytest`）。配置在 `[tool.pytest.ini_options]`：`asyncio_mode = "auto"`，async 测试直接写 `async def test_xxx`。

* 测试放在仓库根 `test/` 目录，**目录结构镜像 `src/`**：`src/trilobite/agent.py` → `test/src/trilobite/test_agent.py`，`src/trilobite/tools/read.py` → `test/src/trilobite/tools/test_read.py`。一个源文件一个测试文件。
* 被测试文件里的**每个类对应一个测试类** `Test<ClassName>`（去掉下划线前缀，如私有类 `_Foo` → `TestFoo`）；模块级函数归入最相关的测试类。
* 测试只锁**行为**：优先通过公共 API 与 SSE 事件断言，不依赖内部方法的所在位置，这样拆分/重构后测试不需要改。必须碰的内部 seam（`agent._permission`、`agent._task`、`agent._token_count` 等）集中放在测试文件顶部的辅助函数里。
* **禁止联网**：共享夹具都在 `test/conftest.py`（`config` / `make_agent` / `llm` / `no_implicit_tmp`），测试替身与事件辅助在 `test/helpers.py`（`FakeLLM` 脚本化 SSE 回复、`FakeTimerService`、`run_and_collect`、`wait_for_event`、`wait_for_idle`）。`llm` 夹具把 `httpx.AsyncClient` 换成 `FakeLLM` 的 mock transport，所以被测代码新建的每个 agent（含 subagent）都走它，请求体全部记录在 `llm.requests` 里可断言。
* 修改后端行为时同步更新/新增对应测试类里的用例；回归用 `uv run pytest`。

## 前端

* 不要去整个读取那些编译出来的js文件，超级大，会耗尽上下文

## 产品文档

* 产品文档描述最终事实，而不要描述变更过程。参见`反模式`
