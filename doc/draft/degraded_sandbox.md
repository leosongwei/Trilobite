# 降级沙箱调研：bwrap 不可用时用 LD_PRELOAD 近似隔离（面向 Termux）

> 状态：调研报告（不实现功能）。对应 WBS `WI00007` / `WI00009`。
>
> 结论先行：**动态链接库注入（LD_PRELOAD）在 Termux 上技术上可行，但它是本调研里性价比最差的一档**。同一目标（"全盘只读 + 白名单可写"）有两个更强且同样无特权的实现：内核 LSM **Landlock**（纯 Python 即可调用，零打包成本）与 **ptrace/proot**。建议的降级阶梯是 `bwrap → landlock → preload → 无沙箱`，而不是直接从 bwrap 掉到 preload。本文仍按 WI 要求把 LD_PRELOAD 的接口清单、路径解析、决策表与逃逸面写透，作为最后一级兜底的设计依据。

---

## 0. 结论摘要

| # | 结论 | 依据 |
|---|------|------|
| 1 | Termux 上 LD_PRELOAD 可用，且**已有官方先例**：Termux 自带的 `libtermux-exec.so` 就是靠 `LD_PRELOAD` 拦截 `execve` 重写 shebang 路径来工作的 | 见 §1.2 |
| 2 | Termux 上 bwrap 必然不可用：Android 内核通常不提供 `CONFIG_USER_NS` / SELinux 拒绝，无 `CAP_SYS_ADMIN` 无法 `mount(2)` | 见 §1.3 |
| 3 | LD_PRELOAD 的**致命短板是静态链接二进制**（Go / Rust-musl / busybox-static）与直接 `syscall()`；这两类在 Termux 里非常常见（`pkg install golang` 编出的产物默认静态） | 见 §1.5、§4.1 |
| 4 | LD_PRELOAD 唯一的**不可替代优势**是能做路径重写——把 `/tmp` 映射到会话私有目录。Landlock 做不到（它只能限制权限，不能改变路径含义） | 见 §3.3 |
| 5 | **Landlock**（Linux 5.13+，无特权、无运行时开销、对静态二进制与直接 syscall 一样生效、**通过 execve 继承**、可由 Python `ctypes` 在 fork 后、exec 前应用）是比 LD_PRELOAD 更该优先做的降级档 | 见 §2、§6 |
| 6 | 打包上不应把 `.so` 塞进 wheel（bionic 目标需要 NDK 交叉编译，PyPI 的 linux wheel tag 覆盖不了 Android；且仓库 `.gitignore` 已全局忽略 `*.so`）。可行路径是**把 C 源码打进 wheel，首次运行时用系统 `cc` 编译并缓存** | 见 §5.4 |
| 7 | 无论哪档降级，都只应宣称"防手滑不防恶意"；`use_bwrap` 开关语义与侧边栏 UI 可以保持不变，只需额外暴露当前后端名 | 见 §5.2、§5.5 |

---

## 1. Termux 约束

### 1.1 运行时环境要点

| 项 | 值 / 说明 |
|----|-----------|
| libc | **bionic**（Android 的 BSD 派生 libc），不是 glibc/musl；缺 `__libc_*` 系列符号，`%m`/GNU 扩展有差异 |
| 动态链接器 | `/system/bin/linker64`（aarch64）/ `linker`（32 位）。**不是** `/lib/ld-linux-aarch64.so.1` |
| 前缀 | `$PREFIX=/data/data/com.termux/files/usr`（`/data/user/0/...` 是同一处的另一路径），非 FHS 布局，`/bin`、`/usr` 不存在可写副本 |
| 用户 | 单用户，uid 是应用 uid（如 `u0_a123`），无 root |
| 架构 | 主要是 `aarch64`，另有 `arm`/`x86_64`/`i686` |
| SELinux | enforcing；应用域受限（`untrusted_app`），不能 `mount`、不能 `ptrace` 非自己子进程、`/dev/fuse` 打不开 |

### 1.2 LD_PRELOAD 在 bionic 上的支持与限制

**支持**：Termux 的动态链接命令行工具都是走 `linker64` 的，`LD_PRELOAD` 被正常读取。证据是 Termux 官方自己就用它：

- `libtermux-exec.so` 位于 `$PREFIX/lib/`，由 shell 启动时通过环境里的 `LD_PRELOAD` 注入，作用就是拦截 `execve` 把 `#!/bin/sh` 改写成 `#!/data/data/com.termux/files/usr/bin/sh`。
- 这说明：注入机制可用、`$PREFIX` 下的编译产物能被正常 preload、拦截 `execve` 这条路子在 bionic 上验证过。
- 对我们的启示不止"能用"：它还证明**"在 execve 里改路径"这一具体技术动作在 Termux 上跑得通**——正是我们做 `/tmp` 重写要用的动作。

**限制**：

| 限制 | 影响 |
|------|------|
| 必须是**同架构 + bionic** 编译的 `.so`；不能复用任何 glibc `.so` | 不能靠"从 PyPI 装个 manylinux 预编译库"解决（§5.4） |
| bionic 在 `AT_SECURE` 时忽略 `LD_PRELOAD`/`LD_LIBRARY_PATH`（setuid/setgid 可执行文件） | Termux 里基本没有 setuid 二进制，影响小；但也意味着**一旦目标程序是 setuid，我们的沙箱就静默失效** |
| Android 7+ 的 linker namespace 限制（应用的私有库与平台库分命名空间，平台私有库不可 `dlopen`） | 不影响我们——我们只依赖 `libc.so` |
| `LD_PRELOAD` 只对**动态链接**进程生效 | 静态二进制完全绕过（§1.5） |
| bionic 上 libc **内部调用**是否走 PLT 可被拦截，需要实测 | `fopen`/`opendir`/`stat` 等高层入口最终进 `__openat`，但同一 `.so` 内调用是否经过 PLT 不在文档里承诺；必须写测试用例验证，不能假设（§3.1 备注） |
| 环境变量可被读取 = 配置可被伪造 | 白名单配置放在环境变量里，程序自己能改自己的环境（§3.4），只算"防手滑"级别 |

