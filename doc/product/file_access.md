# 文件访问权限

## 概述

Trilobite 的每个 session 有一个工作目录（working directory）。文件工具（`read`、`glob`、`grep`、`edit`、`write`）在该目录范围内操作。工作目录外的访问需要通过额外授权目录（additional directories）机制显式开放。

`bash` 工具在 Linux 上默认运行在 bubblewrap（`bwrap`）沙箱中：整个文件系统只读挂载，仅工作目录和已授权目录（additional directories）可写。这样 bash 无法在工作区外写入文件，与文件工具的边界一致（详见下文「bash 沙箱」）。

为了让模型知道边界在哪、从而优先用相对路径工作而不是猜测绝对路径飘到工作目录外，Agent 会在 system 消息最前面注入一个动态的 `<env>` 块，给出工作目录的绝对路径、是否 git 仓库、平台等信息（详见 [context_building.md](./context_building.md)）。系统提示词的 Permissions 段也指示模型默认在工作目录内用相对路径工作，仅在任务确实需要时才用绝对路径访问外部并走授权流程。

## 工作目录边界

### 边界定义

每个 session 的工作目录在创建时指定，存储在 `session.json` 中：

```json
{ "name": "mysession", "working_dir": "/home/user/project" }
```

文件工具的所有路径操作都基于此目录进行规范化（canonicalize）和边界检查。

### 额外授权目录

用户可以为 session 添加额外的工作目录，使其与主工作目录享有同等访问权限：

```http
POST /api/sessions/{id}/dirs
Content-Type: application/json

{ "path": "/home/user/shared-libs" }
```

`{id}` 是 session 的稳定标识（UUID 目录名），不是 `session.json` 里的人可读 `name`。额外目录持久化在 `session.json` 中：

```json
{
  "name": "mysession",
  "working_dir": "/home/user/project",
  "additional_dirs": ["/home/user/shared-libs"]
}
```

添加后，`read`、`edit`、`write` 工具可以自由访问该目录，与主工作目录无区别。

**规范化存储**：`additional_dirs` 以规范化形式（`~` 展开、符号链接解析、相对路径基于工作目录解析，见 `normalize_dir`）持久化。手工添加 `/foo/`、`/foo`、`~/foo` 会被折叠为同一条 `/foo`，字符串级去重因此始终有效；历史遗留的 `/foo/` 写法在下次添加/删除时被自动改写。

**组级语义**：子 agent（subagent）在 spawn 时继承主 session 的授权目录；主 session 的授权目录在运行中发生变化（手工添加、权限审批）时，会同步传播到所有运行中的子 agent（保留子 agent 自己单独获批的目录），因此已经对主 session 授权过的目录不会再向子 agent 重复请求权限。侧边栏 Allowed directories 展示的是整个组（主 session + 子 agent）按路径去重后的并集，同一目录只出现一次。

### 全局固定授权目录（config `allowed_dirs`）

config.yaml 的 `allowed_dirs` 键配置一组**全局固定**的授权目录，对所有 session 生效（包括 web 与 CLI）：

```yaml
# 全局固定授权目录：所有会话默认可访问（文件工具 + bash 沙箱可写），
# 不走按会话的权限审批、UI 上不可移除。支持 ~ 展开，相对路径基于各会话
# 工作目录解析，如 ["/home/user/shared-libs", "~/scripts"]
allowed_dirs: []
```

与按会话的 `additional_dirs` 的区别：

| 方面 | `additional_dirs`（按会话） | `allowed_dirs`（全局，config） |
|------|------------------------------|--------------------------------|
| 作用范围 | 单个 session（子 agent 继承） | 所有 session |
| 存储 | `session.json` | config.yaml |
| 来源 | 用户手动添加 / 权限审批自动添加 | 用户配置 |
| 移除 | UI 可删除 | 不可移除（改配置后重启） |
| 权限提示 | 未授权路径触发 | 命中即直接放行，不触发 |

