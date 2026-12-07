# CLI 模式（命令行交互）

> 状态：**实现规格**。本文是 CLI 模式的产品规格，据此实现。

## 一、概述

Trilobite 有两种交互界面：web（TCP + Vue 前端 + SSE）与命令行（`-t` 新建会话 / `-c` 续接当前目录最新会话）。CLI 以**命令执行目录**作为会话的 working dir，提供**类 bash** 的行式 REPL 界面（不是 opencode 那种 ncurses 全屏 TUI）。

CLI 是**本地服务器的客户端**，不是第二个 agent 宿主：会话（agent 实例、运行中的 run、subagent、timer、历史）只存在于服务器进程里，终端与浏览器共享同一份状态。终端经配置目录下的 **unix socket**（`~/.config/trilobite/trilobite.sock`）连接服务器；本机没有服务器时，CLI 会后台 fork 一个再连接。

核心价值：在终端里快速起 / 续一个 coding agent 会话，无需开浏览器；同时它与 web 端是同一个会话——浏览器能看到终端的 run，终端能看到浏览器发起的 run，CLI 退出后 run 仍在继续。

### 设计原则

- **单一事实来源**：agent 只在服务器进程里跑。CLI 通过 HTTP（unix socket）+ SSE 驱动它，与前端用的是同一套端点、同一套事件，因此不存在「两个进程各建一个 agent 抢写同一个 `history.json`」的问题。
- **复用，不重写**：CLI 的事件渲染、权限提示、Ctrl+C 处理只按 `StreamBroker` 事件（== SSE 事件）写一份，与前端语义对齐。
- **类 bash，非 TUI**：行式输入输出，不接管全屏、不画边框面板、不做 ncurses。输出和输入在同一行流上自然流动，能 pipe、能滚动。
- **颜色区分语义**：用 ANSI 颜色区分不同信息源，不靠框线布局。

### 范围

- ✅ `trilobite -s` 启动 web 服务器（默认，无参等价于 `-s`）。服务器同时监听 TCP（浏览器）与 unix socket（CLI）。
- ✅ `trilobite -t [working_dir]` CLI 新建会话，working dir = 指定目录或 cwd。
- ✅ `trilobite -c` 续接当前目录（cwd）最新的会话；无历史会话时退化为新建。
- ✅ 本机没有服务器时后台 fork 一个（分离进程组，CLI 退出后继续服务）。
- ✅ 类 bash REPL：输入消息 -> agent 运行 -> 流式输出 -> 输入下一条。
- ✅ 彩色输出（见第四节）。
- ✅ inline diff 渲染（复用 web 端 inline 版本的 diff 行结构）。
- ✅ readline 行编辑：退格 / 方向键 / 行首行尾等编辑交给 readline（`import readline`），不依赖内核 cooked 模式。
- ✅ `/stop`：仅在 IDLE 时提示「未运行」（运行中不读 stdin，要中断用 Ctrl+C）。
- ✅ 权限请求：交互式 y/n 提示。
- ✅ `/exit`、`/quit`、Ctrl+D 退出。
- ✅ Ctrl+C：RUNNING 时中断当前 run 回 IDLE，IDLE 时退出 CLI。

### 不做的事（non-goals）

- ❌ **Markdown 解析**：终端原样输出纯文本，不做 Markdown / 代码块 / 公式渲染。
- ❌ **运行中 steering（中途引导）**：bash 语义--前台命令运行时不读输入，要中断就 Ctrl+C。改用 readline 的 `input()` 后无法在运行中多路复用 stdin。
- ❌ **命令补全**：readline 已接入，但不做 Tab 补全。
- ❌ **subagent 交互**：不切换 / 查看子 session、不单独中断某个 subagent。subagent 自然跑完，或由 Ctrl+C（`cancel`）连带取消。subagent 的内部 thinking / 工具调用**不**在 CLI 主界面展示，只展示「启动 / 退出」两行（见第六节）。
- ❌ **历史回显**：`-c` 续接时终端**不回显**历史消息（只显示一条 `resumed` 提示，从当前继续）。完整历史仍可在 web 端查看。
- ❌ **睡眠期间的输出**：会话被 `sleep_until` 挂起后，CLI 本轮 run 结束即回到提示符；唤醒后的 run 输出只在 web 端可见（CLI 每轮 run 一条 SSE 订阅，见第三节）。
- ❌ **ncurses / 全屏 TUI**：不接管终端、不做分屏面板。