### 1.3 无 root、无 user namespace、无 mount

- Android 内核通常**不开** `CONFIG_USER_NS`，即使开了也被 SELinux 策略挡住；`unshare(CLONE_NEWUSER)` / `clone(CLONE_NEWUSER|CLONE_NEWNS)` 返回 `EPERM`。
- 没有 `CAP_SYS_ADMIN` → `mount(2)`/`pivot_root(2)` 不可用 → **无法用 bind mount 表达"全盘只读 + 白名单可写"**。
- 这正是当前 `sandbox.bwrap_available()` 的探针（`bwrap --ro-bind / / ... -- true`）在 Termux 上必然返回 `False` 的原因：bwrap 的第一步就是创建 user+mount namespace。所以现状就是 Android 上**永远**走"无隔离裸跑"分支。
- 无 `chroot`（需要 `CAP_SYS_CHROOT`；Termux 的 `termux-chroot` 是 proot 伪装的，不是真 chroot）。

### 1.4 /proc 限制

- Android 9/10+ 对应用收紧 `/proc`：`hidepid` 语义、`/proc/net` 不可读、`/proc/<pid>/cmdline` 等对非本进程受限。
- 对方案的影响：
  - **LD_PRELOAD 方案不依赖 `/proc`**（路径解析靠 `getcwd`/`realpath`；处理 `dirfd` 时才需要 `/proc/self/fd/N`，那是自己的 `/proc/self`，可用）。
  - ptrace/proot 方案会依赖 `/proc/self/...`，在自己的进程树上没问题。
  - Landlock 完全不依赖 `/proc`。

### 1.5 静态链接二进制与直接 syscall 绕过

这是 LD_PRELOAD 路线的**结构性硬伤**，在 Termux 上尤其突出：

- Go 编译产物默认静态（`CGO_ENABLED=0`），`pkg install golang` 之后模型跑的 `go build` 结果不受任何 preload 影响。
- Rust 的 `x86_64-unknown-linux-musl` / `aarch64-unknown-linux-musl` 目标静态。
- `busybox-static` 一类工具。
- Python/C 程序里 `syscall(SYS_openat, ...)` 或内联汇编直接进内核，跳过 libc 的符号解析。

对比：**Landlock 与 ptrace 都不受影响**（前者是内核在 VFS 层判定，后者拦的是系统调用本身）。这是 §0 第 5 条推荐顺序的核心依据。

### 1.6 现成替代的可获得性

| 方案 | 需要什么 | Termux 可得性 | 结论 |
|------|----------|---------------|------|
| `proot` / `proot-distro` | 无特权（`ptrace` 自己的子进程即可） | **官方仓库有包**（`pkg install proot`），proot-distro 是 Termux 生态里的主流方案 | 可直接调用，不必自己写 ptrace 引擎 |
| `bwrap` | user namespace + mount namespace | **不可得**（§1.3） | 现有 L3 档 |
| `chroot` | root | 不可得 | 排除 |
| `FUSE` 文件系统重写 | `/dev/fuse` + `CAP_SYS_ADMIN` 挂载 | 非 root 打不开 `/dev/fuse`，SELinux 也拦 | 排除 |
| `gvisor`（runsc） | KVM（不可得）或 ptrace 平台 | 理论可跑 ptrace 平台，但体积/兼容性都差，Android 上无人维护 | 排除 |
| `seccomp` user notification | 内核 5.0+ 且 `SECCOMP_FILTER`；需 `SECCOMP_RET_USER_NOTIF` 支持 | Android 有 seccomp，但 unotify 支持不确定；**且它不能改写系统调用参数（路径）**，只能放行/拒绝/注入 fd | 只能当拒绝清单，不能做主方案 |
| `Landlock` | 内核 5.13+ 且 `CONFIG_SECURITY_LANDLOCK=y`；**无特权** | GKI 内核是否开启需在真机探测；探测成本极低（一次 syscall + errno） | **最值得先做**（§2） |

---

## 2. 可行机制对比

| 机制 | 权限门槛 | Termux 可得性 | 覆盖静态二进制 / 直接 syscall | 能重写路径（`/tmp` 私有化） | 运行时开销 | 判定 |
|------|----------|---------------|------------------------------|------------------------------|------------|------|
| **bwrap**（namespace + 只读 bind） | 无特权但需 user ns | ✗ | ✓ | ✓（bind mount） | 几乎为零 | 现有 L3，非 Linux 桌面不可得 |
| **Landlock**（内核 LSM 权限位） | **无特权** | 需探测（内核 5.13+） | ✓ | ✗（只限制，不映射） | 几乎为零 | **首选降级档 L2** |
| **ptrace 拦截**（proot 模式） | 无特权（只 trace 自己的子进程） | ✓（`pkg install proot`） | ✓ | ✓（改内存里的路径串） | 高（数倍 syscall 减速） | 次选 L1 |
| **seccomp user notification** | 无特权 | 不确定 | ✓ | ✗ | 低 | 只能做拒绝清单增强 |
| **LD_PRELOAD** | 无特权 | ✓（`libtermux-exec` 先例） | **✗** | ✓（改路径串后转发） | 微秒级 | 兜底 L0.5 |
| **FUSE / chroot / gvisor** | root / `/dev/fuse` / KVM | ✗ | — | — | — | 排除 |
| 无沙箱 | — | ✓ | — | — | — | 现状降级 |

**Landlock 为什么在列表里被特别强调**（它不是 WI 点名要调研的机制，但调研过程绕不开它）：