有效授权集 = `working_dir` + `allowed_dirs` + project 副目录 + `additional_dirs`（去重），文件工具边界检查、bash 沙箱可写挂载、文件管理器根目录均使用同一集合；子 agent 继承父 session 的 `additional_dirs`，其自身从 config 计算同样的全局集合，无需额外传播。侧边栏 Allowed directories 顶部以灰色文字展示全局目录（无删除按钮）；若某个 session 对同一路径另有按会话授权，该条目按会话条目展示（删除只移除按会话授权，全局授权仍然生效）。

### 项目副目录（project `additional_dirs`）

每个 project 可以带一组**副目录**（secondary directories），对该 project 的所有成员 session（含其 subagent）生效，等价于自动授予这些 session 的 `additional_dirs`：

* 持久化在 `projects.json` 的 project 条目 `additional_dirs` 字段（规范化绝对路径，相对路径基于 project 的 `working_dir` 解析）。
* Agent 启动时读入副目录到 `state.project_dirs` 并计入 `all_additional_dirs`；配置面板修改副目录或 session 归属变化时实时同步到运行中的 agent。
* 副目录列在 system 消息的 `<env>` 块中（`Project: <name>` + `Secondary directories (pre-approved extra directories):` 列表），`SYSTEM_PROMPT` 的 Permissions 段说明它们是 project 附带的预授权副目录，可像工作目录一样自由读写。提示词在 session 启动时固化，compaction 时重建。
* sidebar Allowed directories 以灰色 `project` 标签展示，不可在 session 级移除，只能在 project 配置面板增删。详见 [projects.md](./projects.md)。

### Session scratch（`/tmp`）

每个 session 的 `tmp/` 目录（session 目录下）是该会话的 scratch 空间。沙箱开启时 bwrap 把它绑定为沙箱内的 `/tmp`（会话独立、跨调用持久），bash 与五个文件工具的沙箱进程用的是**同一份挂载布局**，路径原样传递、不做任何重写：bash 里写入的 `/tmp/foo` 与 `read`/`write`/`edit`/`glob`/`grep` 看到的 `/tmp/foo` 是同一个文件。沙箱关闭时（session 的 Use bwrap 未勾选，或 bwrap 不可用降级）没有这层绑定，`/tmp` 就是宿主共享的 `/tmp`，文件工具与 bash 同样一致。`/tmp` 下的路径在两种模式下都隐式允许（不触发权限审批）。

该目录**隐式授权**：访问 `/tmp` 不走权限审批、不加入 `additional_dirs`、不持久化，也不出现在侧边栏 Allowed directories 中；敏感文件过滤仍然生效。

subagent 是独立 session，因此父 agent、各 subagent 的 `/tmp` 互不相同（沙箱启用时各绑各自的 `tmp/`）：`/tmp` 是单个会话内的临时区，不作为跨 agent 传递文件的通道，需要交换文件时走工作目录。

## 路径规范化与边界检查

### 规范化流程

文件工具收到路径参数后，执行以下步骤：

1. **展开**：`~` 展开为用户 home 目录
2. **规范化**：如果是相对路径，基于工作目录拼接；然后词法规范化（解析 `..` 和 `.`，不访问文件系统）
3. **敏感文件检查**：检查规范化后的路径是否匹配敏感文件模式（详见下文）
4. **边界检查**：检查路径是否在工作目录或额外授权目录内

### 边界检查规则

```
规范化后的路径
    │
    ├─ 在工作目录或授权目录内（全局 allowed_dirs + 按会话 additional_dirs）？
    │   ├─ 是 -> 允许访问
    │   └─ 否 -> 触发权限请求（暂停 Agent，前端弹窗提示用户 Grant/Deny）
```

**设计原则**：
- **白名单制**：所有路径（绝对或相对）必须在 `working_dir`、全局 `allowed_dirs` 或按会话 `additional_dirs` 内。
- **权限提示而非硬拒绝**：当模型尝试访问工作区外的路径时，Agent 暂停执行，前端弹出横幅让用户授权（Grant）或拒绝（Deny）。批准后目录自动加入 `additional_dirs` 并持久化，Agent 自动重试工具调用。用户无需手动添加目录。
- **敏感文件硬拒绝**：`.env`、SSH 密钥等敏感文件无论位置一律拒绝，不走权限提示流程。