## 二、入口与启动

### 命令行

```
trilobite                # 启动 web 服务器（默认，等价于 -s）
trilobite -s             # 启动 web 服务器
trilobite -t             # CLI 新建 session，working dir = cwd
trilobite -t <dir>       # CLI 新建 session，working dir = <dir>
trilobite -c             # CLI 续接当前目录最新的 session
```

`src/trilobite/main.py:main()` 用 `argparse` 解析参数，`-s` / `-t` / `-c` 互斥：

| 参数 | 说明 |
|---|---|
| `-s`, `--server` | 启动 web 服务器（默认） |
| `-t`, `--cli` | CLI 新建 session |
| `-c`, `--continue` | CLI 续接当前目录（cwd）最新的 session |
| `[working_dir]`（位置参数，可选） | `-t` 模式的 working dir，默认 cwd；`-c` 忽略，固定用 cwd |

无参等价于 `-s`。入口模块 `main.py` 只做参数解析与分发，并按需 **lazy import**：`-t`/`-c` 只 import `cli.py`（httpx + config，约 0.5s），不 import `server.py`（FastAPI / uvicorn / agent，约 1.2s）——后者的导入时间会直接加到 CLI 的启动时间里。

### `-t` / `-c` 的启动流程

1. `init_config()` 加载配置（与 web 模式共用 `~/.config/trilobite/config.yaml`）。
2. **探测本地服务器**，按顺序两组传输：
   - unix socket：`get_socket_path()` = `<config>/trilobite.sock`（路径能否用由 OS 决定，见「服务器的监听」）。
   - TCP：`http://<config.host>:<config.port>`（通配监听地址改探 `127.0.0.1` / `::1`）。这是**回退**：兼容只监听 TCP 的旧版服务器。
   每组的探测是 `GET /api/version`（带 `Cookie: trilobite_token=<access_token.txt>`，**单次 timeout 0.6s**）。
   - 200 且返回 `version` -> 已有服务器，直接用（优先 unix socket）。
   - 连接失败 / 超时 -> 视为没有服务器，进入第 3 步。
   - 401 -> 对方是 Trilobite 但 token 不匹配（`access_token.txt` 被重置或用别的配置目录启的），报错退出。
   - 其他响应 -> 端点被别的程序占用，报错退出。
3. **fork 服务器**：`Popen([sys.executable, "-m", "src.trilobite.server"], start_new_session=True, stdin=DEVNULL, stdout/stderr -> <config>/server.log)`。`start_new_session=True` 让它脱离 CLI 的会话与进程组：CLI 退出、终端 Ctrl+C 都不会杀它，后续 `-t`/`-c` 与浏览器直接复用。`cwd` 设为 `~`、`PYTHONPATH` 指向包根，避免绑在 CLI 的临时目录上。
4. **等就绪**：每 50ms 重新探测上面两组传输（先 unix socket），拿到 200 即返回。子进程提前退出则报错并打印 `server.log` 尾部；超过 `SERVER_START_TIMEOUT`（20s）报超时。
   - 探测超时必须是**短**的（0.6s）且「连不上」要立刻失败（本地 socket / 回环 TCP 都是瞬时 ECONNREFUSED），否则「先干等 timeout 再启动服务器」的观感会非常差。
   - 实测：热启动（连已有服务器）约 0.6s；冷启动（含 fork + 服务器监听就绪）约 2.6s，其中约 2s 是服务器自己的启动时间。