1. **无特权**：`landlock_create_ruleset()` 不需要任何 capability（前提是内核没在 sysctl 里关掉，可通过创建时的 errno 判断）。
2. **可精确表达我们的决策表**：Landlock 的 `handled_access_fs` 是"只限制我声明的那几个权限位"，未声明的权限一律放行。所以只把 `WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_* | REFER | TRUNCATE | ...` 放进去，**读权限不声明 = 全盘可读**，规则只对白名单目录授予写权限 = "全盘只读 + 白名单可写"。
3. **通过 `execve` 继承**，`fork` 也继承，且**设置了就无法撤销**——不需要给每个子进程重新注入环境变量，`env -i` 也逃不掉。
4. **纯 Python 即可实现**：三个 syscall（`landlock_create_ruleset` / `landlock_add_rule` / `landlock_restrict_self`）用 `ctypes` 直接调，不需要 C 库、不需要交叉编译、不需要打包 `.so`。在 `bash` 里可以用一个 python 包装脚本（`python3 -c '<wrapper>' … ` 然后 `os.execvp("bash", ...)`）在 exec 前应用；`file_ops` worker 同理。
5. 唯一短板：不能把 `/tmp` 重写成会话私有目录。`/tmp` 私有化在降级档里要么放弃（退化为宿主 `/tmp`，与"无沙箱"时的 `/tmp` 语义一致），要么在 `LD_PRELOAD` 档里补上。

---

## 3. LD_PRELOAD 方案细节（WI 第 3 点的逐条回应）

设计：一个 `libtrilo_guard.so`，被 `LD_PRELOAD` 进目标进程，拦截文件系统相关 libc 符号，做路径解析 → 决策 → 放行/拒绝（拒绝统一返回 `EROFS`，见 §3.3 末）。

### 3.1 需要拦截的接口清单

| 类别 | 符号 | 备注 |
|------|------|------|
| 打开 | `open`、`open64`、`__open_2`、`openat`、`openat64`、`__openat_2`、`openat2`、`creat`、`creat64` | Android 的 fortify 会走 `__open_2`/`__openat_2`，必须一起拦截；`openat2` 带 `struct open_how`，注意 `RESOLVE_*` 标志（`RESOLVE_BENEATH` 等）——老内核返回 `ENOSYS`，可原样转发 |
| 流/目录 | `fopen`、`fopen64`、`freopen`、`fdopen`、`opendir` | `fdopen` 只接受已有 fd，检查 fd 的来源不可行 → **要么不拦（承认漏洞：`open` 放行后的 fd 本就合法），要么拒绝对不在白名单内且打开了写标志的 fd**；实际做法：只拦截产生新 fd 的入口 |
| 元数据修改 | `rename`、`renameat`、`renameat2`、`link`、`linkat`、`symlink`、`symlinkat`、`unlink`、`unlinkat`、`mkdir`、`mkdirat`、`rmdir`、`truncate`、`truncate64`、`ftruncate`、`ftruncate64`、`mknod`、`mknodat` | `rename`/`link` 跨目录时**两端都要检查**（源父目录 + 目标父目录）；`symlink` 的目标字符串不检查（内核在 `symlink()` 时不解析它），但**后续解析会**，所以 `realpath` 必须解析到最终路径再判定 |
| 权限/属主 | `chmod`、`fchmod`、`fchmodat`、`chown`、`lchown`、`fchown`、`fchownat`、`utime`、`utimes`、`utimensat` | 防"把文件改成 000 再删"之类的破坏；属主修改在非 root 下本就失败 |
| 扩展属性 / ACL | `setxattr`、`lsetxattr`、`removexattr` | 低优先；可先不拦 |
| 扩展入口 | `execve`、`execv`、`execvp`、`execvpe`、`posix_spawn`、`posix_spawnp`、`system`、`popen` | 用于**刷新/重装**自身（若程序 `clearenv` 后 exec，我们在 `execve` 拦截里补回 `LD_PRELOAD` 与白名单变量）；同时记录子进程树 |
| 进程/内存 | `ptrace`、`process_vm_writev`、`mprotect`（对可写映射） | 可选：拒绝 `ptrace` 可挡住"用调试器改别人"；`mprotect` 拦不住 `MAP_PRIVATE|PROT_WRITE` 只在内存里改（无害） |
| 其他 | `mount`、`umount`、`symlinkat` 相关、`renameat` 家族 | 非 root 本就失败，可省 |

**必须实测的点（不能靠文档假设）**：bionic 里 `fopen()`/`opendir()`/`stat()` 等高层入口内部对 `__openat` 的调用**是否经过 PLT**。若不经 PLT，这些入口会绕过我们的拦截，必须逐个补拦（`fopen` 会走 `open` 的几率高，但 `stat` 系列一定要测）。**建议做法**：写一个测试用例表，每一项都在 Termux 真机上跑一遍正反例（`§7.2`）。

**不拦的接口（明确接受）**：`stat`/`lstat`/`access`/`readlink` 等**只读**入口——我们的策略是"全盘可读"，只读入口不需要拦（也拦不了 `open` 之后的读写）。

### 3.2 路径解析

拦截函数的处理流水线：`(dirfd, pathname)` → 绝对化 → 归一 → 判定。

1. **取原始串**：`pathname` 为 `NULL` → 转发原函数让其返回 `EFAULT`。
2. **绝对化**：
   - `pathname[0] == '/'` → 已是绝对路径。
   - `pathname[0] != '/'` 且 `dirfd == AT_FDCWD` → 前缀 `getcwd()`。
   - `pathname[0] != '/'` 且 `dirfd >= 0` → 前缀 `readlink("/proc/self/fd/<dirfd>")`（这是**自己的** `/proc/self`，Termux 可用；若 `readlink` 失败则保守判定为拒绝）。
3. **归一化**：纯词法消 `..`/`.`/连续 `/`（不访问文件系统，抗 TOCTOU）。
4. **符号链接**：
   - 用 `realpath()` 对**已存在**的最终路径解析；
   - 对**不存在的目标**（如 `write` 新文件、`mkdir`），对父目录做 `realpath()` 再拼 basename（`realpath()` 对不存在路径在 bionic 上返回 `ENOENT`，需要自己实现 `realpath_dirname`）。
   - 解析后的路径才参与判定 —— 这样"工作区内的软链接指向工作区外"会被正确拒绝（与当前 `file_access.py` 的**词法**检查不同，这是沙箱层比工具层更强的地方，与 bwrap 一致）。