### 权限请求 UI（横幅 + Pending Requests 列表）

所有待审批请求（目录授权）统一进入前端 **pending requests 列表**，同一主会话组（主 session + 其子 agent）内的请求互不覆盖、各自独立审批：

- **横幅**：当前浏览的 session 所属主会话组内有 pending 请求时弹出。只有一个请求时显示详情与 Approve/Reject（目录授权显示 Grant/Deny）；多个请求并发时聚合为 "N permission requests are pending" + Review 按钮（打开侧边栏 Pending Requests 列表）。主 agent 与子 agent 的请求都 fan-out 到整个主会话组的 broker（事件带 `session` 字段标明请求方），浏览组内任意 session 都能看到。
- **Pending Requests 列表**：侧边栏 "Allowed directories" 下方可展开，列出全部 pending 请求（含请求方、路径、Approve/Reject 按钮）。批准后条目消失；目录授权批准的路径进入该 session 的 Allowed directories，横幅同步消失。

请求被批准/拒绝后条目即从列表移除；请求方 session 停止运行（未答复即结束）时条目自动清理。

### Allowed directories 的组内展示

Allowed directories 本身是 per-session 的（子 agent 批准的目录只写入该子 session，不传播给父或兄弟）。侧边栏展示时按**当前主会话组**合并：浏览组内任意 session 都能看到主 session + 全部子 agent 的授权目录并集，非当前浏览 session 的条目标注来源（`[type: description]` 或 session 名），可删除。`+` 添加框只作用于当前浏览的 session。

### 共享前缀攻击防护

边界检查使用路径分隔符感知的前缀匹配，避免 `/home/user/project-evil` 通过 `/home/user/project` 的前缀检查：

```python
def is_within_directory(candidate: str, base: str) -> bool:
    if candidate == base:
        return True
    prefix = base if base.endswith('/') else base + '/'
    return candidate.startswith(prefix)
```

### 符号链接

当前实现是**词法级别**的（不解析符号链接）。这意味着工作目录内的符号链接如果指向外部路径，不会被拦截。这与 kimi-code 的 agent 工具层一致。

未来如果需要更强的安全保障，可以在文件操作前调用 `os.path.realpath()` 解析符号链接并重新检查边界。

## 敏感文件保护

### 硬阻止列表

以下文件被**硬阻止**，无论是否在工作目录内，`read`、`edit` 和 `write` 工具都拒绝访问：

| 类别 | 匹配规则 | 示例 |
|------|----------|------|
| 环境变量文件 | 文件名为 `.env` 或 `.env.*` | `.env`、`.env.local`、`.env.production` |
| SSH 私钥 | 文件名为 `id_rsa`、`id_ed25519`、`id_ecdsa` | `~/.ssh/id_rsa` |
| 云平台凭证 | 路径包含 `.aws/credentials` 或 `.gcp/credentials` | `~/.aws/credentials` |
| 通用凭证文件 | 文件名为 `credentials` | `credentials` |

### 豁免列表

以下文件不被视为敏感文件：

| 类别 | 匹配规则 | 示例 |
|------|----------|------|
| 环境变量模板 | `.env.example`、`.env.sample`、`.env.template` | `.env.example` |
| SSH 公钥 | `*.pub` 后缀 | `id_rsa.pub`、`id_ed25519.pub` |

### 变体重命名防护

攻击者可能通过重命名绕过检查（如 `id_rsa.bak`、`id_rsa-old`）。以下后缀变体也被阻止：

```
.bak、.backup、.copy、.disabled、.key、.old、.orig、.pem、.save、.tmp
```

以及连字符和下划线变体：`id_rsa-old`、`id_rsa_old`。

### 大小写不敏感

所有匹配大小写不敏感（兼容 Windows）。

## 各工具的权限行为

### read 工具