5. **定位会话**：
   - `-t`：`POST /api/sessions`（`name` = 目录名、`working_dir` = 绝对路径）。
   - `-c`：`GET /api/sessions`，过滤掉 subagent session（`subagent_type` 非空）与 `mode ∈ {chat, group}`，匹配 `Path(working_dir).resolve() == cwd`（只认绝对路径 working_dir），按 `updated_at`（`history.json` mtime，回退 `created_at`）取最新；无匹配则 `POST /api/sessions` 新建（`-c` 因此退化为新建）。
6. 打印横幅后进入 REPL 主循环。取到 token 后把它设为 httpx client 的默认 `Cookie` 头，后续所有请求（sessions / message / permission / cancel / stream）共用。

CLI 进程内不实例化 `Agent`，也不直接读写 `history.json`；会话的加载、模型回退、`additional_dirs` 与 token 计数恢复全部由服务器侧的 `_get_or_create_agent` 完成。

### 服务器的监听

`-s`（以及 CLI fork 的服务器）同时建两个监听：

| 监听 | 用途 |
|---|---|
| TCP `host:port` | 浏览器 / 前端 |
| unix socket `<config>/trilobite.sock` | CLI（`-t` / `-c`） |

socket 文件权限 `0600`（同一用户才可连接；API 仍受 token 中间件保护）。服务器启动时把自身 pid 写进 `<config>/trilobite.pid`（记录 socket 归属），正常退出时在 `finally` 里删除这两个文件。`server.log` 只会出现在「服务器由 CLI fork」的场景，内容是该服务器的 stdout/stderr。

路径能不能用**由 OS 说了算**，代码不预先假设（Linux 上 `sun_path` 只容 108 字节，深 `XDG_CONFIG_HOME`、目录不可写、平台不支持 `AF_UNIX` 都可能失败）：服务器直接 `bind`，失败时打印一行 `! unix socket unavailable (...)` 并退回只监听 TCP；CLI 的 socket 探测失败（连接被拒 / 路径不可用）后自动探测 `host:port`。两端都不做长度之类的预判，出一条路就走一条。

### 残留的 socket / pid 文件（关机、崩溃）

服务器的进程随时可能**不做清理**就消失，这是正常情况而不是异常：

- 桌面自启动（登录时在终端里拉起 `trilobite`）的服务器，关机时一般不会被手动关闭，systemd / 桌面会话直接发 `SIGTERM` 乃至随电源一起消失；
- `kill -9`、崩溃、容器被销毁。

两处都会留下 `trilobite.sock` 与 `trilobite.pid`。CLI **自己不动这些文件**，恢复只发生在服务器启动时（`_claim_socket`），因此「关机后第一次开终端」与「自启动的服务器启动」走的是同一条路径：

| 场景 | 表现 | 处理 |
|---|---|---|
| 关机 / 崩溃 / `kill -9` 后首次 `-t`、`-c` | 探测 unix socket 直接 `ECONNREFUSED`（瞬时，不等 timeout）-> 判定「没有服务器」 | fork 一个服务器；它启动时清掉残留文件并重新监听，CLI 照常进入 REPL |
| 关机 / 崩溃后自启动的服务器 | 同一次开机后第一次启动，残留文件还在 | `_claim_socket` 清掉残留文件后正常监听，无需人工干预 |
| 重启后 pid 文件里的 pid 被无关进程复用 | pid「活着」，但那个进程不是服务器 | 以 **socket 能否连接**为准（有监听才算活服务器），仍按残留处理 -> 照常启动 |
| 已有一个活着的服务器 | socket 能连上 | 拒绝启动第二个实例并打印 `✗ another Trilobite server is already listening on <socket> (pid <n>)`，提示停掉它或（确认是残留时）删除 socket 文件 |
| 残留文件与活服务器并存（如改了配置端口又起一个） | socket 能连上 | 同上，绝不抢占活服务器的 socket |