5. **特殊路径**：
   - `/proc/self/fd/N`：`readlink` 出真实目标后按真实目标判定（否则 `open("/proc/self/fd/3", O_WRONLY)` 会绕过）。
   - `/proc/self/root/...`、`/proc/<pid>/root/...`：归一化后按 `/...` 判定；`/proc/self/mem` 直接拒绝写。
   - `O_TMPFILE`：目标是一个"目录 + 无名 inode"，判定依据就是**该目录**（目录在白名单内才放行）。
   - 空串、超长（`PATH_MAX`）、含非法字节：拒绝。
6. **大小写**：Termux 的 `$PREFIX` 在 ext4/f2fs 上大小写敏感，按字节比较即可；若白名单目录位于大小写不敏感的存储（如 `/sdcard` 的 sdcardfs/FUSE），需说明这是已知差异（bwrap 也不处理，因为内核挂载层是权威）。

### 3.3 访问决策表

设白名单集合 `W = {working_dir} ∪ allowed_dirs(全局) ∪ additional_dirs(按会话)`（与 `file_access.py` 的有效授权集完全一致），会话私有临时区 `T = session_dir/tmp`。

| 操作 | 目标（归一化后） | 决策 |
|------|------------------|------|
| 任何**只读**打开（`O_RDONLY`，无 `O_CREAT`/`O_TRUNC`/`O_APPEND`） | 任意路径 | **放行**（全盘只读） |
| 写类打开（`O_WRONLY`/`O_RDWR`/`O_CREAT`/`O_TRUNC`/`O_APPEND`）、`creat` | 在 `W` 内 | 放行 |
| 同上 | 以 `/tmp` 开头 | **重写**成 `T` 下的等长以下路径后放行（见下） |
| 同上 | 其他 | **拒绝：`-1`, `errno = EROFS`** |
| `mkdir`/`rmdir`/`unlink`/`rename`/`link`/`symlink`/`truncate`/`chmod`/`chown` | 目标（`rename`/`link` 两端）在 `W` 内 | 放行 |
| 同上 | 目标在 `/tmp` 下 | 重写到 `T` 后放行 |
| 同上 | 其他 | 拒绝：`EROFS` |
| 任何操作 | `W` 内的软链接指向 `W` 外 | 按**解析后**路径判定 → 拒绝 |
| 只读打开 `/tmp/...` | — | 也**重写**到 `T` 下（否则 bash 写 `/tmp/foo`、`read` 读 `/tmp/foo` 看到的不是同一个文件，破坏 `doc/product/file_access.md` 里"路径原样传递、不做任何重写"的现有不变量，见 §5.3） |

**拒绝用 `EROFS` 而不是 `EACCES` 是一个刻意的集成决定**：`tools/bash.py` 里 `_SANDBOX_DENIAL_MARKERS` 匹配 `"Read-only file system"` 等文案并追加 `_SANDBOX_DENIAL_HINT`（引导模型走 `read` 工具申请授权）。让 preload 后端也返回 `EROFS`，这条提示链路**一行不用改**就能复用。（注意：C 层返回 `errno = EROFS` 后，`perror`/bash 打印的是 `strerror(EROFS)`，即 `"Read-only file system"`，与 bwrap 的 `EROFS` 完全同形。）

**重写 `/tmp` 的实现要点**（这是 LD_PRELOAD 档唯一比 Landlock 强的地方）：

- 重写必须发生在 libc 侧、且在系统调用之前 —— 直接改拦截函数里的局部缓冲区，再去调真实函数。
- 长度要够（`PATH_MAX`），且注意有些调用方传进来的串是**只读的常量**（不能原地改）→ 一律先复制到栈上缓冲区。
- `/tmp` 的匹配必须是**路径分隔符感知的前缀匹配**（避免 `/tmpfoo` 被误匹配）—— `file_access.is_within_directory` 已有同样的规则，C 侧照抄。
- `T` 的路径由环境变量传给 `.so`（如 `TRILO_SANDBOX_TMP`）。

### 3.4 子进程继承、setuid/execve 逃逸、环境净化

**继承**：`LD_PRELOAD` 与白名单变量都是普通环境变量，`fork`+`execve` 天然继承。要额外处理的两条：

1. **`execve` 拦截里补环境**：程序若 `clearenv()` 后 exec（`env -i bash`），子进程就丢了 `LD_PRELOAD`。我们在拦截的 `execve`/`execvp`/`posix_spawn` 里把 `LD_PRELOAD` 与白名单变量**补回** `envp` 再调用真实 `execve`。这是"尽力而为"——静态链接的 `env` 就补不上（§4.1）。
2. **`LD_PRELOAD` 与 `clean_env()` 的组合**：`sandbox.clean_env()` 的 `_DROP_ENV` 目前不包括 `LD_PRELOAD`（它只剔除 venv/conda/PYTHON*/UV_* 变量）。所以追加即可，不必改 `clean_env()`；但**要确认用户环境里本来就有 `LD_PRELOAD`**（如 Termux 的 `libtermux-exec.so`）的情况：正确做法是**拼接**（`libtermux-exec.so:libtrilo_guard.so`）而不是覆盖，否则会把 Termux 的 shebang 重写功能弄丢。

**setuid / execve 逃逸**：

- bionic 在 `AT_SECURE`（setuid/setgid/文件能力）时**忽略** `LD_PRELOAD` → 沙箱静默失效。Termux 的非 root 环境里几乎没有 setuid 二进制（`$PREFIX` 在 `/data` 上，`nosuid`），所以实践风险低，但必须写进文档（§4.1）。
- `execve` 一个**静态链接**二进制 → 无拦截（无法在用户态解决）。
- `personality(ADDR_NO_RANDOMIZE)`、`prctl`、`seccomp` 之类的自我约束调用不构成逃逸（只会更严格）。
- 程序自己 `dlopen` 出新的 libc 副本？bionic 的 libc 是全局共享的，无法加载第二个。

**环境净化**：沙箱进程一律以 `clean_env()` 为底（剥 venv/conda/PYTHON*），再叠加 `LD_PRELOAD`、`TRILO_SANDBOX_*`。**不要**把白名单路径通过命令行参数传——命令行在 `ps` 里可见；放环境变量里虽然也可被 `/proc/self/environ` 读到，但攻击者本来就在沙箱内、且这是"防手滑"级别，可接受。（若要更强，可把白名单写进 `.so` 可读的一个 root-owned 文件；非 root 环境下无意义。）