| 检查项 | 行为 |
|--------|------|
| 路径规范化 | 相对路径基于工作目录解析 |
| 敏感文件 | 硬阻止，返回错误 |
| 工作目录内 | 允许 |
| 工作目录外（绝对路径） | 允许（标记 outside_workspace） |
| 工作目录外 | 权限提示（Grant/Deny） |

### edit 工具

与 read 工具相同的路径检查。对已有文件做精确字符串替换：`old_string` 必须在文件中唯一（或设 `replace_all` 替换全部）。工具内部对纯 CRLF 文件做行尾归一化--在 LF「模型视图」上匹配（与 read 工具展示的 LF 视图一致），写回时还原原始 CRLF，从而避免 LLM 提供的 LF `old_string` 在 CRLF 文件上匹配失败。

### write 工具

与 read 工具相同的路径检查。整文件创建/覆盖/追加（`mode` 为 `overwrite` 或 `append`），原样写入、不做匹配。

### glob 工具

按文件名 glob 模式查找文件（如 `**/*.py`），返回匹配路径（相对工作目录），按修改时间倒序排列。路径检查与 read 一致：`path` 参数（搜索根目录）经 `resolve_file_path` 解析，工作目录外需授权。在 git 仓库中通过 `git ls-files` 尊重 `.gitignore`（见 `file_ops.py`），非 git 目录则遍历并跳过常见噪音目录（`.git`、`node_modules`、`__pycache__` 等）。只读工具。

### grep 工具

按正则搜索文件内容，返回 `path:line: content` 格式的匹配行。支持 `output_mode`（`content` / `files_with_matches` / `count`）、`glob` 文件名过滤、`context` 上下文行、`case_insensitive`、`max_results`。路径检查与 read 一致；文件发现与 glob 工具共用 `file_ops.discover_files`，同样尊重 `.gitignore`。自动跳过二进制文件（含 NUL 字节）。只读工具。

### bash 工具

**沙箱隔离（Linux）。** 沙箱由 **session 级开关** `use_bwrap` 控制（侧边栏信息面板 model 行下的 `Use bwrap` 复选框，默认勾选，写入 `use_bwrap` 字段持久化；旧 session 无该字段视为开启；subagent 派生时继承父会话的值）。开启时 `bash` 与文件工具（`read`/`write`/`edit`/`glob`/`grep`）的磁盘访问都发生在 bubblewrap 沙箱内；关闭则全部直接访问宿主。探测到 `bwrap` 不可用时自动降级为裸跑，bash 结果带提示。旧配置文件里遗留的 `bash_sandbox` 键在加载时被丢弃（不报错、不再生效），沙箱只由 session 的 `use_bwrap` 决定。沙箱挂载布局：

```
bwrap --ro-bind / / --dev /dev --proc /proc \
      --bind /dev/shm /dev/shm \
      [--dev-bind-try <gpu_dev> <gpu_dev> ...] \
      --bind <session_dir>/tmp /tmp \
      --bind <working_dir> <working_dir> \
      [--bind <additional_dir> <additional_dir> ...] \
      --die-with-parent -- bash -c <command>
```

整个文件系统只读，仅工作目录、已授权目录（全局 `allowed_dirs` + 按会话 additional directories，与文件工具的授权集一致）和会话的 scratch 空间可写；`/tmp` 挂载 session 文件夹下的 `tmp/` 目录（不存在时自动创建；创建失败则整个 run 中止并广播 error 事件——与模型 API 请求失败同语义，由用户处理 session 目录的权限问题），每个会话独立、在会话内跨 bash 调用持久；`/dev/shm` 继承宿主。

**GPU 设备透传。** 沙箱内 `--dev /dev` 挂载的是全新 devtmpfs，不含宿主的 GPU 设备节点，CUDA/ROCm 程序会在沙箱里找不到 GPU。因此在 `--dev` 之后，工具代码先检查设备节点存在性，仅把实际存在的 NVIDIA（`/dev/nvidia0`、`/dev/nvidiactl`、`/dev/nvidia-uvm`、`/dev/nvidia-uvm-tools`、`/dev/nvidia-modeset`）、AMD（`/dev/dri`、`/dev/kfd`）节点用 `--dev-bind-try` 透传进沙箱——无 GPU 机器的 bwrap 命令行上不出现设备 bind（`ps` 输出干净）；`--dev-bind-try` 同时兜底存在性检查失效的竞态。这些 bind 必须位于 `--dev` 之后，否则会被新挂载的 devtmpfs 遮蔽。设备节点是只读边界外的一个明确例外，仅透传不改变文件系统写入边界；GPU 计算所需的宿主驱动库（`libcuda.so` 等）通过整体的只读根挂载自然可见。