判定规则：**socket 是否可连接是唯一事实来源**，pid 文件只用于报错提示与「只删除属于自己的文件」（清除残留时不看 pid 是否活着——重启后 pid 复用是常态，靠 pid 判断会把正常的启动挡在外面）。连接返回 `ENOENT` / `ECONNREFUSED` / `ENOTSOCK` 都视为残档可删；只有接受连接（或 accept 队列满 `EAGAIN`）才算活服务器。若 `unlink` 因权限失败，随后的 `bind` 会以 `✗ cannot create unix socket …` 报错，不会静默假装成功。

CLI 一侧的探测同样受益：残留 socket 的连接失败是**瞬时**的，不会拖慢冷启动（见第二节的启动时序）。

> 启动横幅：第一行 `Trilobite <version>`（与 web 启动横幅共用 `src/trilobite/version.py` 的 `get_version()`），然后一行 `# server unix:<socket>`（或 `http://host:port` 回退时），最后一行 banner 提示（`# resumed · <name> · <working_dir> · Ctrl+C interrupts / /exit quits`）。fork 了服务器时在横幅前额外打印两行 dim：`# started server in background (log <config>/server.log)` 与 `# web UI: http://host:port/?token=<token>`。

## 三、交互模型：状态机

CLI 是一个两状态循环：

```
        ┌──────────────────────────────────┐
        │  IDLE（空闲，等待输入）            │
        │  readline input() 读一行（蓝色 ❯） │
        └──────────────────────────────────┘
          │ 输入消息（非命令）
          │ backend.send(text) ─────────────────┐
          ▼                                      ▼
        ┌──────────────────────────────────┐
        │  RUNNING（运行中）                 │
        │  只消费事件队列并渲染：            │
        │    事件 -> 渲染                    │
        │    Ctrl+C -> cancel 回 IDLE       │
        │  （不读 stdin，无 steering）       │
        └──────────────────────────────────┘
          │ 收到 done/cancelled/error/interrupted
          └──────────────────────────────────┘
          ▼
        回到 IDLE
```

### IDLE 状态

用 `input()` 读取一行（`import readline` 后退格/方向键/行编辑由 readline 处理，不再依赖内核 cooked 模式）。提示符为蓝色 `❯ `，其 ANSI 码用 readline 的 `\001..\002` 标记包裹，避免光标位置算错：

| 输入 | 行为 |
|---|---|
| 空行 | 重新提示（忽略） |
| `/stop` | 未运行，打印 dim `(not running)` |
| `/exit`、`/quit` | 退出 CLI |
| Ctrl+D（EOF） | 退出 CLI |
| Ctrl+C | 退出 CLI |
| 其他非空 | `await backend.send(text)`，进入 RUNNING |

**人类输入蓝色**：IDLE 时无并发输出，输入回车后用 ANSI 把该行重渲染为蓝色（终端先以默认色回显，回车后 `\033[A\033[2K` 上移清行，重写蓝色 `❯ <text>`）。仅 IDLE 做此重渲染（无并发，安全；单行输入假设）。

### RUNNING 状态

进入 RUNNING 后，**只消费事件队列**，不读 stdin（无 steering、无 `/stop`）。循环 `await queue.get()` 取事件渲染：

- **事件**：渲染（见第四节）。`permission_request` / `subagent_permission_request` 时 agent 阻塞等待决议、无并发输出，直接 `input()` 读 y/n 再 resolve（见第五节）。`done` / `cancelled` / `error` / `interrupted` 时结束本 run，回 IDLE。
- **Ctrl+C（SIGINT）**：由 `loop.add_signal_handler(signal.SIGINT, backend.cancel)` 处理，消费者继续从队列取到 `cancelled` 终结事件后回 IDLE（不退出）。`backend.cancel()` 是 fire-and-forget 的 `POST /cancel`。

RUNNING 期间**不显示提示符**（类 bash：命令运行时不显示新提示），也**不读 stdin**（要中断就 Ctrl+C）。