---

## 4. 安全性边界

### 4.1 绕过方式清单（逐条对比 bwrap）

| # | 绕过方式 | 在 LD_PRELOAD 档 | 在 bwrap 档 | 说明 |
|---|----------|------------------|-------------|------|
| 1 | 静态链接二进制（Go、Rust-musl、`busybox-static`） | **完全绕过** | 无效（仍受限） | §1.5，Termux 上最常见 |
| 2 | 直接 `syscall(SYS_openat, ...)` / 内联汇编 | **完全绕过** | 无效 | 不需要静态链接 |
| 3 | `env -i` / `clearenv()` 后 exec 静态二进制 | 绕过（动态的靠 `execve` 拦截补回） | 无效 | |
| 4 | 未拦截的 libc 高层入口（`fopen`/`stat`/`opendir` 若不经过 PLT） | **可能绕过**，需实测 | 无效 | §3.1 待验证项 |
| 5 | setuid/setgid 可执行文件（`AT_SECURE`） | 沙箱静默失效 | 无效 | Termux 上基本不存在 |
| 6 | 通过其他进程/服务代写（`am`、`termux-api`、已有的守护进程、unix socket） | 绕过 | **也绕过**（bwrap 只约束本进程树） | 两档共同的边界 |
| 7 | 已打开的 fd 被继承（父进程给了一个白名单外的可写 fd） | 绕过 | 无效（父进程本就在沙箱内，fd 也是沙箱内打开的） | 实际上 bwrap 也可能继承，但来源受限 |
| 8 | TOCTOU / 符号链接竞态（判定与 open 之间替换路径） | 可绕过 | 无效（内核在 open 时解析） | "防手滑"定位的直接体现 |
| 9 | `/proc/self/mem`、`process_vm_writev` 改自己内存 | 可绕过（若未拦） | 无效 | |
| 10 | 删除 `$PREFIX/lib/libtrilo_guard.so` 后再启动新进程 | 沙箱失效（要提前删除才能在下一进程生效） | 无效 | 应放在不可写路径、或每次检查存在性 |
| 11 | 挂载、namespace、`chroot` | 本就不可用 | 本就不可用 | 两档共同（无特权） |

### 4.2 与 bwrap 的差距（一句话版）

bwrap 的边界由**内核**在每次系统调用时按**挂载表**判定，与进程怎么发请求无关；LD_PRELOAD 的边界由**进程自己**（被拦截的库）判定，凡是绕过 libc 的路径都不受约束。前者是隔离，后者是约定俗成的礼让。

### 4.3 能力分级

| 级别 | 后端 | 判定者 | 覆盖静态二进制 / 直接 syscall | 能映射 `/tmp` | 定位 |
|------|------|--------|------------------------------|---------------|------|
| **L3** | bwrap（namespace + 只读 bind） | 内核（挂载表） | ✓ | ✓ | 真隔离 |
| **L2** | Landlock（LSM 权限位） | 内核（VFS 层） | ✓ | ✗ | 强降级，防手滑 + 抗主动绕过 |
| **L1** | ptrace / proot | 内核（`ptrace` 拦 syscall） | ✓ | ✓ | 降级，开销大 |
| **L0.5** | LD_PRELOAD | 进程自己的 libc | ✗ | ✓ | 弱降级，**只防手滑** |
| **L0** | 无沙箱 | — | — | — | 现状（Android/Termux 默认） |

> 建议对外文案统一为："沙箱后端 = `bwrap` / `landlock` / `preload` / `none`；仅 `bwrap` 是安全边界，其余为**防误操作**的降级护栏。"

---

## 5. 与 trilobite 的集成

### 5.1 能力探测与降级顺序

现状（全部在 `src/trilobite/sandbox.py`）：

- `bwrap_available()`（`sandbox.py:140`，`@lru_cache(maxsize=1)`）→ 用 `bwrap --ro-bind / / ... -- true` 探活。
- 调用点：`tools/bash.py:164`（`use_sandbox = use_bwrap and bwrap_available()`）、`sandbox.py:225`（`FileSandbox.__init__` 里 `self.enabled = enabled and bwrap_available()`）、`server.py:1200`（`_fs_tmp_root` 里 `if not (agent.use_bwrap and bwrap_available())`）。

建议改为**后端枚举**：

```python
# sandbox.py（建议形态，本次不实现）
Backend = Literal["bwrap", "landlock", "preload", "none"]

@lru_cache(maxsize=1)
def sandbox_backend() -> Backend:
    if not sys.platform.startswith("linux"):
        return "none"          # macOS/Windows：现有行为就是无沙箱，短路
    if bwrap_available():      # 现有探针保持不变
        return "bwrap"
    if landlock_available():   # 无特权 syscall 探测（一次 create_ruleset 拿 ABI 版本）
        return "landlock"
    if preload_available():    # 有 cc 能把 .c 编译出 .so 且有缓存
        return "preload"
    return "none"
```

- `bwrap_available()` **保留**（`server.py` 与 `bash.py` 的现有调用都是它，可先不动），另加新函数；后续统一收口到 `sandbox_backend()`。
- 探测结果**必须缓存**（现有 `lru_cache` 的约定，`doc/product/file_access.md` 明确写了"沙箱探测结果在进程内缓存"）。
- 降级顺序：`bwrap → landlock → preload → none`。**每一档失败都要继续往下探**，不能因为 landlock 探测失败就停。
- `preload_available()` 的判定应是"源码在 + 能编译成功 + `.so` 已缓存"，编译失败要缓存成 `False`（避免每次工具调用都重试编译）。

### 5.2 `use_bwrap` 会话开关语义与侧边栏 UI