**不能嵌套 namespace。** 沙箱内进程不带 `CAP_SYS_ADMIN`，也没有获得它的途径：内层 `bwrap`（`clone(CLONE_NEWNS|CLONE_NEWUSER)` 返回 EPERM）、`unshare -m`、`docker`/`podman` 都因创建 namespace 被拒而失败；Ubuntu 的 `bwrap-userns-restrict` AppArmor profile 还会拒绝沙箱内的所有 capability 检查，`--cap-add` 也补不回来。需要在 namespace 里运行的工作（构建镜像、跑容器、测试 bwrap 本身）关掉该会话的 `Use bwrap` 后在宿主执行。

可写目录中缺失的路径会被跳过（`--bind` 要求挂载目标存在）；GPU 设备节点的存在性同样由工具代码预检查（见上）。沙箱探测结果在进程内缓存。`bwrap` 不可用或非 Linux 平台时退化为普通执行（bash 结果带提示），文件工具同样退回进程内执行。

**文件工具的沙箱 worker。** `read`/`write`/`edit`/`glob`/`grep` 的实际磁盘操作由 `file_ops.py` 实现，同一个函数有两种执行位置：沙箱关闭时在服务进程内直接调用；沙箱开启时以 `python3 file_ops.py` 子进程在 bwrap 内执行（stdin 收一条 JSON 请求 `{"op", "args"}`，stdout 回一条 JSON 结果，路径由父进程用 `resolve_file_path` 解析并授权后传入）。worker 是**一次性进程**：每次工具调用才 `bwrap … python3 file_ops.py` 启动一次，返回结果后立即退出，没有常驻 worker、也不跨调用保留任何状态（每次调用都是一套全新的 namespace 与进程）。worker 只依赖标准库、且明确用**系统解释器**（`system_python()`，绝不回落到 trilobite 自己的 venv），因此子进程不需要 PYTHONPATH 也不需要 `site-packages`。挂载布局与 bash 完全相同（session `tmp/` 同样绑定到 `/tmp`），因此路径不需要任何改写。worker 超时 120s，崩溃/无 JSON 输出时返回工具错误。

**环境净化。** 所有沙箱子进程（bash 与文件 worker）都以 `clean_env()` 启动：剔除 `VIRTUAL_ENV`、`CONDA_PREFIX`、`PYTHONHOME`/`PYTHONPATH`/`PYTHONSTARTUP`/`PYTHONUSERBASE`、`PIP_REQUIRE_VIRTUALENV`、`UV_PROJECT*` 等变量，并把 venv 的 `bin` 目录从 `PATH` 中滤掉（服务自身 `sys.prefix`/`sys.base_prefix`/`VIRTUAL_ENV` 的 bin 目录，以及任何 `.venv`/`venv`/`virtualenv` 路径段）；`PATH` 被滤空时回落到 `/usr/local/bin:/usr/bin:/bin`。效果是沙箱内的 `python`/`pip` 就是用户默认环境里的那个，而不是 trilobite 的 venv。

**被拒反馈。** 沙箱拦截工作区外写入时内核返回只读文件系统错误，工具结果会附带 `[sandbox]` 提示，说明写入被沙箱阻止、并引导模型先用 `read` 工具读取目标文件以发起权限请求——用户批准后该目录加入 additional directories，bash 沙箱随即允许写入（复用现有审批流程，无新机制）。