> **为什么用 readline `input()` 而非常驻 reader 协程**：早期实现用 `loop.connect_read_pipe` + `asyncio.StreamReader` + 一个 `stdin_pump` 协程把 stdin 行塞进队列，RUNNING 用 `asyncio.wait` 多路复用事件 / stdin / Ctrl+C--这支持运行中 steering，但 stdin 仍处于内核 cooked 模式，退格/方向键在部分终端失效并出乱码控制字符（issue #40）。改用 `input()` 后 readline 接管终端（raw 模式 + 自身编辑器），退格/方向键/历史正常工作。代价是 `input()` 是同步阻塞调用、无法在运行中多路复用 stdin，故放弃 steering。IDLE 期间 `input()` 阻塞事件循环无妨（无其他 task 在跑）。Ctrl+C 的处理分两种：IDLE / 权限提示时由 Python 默认 SIGINT handler 抛 `KeyboardInterrupt`（`input()` 可捕获）；RUNNING 时由 `loop.add_signal_handler(SIGINT, backend.cancel)` 回调处理（事件循环在跑，回调能执行）。注意权限提示的 `input()` 期间需临时 `remove_signal_handler` 切回默认 handler，否则 Ctrl+C 会被吞--readline 只调用已安装的 Python 信号 handler，而 asyncio 的 handler 仅排一个 loop 回调，在 `input()` 阻塞事件循环时无法执行。

### 每个 run 一条 SSE 订阅

CLI 不为整个进程维持一条长连接，而是**每轮 run 开一条独立的 SSE 订阅**：

1. `GET /api/sessions/<id>/stream`（后台 task 读 SSE 行，`data: ` 行解析为事件入队，`: keepalive` 注释行丢弃）。
2. 收到首个 `init` 事件后 `POST /api/sessions/<id>/message`。
3. 消费事件直到终结事件，随后结束订阅。

broker 会把**当前 run 已缓冲的事件**回放给新订阅者（`init` 快照 + 回放缓冲），所以「先订阅后发消息」和「发消息前已经开始运行」都不丢事件；同时 IDLE 期间不会有遗留事件堆积到下一轮。会话正在被别的客户端（web）跑时 `POST /message` 变成 steering，CLI 只是继续看这一轮直到终结。

流中途断开时自动重连（最多 3 次，间隔 0.5s，重连前置一条 `status` 横幅 `connection lost, reconnecting…`）；仍失败则合成一条 `error` 事件结束本轮，CLI 回 IDLE，服务器上的 run 不受影响。订阅首包 15s 内未到达视为连接失败（抛错回 IDLE）。

### 退出

`/exit`、`/quit` 或 Ctrl+D：若正在运行先 `cancel()`，等待 run 收尾，然后退出进程。不做额外清理（session 历史已落盘）。fork 出的服务器**不随 CLI 退出**，留在后台供下次 CLI / 浏览器复用。

## 四、事件渲染与配色

CLI 消费事件队列，对每个事件按下表渲染。颜色仅在 stdout 是 tty 时启用（`sys.stdout.isatty()`），否则纯文本。

### 配色总表

| 信息源 | 颜色 | 说明 |
|---|---|---|
| 人类输入 | **蓝色** | IDLE 提示符 `❯ ` 与输入文本 |
| 思维链（thinking） | **灰色**（`#6e7681`） | reasoning 增量 |
| LLM 正文（text） | **白色** | 模型回复正文增量 |
| 工具调用 | **橘色** | `tool_start` 一行（`[<tool>: <args>]`，与 web 同色 `#ce9178`） |
| 工具输出 | **白色** | bash 实时输出 / 工具结果 |
| diff 新增行 | **绿色** `+` | inline diff |
| diff 删除行 | **红色** `-` | inline diff |
| diff 上下文 | **dim 灰** | inline diff 未改动行 |
| subagent 启动/退出 | **dim 灰** | 多行 |
| 错误 | **红色** | error 事件 |
| 状态/压缩 | **黄色 dim** | status / compact 横幅 |
| token 用量 | **dim 灰** | usage 事件，一行 |