- **开关语义不变**：`use_bwrap` 仍然是"沙箱开/关"，只是"沙箱"从"必然是 bwrap"变成"当前后端决定的沙箱"。字段名可以保持 `use_bwrap`（改名要动 `session.json` 兼容逻辑，收益为零；`doc/product/file_access.md` 已把旧键 `bash_sandbox` 的清理逻辑写清楚，再引入一次重命名不划算）。
- **新增可观测字段**：`GET /api/sessions/{name}/info`（`server.py:923` 附近拼的 info 字典）加一个 `sandbox_backend`，前端 `types.ts:120` 的 session 类型加同名字段。
- **侧边栏 UI**（`frontend/src/components/SessionSidebar.vue:166-181` 的 `bwrap-row`）：
  - 复选框文案建议保留 `Use bwrap` 或在降级时改成 `Use sandbox`，并把当前后端放进 title：`沙箱开关（当前后端：landlock）`。
  - 降级（backend ≠ bwrap 且 ≠ none）时在 info 面板加一行灰色提示：`Sandbox: landlock (degraded — not a security boundary)`；`none` 时提示 `bwrap unavailable — running unsandboxed`。
  - 现有 `useBwrapEnabled` 计算属性（`SessionSidebar.vue:388`，`!== false`）语义不变。
- **降级提示**：`bash.py:165-171` 现在的 `sandbox_warning` 文案（`[sandbox] bubblewrap (bwrap) is not available; bash runs without workspace isolation...`）要按后端改写：bwrap 不可但 preload 可用时应该是"runs in a degraded (preload) sandbox — not a security boundary"，只在 `none` 时才是"without workspace isolation"。

### 5.3 bash 与五个文件工具如何共用同一层

现状是**两条路径、同一个 `sandbox.py`**：

| 调用点 | 现在用的东西 |
|--------|--------------|
| `tools/bash.py:191` | `build_bwrap_argv(["bash","-c",command], [working_dir]+additional_dirs, tmp_bind=session_tmp)` → `Popen(argv, shell=False, env=clean_env())` |
| `sandbox.py:235`（`FileSandbox._run_sandboxed`） | `build_bwrap_argv([python,"-B","-E","-s",str(_WORKER)], …, tmp_bind=…)` → `subprocess.run(argv, input=json_request, env=clean_env())` |

集成建议：把"生成 argv + 环境"抽成**一个**函数，两个调用点都改用它：

```python
def build_sandbox_argv(command, writable_dirs=(), tmp_bind=None) -> tuple[list[str], dict[str, str]]:
    """返回 (argv, env)：env 已含 clean_env() + 后端所需的环境变量。"""
```

- `bwrap` 后端：`argv = build_bwrap_argv(...)`，`env = clean_env()`（**逐字节保持现有行为**，回归风险为零）。
- `landlock` 后端：`argv = [system_python(), "-c", LANDLOCK_WRAPPER, *command]`，`env = clean_env()`；wrapper 用 `ctypes` 调三个 syscall 建规则集（写权限只授 `W`），`os.execvp(command[0], command)`。规则集通过 execve 继承，所以 `bash -c` 起的所有子进程都受限。`file_ops` worker 同理（它本来就是 `python3 file_ops.py`，套 wrapper 毫无违和）。
- `preload` 后端：`argv = command`（不加包装），`env = clean_env() + {"LD_PRELOAD": prepend(现有 LD_PRELOAD, so_path), "TRILO_SANDBOX_*": ...}`。注意"prepend"而不是"覆盖"（§3.4）。

`FileSandbox.enabled`（`sandbox.py:225`）的判定从 `enabled and bwrap_available()` 变成 `enabled and backend != "none"`；`bash.py:164` 同理。`server.py:1200` 的 `_fs_tmp_root` 也要同步改（它决定文件管理器把 `/tmp` 映射到哪个 host 目录，逻辑必须与 bash/文件工具一致）。

**`/tmp` 语义的坑**：`doc/product/file_access.md` 现在明确承诺"bash 写 `/tmp/foo` 与 `read`/`write`/`edit`/`glob`/`grep` 看到的 `/tmp/foo` 是同一个文件，路径原样传递、不做任何重写"。在 `landlock` 后端下这条**会破**（不能映射 `/tmp`）→ 两个选择：(a) 该档让 `/tmp` 就是宿主 `/tmp`（与 `use_bwrap=false` 时一致，文档里加一句"降级后端下 `/tmp` 为宿主共享"）；(b) 为了 `/tmp` 私有化专门上 `preload` 后端。推荐 (a) + 文档说明；`preload` 档则保留私有 `/tmp`。

### 5.4 打包与分发

| 方案 | 做法 | 问题 | 判定 |
|------|------|------|------|
| A. wheel 里带预编译 `.so` | 用 NDK 交叉编译 `aarch64-linux-android` | PyPI/uv 的 platform tag 只认 `linux_x86_64`/`linux_aarch64`（glibc），**没有 `android` tag**；装进 Termux 时 `uv` 会认为"平台不匹配"或装上了但 `.so` 是 glibc 的（`linker64` 加载不了）。另外仓库 `.gitignore` **全局忽略 `*.so`**（`.gitignore:4`），要进包得靠 `MANIFEST.in` 的 `recursive-include`（它绕过 `.gitignore`，与 `static/` 同一招，`MANIFEST.in` 里的注释已经说明了这点） | **不推荐** |
| B. 运行时编译（源码进 wheel） | 把 `sandbox_guard.c` 打进 wheel（`recursive-include src/trilobite/sandbox_c *.c`），首次用时找 `cc`/`clang`/`gcc` 编译到 `~/.config/trilobite/sandbox/libtrilo_guard_<arch>.so` 并缓存 | Termux 上 `pkg install clang` 后 `cc` 可用；编译约 1 秒，只做一次；编译失败则降级到 `none`；**无架构/ABI 耦合**（用目标自己的编译器） | **推荐** |
| C. 纯 Python 实现 preload | 不可能（LD_PRELOAD 必须是 `.so`） | — | 排除 |
| D. 完全不做 C（只做 Landlock） | Landlock 用 `ctypes` 纯 Python（§2） | 丢掉 `/tmp` 重写能力 | **推荐的**首选降级档，与 B 不冲突 |

其它打包注意：