**输出截断。** 命令输出默认截断为**尾部** 100 行 / 10000 字符（双限制--bash 输出尾部通常含错误信息和最终结果）。模型可通过 `max_output_lines` / `max_output_chars` 调整，传 `-1` 关闭对应限制（两者都为 `-1` 时返回完整输出）。截断发生时在输出开头插入提示行，引导模型按需放宽限制或分页查看。

**调用描述。** `description` 为必选参数，模型需用主动语态简明描述本次调用目的（5-10 词，示例："List files in current directory"），前端展示在 bash 命令上方。

系统提示词引导模型：
> "除非用户明确指示，不要访问工作目录以外的文件。"

沙箱保证的是**写入边界**（与文件工具一致）；读取工作区外文件在沙箱内仍然允许（只读挂载），由文件工具的敏感文件保护（见上）和用户审批约束。

### TodoList 工具

操作 session 目录下的 `todos.json`，不涉及工作目录路径检查。

## 实际例子

### 正常访问

```
工作目录: /home/user/project

read("src/main.py")           -> /home/user/project/src/main.py  ✓ 工作目录内
read("/etc/hostname")         -> /etc/hostname                    ✓ 绝对路径，允许
write("src/new.py", ...)      -> /home/user/project/src/new.py   ✓ 工作目录内
```

### 权限提示（工作区外访问）

```
工作目录: /home/user/project

read("/etc/passwd")           -> 权限提示：Agent 暂停，用户 Grant/Deny
read("../other/file.txt")     -> 权限提示（规范化后在工作区外）
```

### 敏感文件被阻止

```
工作目录: /home/user/project

read(".env")                  -> 硬拒绝：敏感文件
read(".env.example")          -> 允许：在豁免列表中
read("/home/user/.ssh/id_rsa")  -> 硬拒绝：敏感文件
read("/home/user/.ssh/id_rsa.pub")  -> 允许：公钥在豁免列表中
write(".env.local", ...)      -> 硬拒绝：敏感文件
```

### 额外授权目录（无权限提示）

```
工作目录: /home/user/project
额外目录: ["/home/user/shared-libs"]

read("/home/user/shared-libs/utils.py")    -> ✓ 直接允许
write("/home/user/shared-libs/new.py", ...)  -> ✓ 直接允许
read("/home/user/other/file.txt")          -> 权限提示（不在额外目录中）
```

### 全局固定授权目录（config `allowed_dirs`，无权限提示）

```
工作目录: /home/user/project
全局目录: ["/home/user/shared-libs"]

read("/home/user/shared-libs/utils.py")    -> ✓ 直接允许（任何 session 均如此）
bash("echo x > /home/user/shared-libs/a")  -> ✓ 沙箱内可写
read("/home/user/other/file.txt")          -> 权限提示（不在全局目录中）
```

## 与 kimi-code 的对比

| 方面 | kimi-code | Trilobite |
|------|-----------|-----------|
| 边界定义 | workspaceDir + additionalDirs | working_dir + additional_dirs |
| 路径规范化 | 词法级别（不解析 symlink） | 相同 |
| 符号链接保护 | agent 工具层无，REST API 层有 | 暂无（未来可加） |
| 敏感文件 | 硬阻止 + 审批策略双层 | 硬阻止（单层） |
| 工作目录外访问 | 绝对路径允许但需审批 | 权限提示（Grant/Deny），批准后自动加入白名单 |
| bash 路径限制 | 无 | bwrap 沙箱（Linux，工作区 + 授权目录可写） |
| 额外目录添加 | CLI flag + slash command + config | 权限提示自动添加 + API + 全局 config `allowed_dirs` |
| 审批系统 | 完整（manual/yolo/auto 模式 + 规则链） | 已实现（SSE 事件暂停 + 前端横幅） |

## 未来扩展

1. **符号链接保护**：在文件操作前调用 `os.path.realpath()` 解析符号链接，重新检查边界。
2. **用户权限规则**：类似 kimi-code 的 `config.toml` `[permission]` 段，允许用户配置 allow/deny/ask 规则。
3. **VCS 目录排除**：搜索工具（如果未来添加 grep/glob）自动排除 `.git`、`.svn` 等目录。