> 「白色」：工具输出（`tool_output` / `tool_result` 正文）用 `\033[37m` **强制白色**（用户终端默认前景色各异，不依赖默认）；LLM 正文（`text`）沿用终端默认前景色。

### 逐事件渲染

| 事件 | 渲染 |
|---|---|
| `init` | 跳过（每轮订阅都会收到；历史不在终端回显） |
| `user` | 跳过（人类输入已由输入侧显示，避免重复） |
| `turn` | 跳过 |
| `thinking` | 流式原样追加，灰色（`#6e7681`） |
| `text` | 流式原样追加，白色 |
| `tool_stream` | 跳过（工具调用在 `tool_start` 时一次性显示完整参数，不逐字符流式） |
| `tool_start` | 一行橘色 `[<tool>: <args>]`。见下「工具调用格式」 |
| `tool_output` | 逐行流式追加（bash stdout/stderr），白色，每行末补 `\n` |
| `tool_result` | 见下「工具结果渲染」 |
| `usage` | 一行 dim：`Tokens: <N> / <max> (<pct>%)`（与 web 端 TokenBar 同格式，千分位逗号 + 百分比） |
| `status` | 横幅，黄色 dim |
| `turn_restart` | 跳过，仅重置流式分段标记（重试的流重新从 thinking 开始） |
| `compact` | 横幅 `── context compacted ──`，dim |
| `sleep_start` | 横幅 `── sleeping until <mm-dd HH:MM:SS> ──`，dim |
| `sleep_end` | 横幅 `── sleep ended ──`，dim |
| `subagents` | 每个 child 一行 `agent: <desc> started`，dim |
| `subagent_state` | 一行 `agent: <desc> exited (state)`，dim |
| `permission_request` | 交互提示（见第五节） |
| `subagent_permission_request` | 交互提示（见第五节） |
| `done` | 不渲染，仅结束 RUNNING 回到 IDLE |
| `cancelled` | 一行 dim `── cancelled ──` |
| `interrupted` | 一行 dim `── interrupted ──` |
| `error` | 一行红色 `✗ <text>` |

### 行状态管理

流式事件（`thinking` / `text` / `tool_output`）按增量追加，可能不含行尾换行。渲染器维护一个「是否处于行首」标记：

- 追加增量时直接写，更新标记（依增量是否以 `\n` 结尾）。
- 遇到块式事件（`tool_start` / `tool_result` / `subagents` / `done` 等）时，若不在行首，先补一个 `\n`，保证块式内容独占行。
- **思维链与正文分行**：渲染器记录上一段流式类型；`text` 到来时若上一段是 `thinking` 且不在行首，先补 `\n`，使正文另起一行（思维链已自带行尾换行则不重复补）。

### 工具调用格式（`tool_start`）

橘色（`#ce9178`，与 web 端 `ToolEntry` 标签同色）的 `[<tool>: <args>]`，格式与 web 端 `label` 一致：

| 工具 | 格式 |
|---|---|
| `bash` | `[bash: <command>]` |
| `read` | `[read: <filename>]` |
| `edit` | `[edit: <filename>]` |
| `write` | `[write: <filename>]` |
| `glob` | `[glob: <pattern>]`（有 `path` 时附 ` in <path>`） |
| `grep` | `[grep: <pattern>]`（有 `glob`/`path` 时附 ` (<glob>)` / ` in <path>`） |
| `TodoList` | `[TodoList]` |
| `task` | `[task: <n> subagent(s)]` |

### 工具结果渲染（`tool_result`）