- `pyproject.toml`（`version = "1.5.13"`，`include-package-data = true`，setuptools 后端）无需改；只需在 `MANIFEST.in` 加一条 `recursive-include`。
- 编译产物必须落在**用户配置目录**（`~/.config/trilobite/`，与 `config.py` 的 seed 逻辑、`access_token.txt` 同处），不要写进 `site-packages`（只读、且升级丢）。
- 编译产物**不在 git 里**，所以仓库的 `.gitignore`（`*.so`）不用动 —— 只在 wheel 里带 `.c` 源码。
- `sandbox.guard.c` 需要 `#ifdef __linux__`；非 Linux 平台永不编译。

### 5.5 对 Windows / macOS 的影响

- 现状：`bwrap_available()` 在非 Linux 上本来就返回 `False`（`FileNotFoundError` / 探针失败）→ bash 与文件工具都走"无沙箱"分支，只有一句警告。
- 新方案必须显式**平台短路**：`sandbox_backend()` 的第一行 `if not sys.platform.startswith("linux"): return "none"`，否则 macOS 上会去试 Landlock 的 syscall 号（Linux 专属的 444/445/446），拿到 `ENOSYS` 之外的行为（可能有风险）或误判。
- macOS 的 `DYLD_INSERT_LIBRARIES` 受 SIP 限制（对系统二进制无效），且需要单独编译 Mach-O `.dylib` —— **本轮不做**，Windows 更没有等价机制。
- 净效果：Windows/macOS 行为**完全不变**（仍是 `none`），只是多了一行更准确的提示文案。

---

## 6. 推荐方案与分阶段实施建议

### 分阶段路线

| 阶段 | 内容 | 涉及文件 | 风险 |
|------|------|----------|------|
| **P0**（本文） | 调研报告 | `doc/draft/degraded_sandbox.md` | 无 |
| **P1** | 后端抽象与探测：`sandbox_backend()` + `landlock_available()`；**只加探测与文案，不改执行路径**（`bwrap` 分支原样） | `sandbox.py`、`tools/bash.py`、`server.py:1200`、`SessionSidebar.vue`、`types.ts`、`doc/product/file_access.md` | 低：bwrap 行为逐字节不变 |
| **P2** | **Landlock 后端**（`ctypes` 纯 Python，无 C）：`build_sandbox_argv` 返回 `(argv, env)`，bash + `FileSandbox` 共用 | `sandbox.py`（新）、`sandbox_landlock.py`（新，建议独立模块）、`tools/bash.py`、`tool_call.py` | 中：需真机验证内核支持与 `execve` 继承 |
| **P3** | **LD_PRELOAD 后端**（C 源码 + 运行时编译 + `.so` 缓存 + `/tmp` 重写） | `sandbox_guard.c`（新）、`sandbox.py`、`MANIFEST.in` | 中高：接口覆盖面靠测试表兜底 |
| **P4**（可选） | 若 PATH 里有 `proot`，作为 L1 档接进来（比自研 ptrace 引擎务实得多） | `sandbox.py`、`doc/product/file_access.md` | 中 |

### 推荐结论

1. **P1 + P2 先做**：Landlock 的性价比远高于 preload（纯 Python、零打包、覆盖静态二进制、`env -i` 逃不掉）。若真机探测发现内核没开 Landlock，再评估 P3。
2. **P3 只作为最后一级**：只在"Landlock 不可用 **且** 我们需要 `/tmp` 私有化"时才启用；文案上明确标 degraded。
3. **不要**试图把 `/tmp` 私有化在 Landlock 档里"顺手做了"（做不到，别写半吊子）。
4. 若最终只落地 P2，`use_bwrap` 开关与 UI 也值得保留——它仍然是"有护栏 / 无护栏"的用户可见开关。

---

## 7. 风险与验证方式

### 7.1 风险

| 风险 | 缓解 |
|------|------|
| 用户误以为降级沙箱是安全边界 | UI 与 bash 结果文案都写明 `degraded — not a security boundary`；文档同步 |
| Landlock 在 Termux 内核上不可用（`CONFIG_SECURITY_LANDLOCK` 未开 / 被 sysctl 关） | 探测失败即继续降级；不做任何"假设可用"的代码路径 |
| 运行时编译失败（没装 `clang`） | 缓存 `False`，降级 `none`，提示"install clang to enable the degraded sandbox" |
| 拦截接口不全导致"看起来拦住了其实没有" | §7.2 的测试表必须逐项跑过；**没测过的接口不算拦住了** |
| bwrap 路径被改坏（本 WI 之外的最大回归风险） | P1 阶段强制唯一前提：bwrap 后端的 argv/env 逐字节等于今天；加一个对比测试 |
| 用户环境已有 `LD_PRELOAD`（Termux 的 `libtermux-exec.so`）被覆盖 | 拼接而非覆盖（§3.4） |
| `_fs_tmp_root` / `session_tmp_dir` 与后端不一致 → 文件管理器看到的 `/tmp` 与工具看到的不是一处 | 所有 `/tmp` 映射判断统一走 `sandbox_backend()` 一个函数 |

### 7.2 验证方式（Termux 真机检查清单）

在 Termux 上手跑（每条都应给出"期望"）：

```bash
# 0) 基线：确认 bwrap 真的不可用（现有探针）
bwrap --ro-bind / / --dev /dev --proc /proc --die-with-parent -- true; echo "bwrap rc=$?"   # 期望非 0

# 1) Landlock 支持探测（内核 5.13+；444/445/446 是三个 syscall 号）
python3 - <<'PY'
import ctypes, os
libc = ctypes.CDLL("libc.so", use_errno=True)
# landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION=1) 返回 ABI 版本
n = libc.syscall(444, None, 0, 1)
print("landlock abi:", n, "errno:", ctypes.get_errno())
PY

# 2) LD_PRELOAD 是否真的生效（bionic 上最基本的验证）
cat > /tmp/t.c <<'EOF'
#include <stdio.h>
__attribute__((constructor)) static void hi(void){ fprintf(stderr, "PRELOAD OK\n"); }
EOF
cc -shared -fPIC -o /tmp/t.so /tmp/t.c && LD_PRELOAD=/tmp/t.so /bin/echo hello   # 期望 stderr 有 PRELOAD OK

# 3) Termux 自己的 preload 库确实在场（证明机制可行 + 我们要拼接而非覆盖）
echo "$LD_PRELOAD"; ls -l $PREFIX/lib/libtermux-exec.so

# 4) 静态二进制绕过验证（记录现状，确认这是已知边界）
#    go build 一个 hello 后 LD_PRELOAD=... ./hello  → 期望无 PRELOAD OK

# 5) /proc 可用性（方案前提）
cat /proc/self/status | head -3; ls /proc/self/fd | head -3
```