| 工具 | 渲染 |
|---|---|
| `edit` | **inline diff**（`diff` 字段），跳过 `result` 摘要文本 |
| `bash` | 跳过正文（`tool_output` 已实时流式输出过）；若 `result` 含 `[exit code: N]` 且 N≠0，补一行红色 exit code |
| `task` | 跳过（subagent 启动/退出已由 `subagents` / `subagent_state` 事件展示，聚合 `<task_result>` 结论不打印） |
| `read` / `grep` / `glob` / `write` / `TodoList` | 原样输出 `result` 文本，白色 |
| 其他 | 原样输出 `result` 文本 |

### Inline diff

复用 web 端 inline（unified 单列）版本的 diff 行结构。后端 `tool_result.diff` 是 `[{type, old, new, text}]`，`type ∈ {equal, added, removed}`。CLI 逐行渲染：

| type | 前缀 | 行号 | 颜色 |
|---|---|---|---|
| `equal` | ` ` | `new`（或 `old`） | dim 灰 |
| `added` | `+` | `new` | 绿色 |
| `removed` | `-` | `old` | 红色 |

每行格式：`<行号> <前缀> <text>`。无需任何配对 / 重组逻辑（这正是 inline 比 split 简单之处）。

## 五、交互式提示（权限）

两种事件需要用户当场回答：

| 事件 | 提示 | 解析 |
|---|---|---|
| `permission_request` | `path`、`tool`、`message` | `POST /api/sessions/<id>/permission {approved}` |
| `subagent_permission_request` | `child_description`、`path`、`tool` | 同上（权限落在父 session 上） |

### 提示的串行性

这些事件发生时 agent 正阻塞等待决议（`_permission_event.wait()`），期间不会有其他输出流，提示能干净地显示。此时 RUNNING 消费者暂停在事件循环上，直接用 `input()` 同步读 y/n -- 无并发输出竞争，天然串行。

权限提示的 `input()` 期间 RUNNING 的 `loop.add_signal_handler(SIGINT, backend.cancel)` 仍挂着，但该 handler 在 `input()` 阻塞事件循环时无法执行（Ctrl+C 会被吞）。故提示前临时 `remove_signal_handler(SIGINT)` 切回 Python 默认 handler（Ctrl+C 抛 `KeyboardInterrupt` -> `backend.cancel()`），提示结束后再 `add_signal_handler` 装回（见第三节）。

提示格式（黄色）：

```
⚠ <message>
   path: <path>   tool: <tool>
Allow? [y/N] 
```

默认 N（拒绝）。`y` / `yes` 批准。批准后路径加入 `additional_dirs` 并持久化（与 web 端一致）。

## 六、Subagent 展示

CLI 主界面**只订阅主 session 的事件**。子 agent 跑在自己的 broker 上，其内部 thinking / 工具调用**不会**推到主界面（与 web 端一致：主界面只通过 `subagents` / `subagent_state` 两个事件感知子 agent）。

因此 CLI 对 subagent 的展示就是两行式：

```
agent: <description> started        ← subagents 事件（每个 child 一行）
agent: <description> exited (state)  ← subagent_state 事件
```

`subagents` 事件的 children 带 `description`，`subagent_state` 事件只带 `session`，渲染器维护 `session -> description` 映射（从 `subagents` 事件建立）以补全退出行的描述。

- Ctrl+C（`cancel()`）会取消主 agent 并连带取消所有 subagent（硬停，无总结），与 web 端主 session stop 按钮一致。
- 不支持切到子 session 查看、不支持单独中断某个 subagent（non-goal）。

## 七、会话与持久化

- `-t` 新建 session；`-c` 续接当前目录最新的 session（无则新建）。session 目录在 `~/.config/trilobite/sessions/<uuid>/`。
- `history.json`、`session.json`、`agent.log` 照常写入（与 web 模式完全一致）。因为会话就在服务器进程里跑，CLI 跑出的 session 立刻出现在 web 端侧边栏，能看到实时状态；CLI 退出、终端断开都不影响运行。
- `session.json` 不额外维护时间字段；「最新 session」按 `history.json` 的 mtime（最后一次存盘时间）排序，回退 `created_at`（CLI 用 `GET /api/sessions` 的 `updated_at`，与 web 侧边栏同源），web 与 CLI 的所有活动都自动反映。续接时服务器加载 `history.json` 保持上下文，但终端不回显历史。

## 八、实现位置

| 文件 | 改动 |
|---|---|
| `src/trilobite/main.py` | **新增**。`trilobite` 入口：`argparse` + 分发（`-t`/`-c` lazy import `cli.py`，`-s` lazy import `server.py`）。独立成模块是为了让 CLI 模式不付 FastAPI/uvicorn 的导入时间（约 1.2s）。 |
| `src/trilobite/cli.py` | CLI 入口 `run_cli(working_dir, resume)`、服务器探测 / fork / 就绪等待、会话定位、`ServerBackend`（HTTP + SSE）、REPL 主循环、`Renderer`、配色常量、工具调用/diff 格式化、交互提示。全部 async，跑在 `asyncio.run` 上。 |
| `src/trilobite/server.py` | `main()` 只负责启动服务器：TCP + unix socket 双监听（`uvicorn.Config.bind_socket()` + `_bind_uds`，`Server.run(sockets=[...])`），shutdown 时删除 socket 文件。参数解析与模式分发已移入 `main.py`。 |
| `src/trilobite/config.py` | `TOKEN_FILE` / `AUTH_COOKIE` / `SOCKET_FILE` 常量与 `get_socket_path()`（含 `AF_UNIX` 长度检查），服务器与 CLI 共用。 |

CLI 进程内不 import `agent.py` / `broker.py` / 工具层，只消费事件；agent 侧行为完全不变。

## 九、设计决策

1. **steering**：不做。改用 readline `input()` 后无法在运行中多路复用 stdin（bash 语义：前台命令运行时不读输入），换取退格/方向键正常工作。运行中要中断用 Ctrl+C。
2. **token 用量**：每个 `usage` 事件打一行 dim `Tokens: <N> / <max> (<pct>%)`，与 web 端 TokenBar 同格式。
3. **CLI 全部走服务器**：两种模式都是本地服务器的客户端，agent 只存在于服务器进程。同一个 session 不能有两个 agent 同时写 `history.json`；会话状态（运行中的 run、subagent、timer）只存一份，终端与浏览器才真正是同一个会话。
4. **unix socket 而非只走 TCP**：终端与服务器在同一台机器上，socket 有文件系统权限（`0600`）兜底、不占端口、不受 `host` 配置与防火墙影响、也不用再为「本地 CLI」解释 token 的作用。TCP 监听保留给浏览器；CLI 的 TCP 路径只作为旧版服务器 / 超长 socket 路径的回退。
5. **无服务器时 fork**：`start_new_session=True` 分离进程组，冷启动约 2.6s（服务器自身约 2s + 探测轮询间隔 50ms + 探测超时 0.6s）；热启动约 0.6s。fork 的服务器常驻后台，第二次 `-t`/`-c` 直接复用。**探测超时必须短**：本地连不上的判定是瞬时的，绝不能先等一个长 timeout 再启动服务器。
6. **每轮一条 SSE 订阅**：CLI 不在 IDLE 期间挂着流，避免上一轮遗留事件与 web 端触发的 run 混进下一条输入的渲染；broker 的 run 回放缓冲保证订阅与启动之间不丢事件。
7. **会话续接**：`-c` 续接当前目录最新的 session（`GET /api/sessions` 的 `updated_at` 排序），服务器加载历史保持上下文；终端不回显历史（只显示 `resumed` 提示）。无历史 session 时退化为新建。
8. **Ctrl+C**：RUNNING 时 = `cancel()` 回 IDLE（由 `loop.add_signal_handler` 回调，发 `POST /cancel`）；IDLE 时 = 退出（`input()` 抛 `KeyboardInterrupt`）。两者都走 `cancel()`，取消主 + 所有 subagent。