若做 P3，还需要一张**拦截接口测试表**（每行都是"用被拦的入口以写模式碰一个白名单外路径，期望 `EROFS`；碰白名单内路径，期望成功"）：

| 入口 | 用例 | 期望 |
|------|------|------|
| `open`/`__open_2` | `open("/etc/x", O_WRONLY\|O_CREAT, 0644)` | `-1`/`EROFS` |
| `fopen` | `fopen("/etc/passwd","r+")` | `NULL`/`EROFS` |
| `openat(dirfd)` | `openat(fd_of_/etc, "x", O_WRONLY)` | `-1`/`EROFS` |
| `unlink` | `unlink("/etc/hosts")` | `-1`/`EROFS` |
| `rename` 跨端 | `rename("/w/a", "/etc/b")` | `-1`/`EROFS` |
| `mkdir` | `mkdir("/opt/newdir", 0755)` | `-1`/`EROFS` |
| 软链接逃逸 | `ln -s /etc /w/link` 后 `open("/w/link/x", O_WRONLY)` | `-1`/`EROFS` |
| `/tmp` 重写 | `open("/tmp/foo", O_WRONLY\|O_CREAT)` | 落到 `session_dir/tmp/foo` |
| `/tmpfoo` 不误匹配 | `open("/tmpfoo", O_WRONLY)` | `-1`/`EROFS` |
| 只读放行 | `open("/etc/hosts", O_RDONLY)` | 成功 |
| 白名单内 | `open("$WORK/ok", O_WRONLY\|O_CREAT)` | 成功 |
| `execve` 补环境 | `env -i bash -c 'echo $LD_PRELOAD'` | 仍含 `libtrilo_guard.so` |
| 静态二进制 | Go 产物写 `/etc/x` | **期望拦不住**（已知边界，写进文档） |

### 7.3 仓库内可验证的部分（本 WI 无法执行）

- 本仓库**没有 pytest 测试目录**、也没有 CI workflow（`.github/` 下无 workflows）；前端有 `vitest` 依赖但 `frontend/package.json` 的 scripts 里只有 `dev`/`build`/`typecheck`，没有 `test`。所以"验证"在本项目里的默认形态是：真机手跑清单 + `npm run typecheck` + `./build.sh`。
- 本轮是纯文档变更，不触发构建；验证 = `git diff` 检查 + 人工 review。

---

## 附录 A：涉及的文件清单（调研路径）

| 文件 | 与本调研的关系 |
|------|----------------|
| `src/trilobite/sandbox.py` | `BWRAP_BASE_ARGS`、`_GPU_DEVICE_PATHS`、`_DROP_ENV`、`clean_env()`、`system_python()`、`bwrap_available()`（:140）、`session_tmp_dir()`、`build_bwrap_argv()`、`FileSandbox`（:209，`enabled` 判定 :225，`_run_sandboxed` :235）。**降级后端的落点** |
| `src/trilobite/tools/bash.py` | `use_sandbox` 判定（:164）、`sandbox_warning`（:165）、`build_bwrap_argv` 调用（:191）、`_SANDBOX_DENIAL_MARKERS`/`_SANDBOX_DENIAL_HINT`（:15/:21，`EROFS` 约定） |
| `src/trilobite/file_ops.py` | 文件操作 worker：`request`/`run_op`/`main`（:559/:564/:576），stdin JSON → stdout JSON 协议；仅用标准库 |
| `src/trilobite/tool_call.py` | `use_bwrap` 传入 bash（:274）、构造 `FileSandbox`（:283-287，`tmp_bind=session_dir/"tmp"`） |
| `src/trilobite/server.py` | `/api/sessions/{name}/bwrap` 端点（:725-741）、session info 的 `use_bwrap`（:923）、`_fs_tmp_root`（:1191，判定 :1200）、`session_tmp_dir` 使用（:1375） |
| `src/trilobite/agent.py` | `use_bwrap` 属性与 `set_use_bwrap`（:1044-1058，子 agent 继承）、session.json 读写（:1825） |
| `src/trilobite/image_storage.py` | `session_tmp_dir` 使用（:164）——`/tmp` 语义变化的间接受影响方 |
| `src/trilobite/wbs_scheduler.py` / `wbs_tools.py` | `session_tmp_dir` 使用（:170 / :329） |
| `frontend/src/components/SessionSidebar.vue` | `Use bwrap` 行（:164-171，`bwrap-toggle` :166）、`useBwrapEnabled`（:388） |
| `frontend/src/store.ts`（:1076）、`frontend/src/types.ts`（:120） | `use_bwrap` 的前端状态与类型 |
| `doc/product/file_access.md` | 沙箱挂载布局、`/tmp` 语义、`clean_env()`、被拒反馈。**行为变更必须同步更新这里** |
| `pyproject.toml` / `MANIFEST.in` / `.gitignore` | 打包（setuptools + `include-package-data`；`MANIFEST.in` 的 `recursive-include` 绕过 `.gitignore`；`.gitignore:4` 忽略 `*.so`） |

## 附录 B：参考与外部事实的可靠性说明

本报告涉及的外部平台事实（bionic 的 `AT_SECURE` 行为、Android 内核 `CONFIG_USER_NS`、Landlock 的 syscall 号与继承语义、`libtermux-exec.so` 的实现方式）来自通识，**没有在 Termux 真机上逐条验证**。§7.2 给了最小验证脚本，P1/P2 实施前应先在目标设备上跑一遍再写代码。文档内已把每条外部断言与对应的验证动作并列，便于实施时核对。
