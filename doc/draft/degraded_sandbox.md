# 降级沙箱调研：bwrap 不可用时用 LD_PRELOAD 近似隔离（面向 Termux）

> 状态：调研报告（不实现功能）。对应 WBS `WI00007` / `WI00009`。
>
> **实测环境**：目标设备是 Termux（aarch64）上跑的 proot-distro Debian rootfs，`uname -r` = `6.2.1-PRoot-Distro`。
> 本文标 **[实测]** 的结论都在该设备上跑过，命令与输出见 §8。
>
> 结论先行：Termux 上 bwrap 必然不可用（无 user namespace）。能拿到的降级手段里，**路径重写**（把 `/tmp` 映射到会话私有目录）用 **LD_PRELOAD** 最划算且实测可行，**proot** 覆盖更全但在这台机器上**嵌套不可用**（exit 182，§8.3），**Landlock 在这个内核上是 `ENOSYS`**（§8.2）。建议的降级阶梯是
> `bwrap → proot(探针通过才用) → preload + TMPDIR → 无沙箱`。

---

## 0. 结论摘要

| # | 结论 | 依据 |
|---|------|------|
| 1 | Termux 上 LD_PRELOAD 可用，且**已有官方先例**：Termux 自带的 `libtermux-exec.so` 就是靠 `LD_PRELOAD` 拦截 `execve` 重写 shebang 路径来工作的 | §1.2 |
| 2 | Termux 上 bwrap 必然不可用：内核无 user namespace，无 `CAP_SYS_ADMIN` 无法 `mount(2)` | §1.3 **[实测]** `unshare -m` → `EPERM`，`unshare -U` → `EINVAL` |
| 3 | **Landlock 在这个内核上是 `ENOSYS`**——虽然它是 Linux 5.13+ 里最适合"全盘只读 + 白名单可写"的无特权机制，但 Android/GKI 内核没编进去，不能作为主方案 | §8.2 **[实测]** syscall 444 → `ENOSYS` |
| 4 | LD_PRELOAD 的**致命短板是静态链接二进制**（Go / Rust-musl / busybox-static）与直接 `syscall()`；这两类在 Termux 里非常常见 | §1.5、§4.1 **[实测]** `gcc -static` 产物无视 preload，直接写到共享 `/tmp` |
| 5 | LD_PRELOAD 的**核心价值是路径重写**——把 `/tmp/...` 改写到会话私有目录。**[实测]** 30 行 interposer 就把 `bash` 重定向与 `python3 open()` 正确重写了 | §3.3、§8.4 |
| 6 | **proot 不可嵌套**：我们已在一个 proot 里时，再起内层 proot 一律 exit **182**（= proot 内部 ELF loader 的 `FATAL()`），静态二进制同样失败，`PROOT_NO_SECCOMP=1` 无效；但 `strace`/`PTRACE_TRACEME` 都正常 → 不是内核禁 ptrace，是 proot 自身的双层打架 | §8.3 **[实测]** |
| 7 | 叠加 **`TMPDIR=<session>/tmp`** 是零成本的补充：Go 的 `os.TempDir()`、Python `tempfile` 等自动落到会话私有区，能兜住一部分静态二进制 | §3.3、§6 |
| 8 | 打包上不应把 `.so` 塞进 wheel（bionic 目标需要 NDK 交叉编译，PyPI 的 linux wheel tag 覆盖不了 Android；且仓库 `.gitignore` 已全局忽略 `*.so`）。可行路径是**把 C 源码打进 wheel，首次运行时用系统 `cc` 编译并缓存** | §5.4 **[实测]** rootfs 里 `gcc`/`cc` 可用，编译 30 行 interposer 一次成功 |
| 9 | 无论哪档降级，都只应宣称"防手滑不防恶意"；`use_bwrap` 开关语义与侧边栏 UI 可以保持不变，只需额外暴露当前后端名 | §5.2、§5.5 |

---

## 1. Termux 约束

### 1.1 运行时环境要点

| 项 | 值 / 说明 |
|----|-----------|
| libc | **bionic**（Android 的 BSD 派生 libc），不是 glibc/musl；缺 `__libc_*` 系列符号，`%m`/GNU 扩展有差异。**注意**：trilobite 跑在 proot-distro 的 Debian rootfs 里时 libc 是 glibc，两种形态都要考虑 |
| 动态链接器 | `/system/bin/linker64`（aarch64）/ `linker`（32 位）。**不是** `/lib/ld-linux-aarch64.so.1` |
| 前缀 | `$PREFIX=/data/data/com.termux/files/usr`（`/data/user/0/...` 是同一处的另一路径），非 FHS 布局 |
| 用户 | 单用户，uid 是应用 uid（如 `u0_a123`），无 root；`CapEff: 0` |
| 架构 | 主要是 `aarch64`，另有 `arm`/`x86_64`/`i686` |
| SELinux | enforcing；应用域受限（`untrusted_app`），不能 `mount`、`/dev/fuse` 打不开 |
| 进程状态 | proot 里 `NoNewPrivs: 1` + `Seccomp: 2`（2 层过滤器）——proot 的 seccomp 加速 |

### 1.2 LD_PRELOAD 的支持与限制

**支持**：动态链接的命令行工具都走动态链接器，`LD_PRELOAD` 被正常读取。证据是 Termux 官方自己就用它：

- `libtermux-exec.so` 位于 `$PREFIX/lib/`，由 shell 启动时通过环境里的 `LD_PRELOAD` 注入，拦截 `execve` 把 `#!/bin/sh` 改写成 `#!/data/data/com.termux/files/usr/bin/sh`。
- 这说明：注入机制可用、`$PREFIX` 下的编译产物能被正常 preload、**"在 execve 里改路径"这个动作在 Termux 上验证过**——正是我们做 `/tmp` 重写要用的。

**限制**：

| 限制 | 影响 |
|------|------|
| 必须是**同架构 + 同 libc** 编译的 `.so`（bionic 与 glibc 不能混用） | 不能靠"从 PyPI 装个 manylinux 预编译库"解决（§5.4） |
| bionic 在 `AT_SECURE` 时忽略 `LD_PRELOAD`/`LD_LIBRARY_PATH`（setuid/setgid 可执行文件） | Termux 里基本没有 setuid 二进制，影响小；但一旦目标是 setuid，沙箱静默失效 |
| Android 7+ 的 linker namespace 限制 | 不影响我们——只依赖 `libc.so` |
| `LD_PRELOAD` 只对**动态链接**进程生效 | 静态二进制完全绕过（§1.5） |
| libc **内部调用**是否走 PLT 可被拦截，需实测 | `fopen`/`opendir`/`stat` 等高层入口最终进 `__openat`，但同 `.so` 内调用是否经过 PLT 不在文档里承诺（§3.1 备注） |
| 环境变量可被读取 = 配置可被伪造 | 白名单配置放在环境变量里，程序自己能改自己的环境（§3.4），只算"防手滑"级别 |

### 1.3 无 root、无 user namespace、无 mount

- Android 内核通常**不开** `CONFIG_USER_NS`，即使开了也被 SELinux 挡住。
- **[实测]** `unshare -m true` → `Operation not permitted`；`unshare -U true` → `Invalid argument`。
- 没有 `CAP_SYS_ADMIN` → `mount(2)`/`pivot_root(2)` 不可用 → **无法用 bind mount 表达"全盘只读 + 白名单可写"**，也无 `chroot`（`CAP_SYS_CHROOT`）。
- 这正是 `sandbox.bwrap_available()` 的探针在 Termux 上必然返回 `False` 的原因（bwrap 第一步就是 `clone(CLONE_NEWUSER|CLONE_NEWNS)`）。所以现状就是 Android 上**永远**走"无隔离裸跑"分支。

### 1.4 /proc 限制

- Android 9/10+ 对应用收紧 `/proc`：`hidepid` 语义、`/proc/net` 不可读、`/proc/<pid>/cmdline` 对非本进程受限。
- 影响：LD_PRELOAD 方案不依赖 `/proc`（路径解析靠 `getcwd`/`realpath`，只有处理 `dirfd` 时才用 `/proc/self/fd/N`，那是自己的 `/proc/self`，可用）；ptrace/proot 依赖自己的进程树，没问题。

### 1.5 静态链接二进制与直接 syscall 绕过

LD_PRELOAD 路线的**结构性硬伤**，在 Termux 上尤其突出：

- Go 编译产物默认静态（`CGO_ENABLED=0`），`pkg install golang` 之后模型跑的 `go build` 结果不受 preload 影响。
- Rust 的 `*-unknown-linux-musl` 目标静态；`busybox-static` 一类工具同理。
- `syscall(SYS_openat, ...)` 或内联汇编直接进内核，跳过 libc 的符号解析。

**[实测]** `gcc -static` 出来的二进制在开了 preload 的环境里照样把文件写到了真实的共享 `/tmp/static.txt`（§8.5）。

对比：Landlock 与 ptrace 都不受此影响（前者内核 VFS 层判定，后者拦系统调用本身）——但 Landlock 本机不可用、proot 嵌套不可用（§8）。

### 1.6 现成替代的可获得性

| 方案 | 需要什么 | Termux 可得性 | 结论 |
|------|----------|---------------|------|
| `proot` / `proot-distro` | 无特权（`ptrace` 自己的子进程） | **官方仓库有包**，proot-distro 是 Termux 生态主流方案 | 单层可用；**[实测] 嵌套不可用**（exit 182，§8.3） |
| `bwrap` | user namespace + mount namespace | **不可得**（§1.3） | 现有 L3 档 |
| `Landlock` | 内核 5.13+ 且 `CONFIG_SECURITY_LANDLOCK=y`；无特权 | **[实测] 本机 `ENOSYS`**（kernel 6.2.1-PRoot-Distro） | 不可用 |
| `seccomp` user notification | 内核 5.0+ 且 `CONFIG_SECCOMP_FILTER`；**不能改写系统调用参数（路径）**，只能放行/拒绝/注入 fd | Android 有 seccomp（zygote 装的那层只能叠加更严格），unotify 支持不确定 | 只能当拒绝清单，不能做主方案 |
| `chroot` | root / `CAP_SYS_CHROOT` | 不可得 | 排除 |
| `FUSE` 文件系统重写 | `/dev/fuse` + `CAP_SYS_ADMIN` 挂载 | 非 root 打不开 `/dev/fuse`，SELinux 也拦 | 排除 |
| `gvisor` | KVM（不可得）或 ptrace 平台 | Android 上无人维护、体积/兼容性差 | 排除 |

---

## 2. 可行机制对比

| 机制 | 权限门槛 | Termux 可得性 | 覆盖静态二进制 / 直接 syscall | 能重写路径（`/tmp` 私有化） | 运行时开销 | 判定 |
|------|----------|---------------|------------------------------|------------------------------|------------|------|
| **bwrap**（namespace + 只读 bind） | 无特权但需 user ns | ✗（no userns） | ✓ | ✓（bind mount） | 几乎为零 | L3，非 Linux 桌面不可得 |
| **proot**（ptrace 拦截 + `-b` 绑定） | 无特权 | ✓ 官方包；**[实测] 已在内层时不可用** | ✓ | ✓（改内存里的路径串） | 高（数倍 syscall 减速，seccomp 加速可缓解） | L2，**探针通过才用** |
| **Landlock**（内核 LSM 权限位） | 无特权 | **[实测] `ENOSYS`** | ✓ | ✗（只限制，不映射） | 几乎为零 | 本机不可用 |
| **seccomp user notification** | 无特权 | 不确定 | ✓ | ✗ | 低 | 只能做拒绝清单增强 |
| **LD_PRELOAD** | 无特权 | ✓（`libtermux-exec` 先例） | **✗** | ✓（改路径串后转发） | 微秒级 | **L1，实测可用，兜底主力** |
| **FUSE / chroot / gvisor** | root / `/dev/fuse` / KVM | ✗ | — | — | — | 排除 |
| 无沙箱 | — | ✓ | — | — | — | 现状降级 |

**关于 Landlock（记录一下为什么不在阶梯里）**：它本是最贴合需求的无特权机制（`handled_access_fs` 只声明写类权限位 = "读不声明→全盘可读"，规则只对白名单目录授写权限；规则集经 `execve` 继承、不可撤销；用三个 syscall + `ctypes` 即可，零 C 代码）。但**目标内核 `ENOSYS`**，所以它只能作为"如果将来的内核有就顺手用上"的可选探测项，不能当主路径。

**关于 proot**：它是唯一同时覆盖"静态二进制"与"路径重写"的无特权方案。但它不提供只读约束（`-b` 没有 ro 语义，它只是路径翻译器，不阻止任何写入）——所以即便用上 proot，写入边界仍然要靠 LD_PRELOAD。叠加本机的嵌套失败，**proot 只在"trilobite 直接跑在 Termux(bionic) 上、且探针 `proot /bin/true` 返回 0"时才启用**。

---

## 3. LD_PRELOAD 方案细节（WI 第 3 点的逐条回应）

设计：一个 `libtrilo_guard.so`，被 `LD_PRELOAD` 进目标进程，拦截文件系统相关 libc 符号，做路径解析 → 决策 → 放行/拒绝（拒绝统一返回 `EROFS`，见 §3.3 末）。

### 3.1 需要拦截的接口清单

| 类别 | 符号 | 备注 |
|------|------|------|
| 打开 | `open`、`open64`、`__open_2`、`openat`、`openat64`、`__openat_2`、`openat2`、`creat`、`creat64` | Android 的 fortify 会走 `__open_2`/`__openat_2`；`openat2` 带 `struct open_how`，注意 `RESOLVE_*` 标志（老内核 `ENOSYS`，原样转发） |
| 流/目录 | `fopen`、`fopen64`、`freopen`、`fdopen`、`opendir` | `fdopen` 只接受已有 fd，无法判定来源 → 只拦截**产生新 fd** 的入口 |
| 元数据修改 | `rename`、`renameat`、`renameat2`、`link`、`linkat`、`symlink`、`symlinkat`、`unlink`、`unlinkat`、`mkdir`、`mkdirat`、`rmdir`、`truncate`、`truncate64`、`ftruncate`、`ftruncate64`、`mknod`、`mknodat` | `rename`/`link` 跨目录时**两端都要检查**；`symlink` 的目标串不检查（内核 `symlink()` 不解析它），但**后续解析会**，所以 `realpath` 必须解析到最终路径再判定 |
| 权限/属主 | `chmod`、`fchmod`、`fchmodat`、`chown`、`lchown`、`fchown`、`fchownat`、`utime`、`utimes`、`utimensat` | 防"改 000 再删"之类破坏；属主修改非 root 本就失败 |
| 扩展入口 | `execve`、`execv`、`execvp`、`execvpe`、`posix_spawn`、`posix_spawnp`、`system`、`popen` | 用于**补回** `LD_PRELOAD`/白名单变量（§3.4） |
| 进程/内存 | `ptrace`、`process_vm_writev` | 可选：拒绝 `ptrace` 可挡住"用调试器改别人" |

**必须实测的点（不能靠文档假设）**：bionic 里 `fopen()`/`opendir()`/`stat()` 等高层入口内部对 `__openat` 的调用**是否经过 PLT**。若不经 PLT，这些入口会绕过拦截，必须逐个补拦。**做法**：§7.3 的测试表逐项在真机上跑一遍正反例。
> **[实测]** 在 glibc rootfs 里 `bash` 的重定向（`open`）与 `python3` 的 `open()`（`open64`）都**被成功拦截并重写**（§8.4）；bionic 上的 `fopen`/`stat` 覆盖仍待验证。

**不拦的接口（明确接受）**：`stat`/`lstat`/`access`/`readlink` 等**只读**入口——策略是"全盘可读"，只读入口不需要拦。

### 3.2 路径解析

拦截函数的处理流水线：`(dirfd, pathname)` → 绝对化 → 归一 → 判定。

1. **取原始串**：`pathname` 为 `NULL` → 转发原函数让其返回 `EFAULT`。
2. **绝对化**：
   - `pathname[0] == '/'` → 已是绝对路径。
   - 相对路径 + `dirfd == AT_FDCWD` → 前缀 `getcwd()`。
   - 相对路径 + `dirfd >= 0` → 前缀 `readlink("/proc/self/fd/<dirfd>")`（自己的 `/proc/self`，可用；失败则保守拒绝）。
3. **归一化**：纯词法消 `..`/`.`/连续 `/`（不访问文件系统，抗 TOCTOU）。
4. **符号链接**：
   - 已存在的最终路径用 `realpath()`；
   - **不存在的目标**（`write` 新文件、`mkdir`）对父目录 `realpath()` 再拼 basename；
   - 用解析后的路径判定 —— "工作区内的软链接指向工作区外"会被正确拒绝（比 `file_access.py` 的**词法**检查更强，与 bwrap 一致）。
5. **特殊路径**：
   - `/proc/self/fd/N`：`readlink` 出真实目标后按真实目标判定（否则 `open("/proc/self/fd/3", O_WRONLY)` 会绕过）。
   - `/proc/self/root/...`：归一化后按 `/...` 判定；`/proc/self/mem` 直接拒绝写。
   - `O_TMPFILE`：目标无名 inode 落在**该目录** → 按目录判定。
   - 空串、超长（`PATH_MAX`）、含非法字节：拒绝。
6. **大小写**：`$PREFIX` 在 ext4/f2fs 上大小写敏感，按字节比较；若白名单在 `/sdcard`（大小写不敏感）是已知差异。

### 3.3 访问决策表

设白名单 `W = {working_dir} ∪ allowed_dirs(全局) ∪ additional_dirs(按会话)`（与 `file_access.py` 的有效授权集一致），会话私有临时区 `T = session_dir/tmp`。

| 操作 | 目标（归一化后） | 决策 |
|------|------------------|------|
| 任何**只读**打开（`O_RDONLY`，无 `O_CREAT`/`O_TRUNC`/`O_APPEND`） | 任意路径 | **放行**（全盘只读） |
| 写类打开（`O_WRONLY`/`O_RDWR`/`O_CREAT`/`O_TRUNC`/`O_APPEND`）、`creat` | 在 `W` 内 | 放行 |
| 同上 | 以 `/tmp` 开头 | **重写**成 `T` 下路径后放行（见下） |
| 同上 | 其他 | **拒绝：`-1`, `errno = EROFS`** |
| `mkdir`/`rmdir`/`unlink`/`rename`/`link`/`symlink`/`truncate`/`chmod`/`chown` | 目标（`rename`/`link` 两端）在 `W` 内 | 放行 |
| 同上 | 目标在 `/tmp` 下 | 重写到 `T` 后放行 |
| 同上 | 其他 | 拒绝：`EROFS` |
| 任何操作 | `W` 内的软链接指向 `W` 外 | 按**解析后**路径判定 → 拒绝 |
| 只读打开 `/tmp/...` | — | 也**重写**到 `T` 下（否则 bash 写 `/tmp/foo`、`read` 读 `/tmp/foo` 不是同一个文件，破坏 `doc/product/file_access.md` 的"路径原样传递、不做任何重写"不变量，见 §5.3） |

**拒绝用 `EROFS` 而不是 `EACCES` 是刻意的集成决定**：`tools/bash.py` 的 `_SANDBOX_DENIAL_MARKERS` 匹配 `"Read-only file system"` 并追加 `_SANDBOX_DENIAL_HINT`（引导模型走 `read` 申请授权）。返回 `EROFS` 后 `perror` 打印的正是 `"Read-only file system"`，这条提示链路**一行不用改**就能复用。

**重写 `/tmp` 的实现要点**（LD_PRELOAD 档的核心价值）：

- 重写发生在 libc 侧、系统调用之前 —— 复制到栈上缓冲区再改（调用方可能传只读常量串，不能原地改），长度按 `PATH_MAX`。
- `/tmp` 匹配必须是**路径分隔符感知的前缀匹配**（`/tmpfoo` 不能误匹配）—— 照抄 `file_access.is_within_directory` 的规则。
- `T` 的路径由环境变量传给 `.so`（如 `TRILO_SANDBOX_TMP`）。
- **再加一层 `TMPDIR=<T>`**（零成本）：Go 的 `os.TempDir()`、Python `tempfile`、以及大量尊重 `TMPDIR` 的 CLI 会自动落到会话私有区——**这能兜住一部分走不到我们 interposer 的静态二进制**。

### 3.4 子进程继承、setuid/execve 逃逸、环境净化

**继承**：`LD_PRELOAD` 与白名单变量都是普通环境变量，`fork`+`execve` 天然继承。要额外处理：

1. **`execve` 拦截里补环境**：程序若 `clearenv()` 后 exec（`env -i bash`），子进程丢 `LD_PRELOAD`。在拦截的 `execve`/`execvp`/`posix_spawn` 里把它**补回** `envp`。这是"尽力而为"——静态链接的 `env` 补不上（§4.1）。
2. **与 `clean_env()` 组合**：`sandbox.clean_env()` 的 `_DROP_ENV` 不含 `LD_PRELOAD`（只剔除 venv/conda/PYTHON*/UV_*），所以追加即可，不必改 `clean_env()`；但用户环境本来可能就有 `LD_PRELOAD`（如 Termux 的 `libtermux-exec.so`）→ 必须**拼接**（`libtermux-exec.so:libtrilo_guard.so`）而不是覆盖，否则会弄丢 Termux 的 shebang 重写。

**setuid / execve 逃逸**：

- bionic 在 `AT_SECURE`（setuid/setgid）时**忽略** `LD_PRELOAD` → 沙箱静默失效。Termux 非 root 环境里几乎没有 setuid 二进制，实践风险低，但要写进文档（§4.1）。
- `execve` 一个**静态链接**二进制 → 无拦截（用户态无法解决，只能靠 `TMPDIR` 兜）。
- 程序自己 `dlopen` 第二份 libc？bionic 的 libc 全局共享，做不到。

**环境净化**：沙箱进程一律以 `clean_env()` 为底（剥 venv/conda/PYTHON*），再叠加 `LD_PRELOAD`、`TRILO_SANDBOX_*`、`TMPDIR`。白名单路径别走命令行参数（`ps` 可见）；放环境变量可被 `/proc/self/environ` 读到，但攻击者本来就在沙箱内、且这是"防手滑"级别，可接受。

---

## 4. 安全性边界

### 4.1 绕过方式清单（逐条对比 bwrap）

| # | 绕过方式 | 在 LD_PRELOAD 档 | 在 bwrap 档 | 说明 |
|---|----------|------------------|-------------|------|
| 1 | 静态链接二进制（Go、Rust-musl、`busybox-static`） | **完全绕过** | 无效（仍受限） | §1.5，**[实测]** §8.5；`TMPDIR` 能兜住一部分 |
| 2 | 直接 `syscall(SYS_openat, ...)` / 内联汇编 | **完全绕过** | 无效 | 不需要静态链接 |
| 3 | `env -i` / `clearenv()` 后 exec 静态二进制 | 绕过（动态的靠 `execve` 拦截补回） | 无效 | |
| 4 | 未拦截的 libc 高层入口（`fopen`/`stat`/`opendir` 若不经过 PLT） | **可能绕过**，需实测 | 无效 | §3.1 待验证项 |
| 5 | setuid/setgid 可执行文件（`AT_SECURE`） | 沙箱静默失效 | 无效 | Termux 上基本不存在 |
| 6 | 通过其他进程/服务代写（`am`、`termux-api`、守护进程、unix socket） | 绕过 | **也绕过**（bwrap 只约束本进程树） | 两档共同的边界 |
| 7 | 已打开的 fd 被继承（父进程给了白名单外的可写 fd） | 绕过 | 无效 | 父进程本就在沙箱内 |
| 8 | TOCTOU / 符号链接竞态（判定与 open 之间替换路径） | 可绕过 | 无效（内核在 open 时解析） | "防手滑"定位的直接体现 |
| 9 | `/proc/self/mem`、`process_vm_writev` 改自己内存 | 可绕过（若未拦） | 无效 | |
| 10 | 删除 `libtrilo_guard.so` 后再启动新进程 | 沙箱失效 | 无效 | 放在不可写路径、每次检查存在性 |
| 11 | 挂载、namespace、`chroot` | 本就不可用 | 本就不可用 | 无特权环境共同 |

### 4.2 与 bwrap 的差距（一句话版）

bwrap 的边界由**内核**在每次系统调用时按**挂载表**判定，与进程怎么发请求无关；LD_PRELOAD 的边界由**进程自己**（被拦截的库）判定，凡是绕过 libc 的路径都不受约束。前者是隔离，后者是约定俗成的礼让。

### 4.3 能力分级

| 级别 | 后端 | 判定者 | 覆盖静态二进制 / 直接 syscall | 能映射 `/tmp` | 定位 |
|------|------|--------|------------------------------|---------------|------|
| **L3** | bwrap（namespace + 只读 bind） | 内核（挂载表） | ✓ | ✓ | 真隔离（本机不可得） |
| **L2** | proot（ptrace + `-b`） | 内核（`ptrace` 拦 syscall） | ✓ | ✓ | 路径重写完整；**本机嵌套不可用** |
| **L1** | LD_PRELOAD（+ `TMPDIR`） | 进程自己的 libc | ✗ | ✓ | **实测可用的降级主力**，只防手滑 |
| **L0** | 无沙箱 | — | — | — | 现状（Android/Termux 默认） |

> 对外文案统一为："沙箱后端 = `bwrap` / `proot` / `preload` / `none`；仅 `bwrap` 是安全边界，其余为**防误操作**的降级护栏。"

---

## 5. 与 trilobite 的集成

### 5.1 能力探测与降级顺序

现状（全部在 `src/trilobite/sandbox.py`）：

- `bwrap_available()`（`sandbox.py:140`，`@lru_cache(maxsize=1)`）→ 用 `bwrap --ro-bind / / ... -- true` 探活。
- 调用点：`tools/bash.py:164`（`use_sandbox = use_bwrap and bwrap_available()`）、`sandbox.py:225`（`FileSandbox.__init__` 里 `self.enabled = enabled and bwrap_available()`）、`server.py:1200`（`_fs_tmp_root` 里 `if not (agent.use_bwrap and bwrap_available())`）。

建议改为**后端枚举**，且**每档都必须用探针决定**（不要靠 `uname` 猜——本机 `uname -r` 是 `6.2.1-PRoot-Distro` 这种非标准串，猜法一定翻车）：

```python
# sandbox.py（建议形态，本次不实现）
Backend = Literal["bwrap", "proot", "preload", "none"]

@lru_cache(maxsize=1)
def sandbox_backend() -> Backend:
    if not sys.platform.startswith("linux"):
        return "none"              # macOS/Windows：现有行为就是无沙箱，短路
    if bwrap_available():          # 现有探针，保持不变
        return "bwrap"
    if proot_available():          # 跑 `proot /bin/true`，rc == 0 才算
        return "proot"
    if preload_available():        # 能编译出 .so 且已缓存（§5.4）
        return "preload"
    return "none"
```

- `bwrap_available()` **保留**（现有调用点先不动），另加新函数；后续统一收口到 `sandbox_backend()`。
- 探测结果**必须缓存**（现有 `lru_cache` 约定，`doc/product/file_access.md` 明确写了"沙箱探测结果在进程内缓存"）。
- **`proot_available()` 必须是真探针**：本机上 `which proot` 有结果但实际执行是 exit 182（§8.3）——按"存在即用"会把每个 bash 都跑成 182。探针 `proot /bin/true` 一次就够。
- `preload_available()` 判定："源码在 + 能编译成功 + `.so` 已缓存"；编译失败缓存成 `False`，避免每次工具调用都重试。

### 5.2 `use_bwrap` 会话开关语义与侧边栏 UI

- **开关语义不变**：`use_bwrap` 仍是"沙箱开/关"，只是"沙箱"由当前后端决定。字段名保持 `use_bwrap`（改名要动 `session.json` 兼容逻辑，收益为零）。
- **新增可观测字段**：`GET /api/sessions/{name}/info`（`server.py:923` 附近）加 `sandbox_backend`，前端 `types.ts:120` 加同名字段。
- **侧边栏 UI**（`frontend/src/components/SessionSidebar.vue:164-171` 的 `bwrap-row`）：
  - 复选框文案保留 `Use bwrap`（或降级时改 `Use sandbox`），当前后端放进 title：`沙箱开关（当前后端：preload）`。
  - 降级（backend ≠ bwrap）时 info 面板加一行灰色提示：`Sandbox: preload (degraded — not a security boundary)`；`none` 时 `bwrap unavailable — running unsandboxed`。
  - 现有 `useBwrapEnabled`（`SessionSidebar.vue:388`，`!== false`）语义不变。
- **降级提示**：`bash.py:166` 的 `sandbox_warning` 文案要按后端改写：bwrap 不可但 preload 可用时是"runs in a degraded (preload) sandbox — not a security boundary"，只在 `none` 时才是"without workspace isolation"。

### 5.3 bash 与五个文件工具如何共用同一层

现状是**两条路径、同一个 `sandbox.py`**：

| 调用点 | 现在用的东西 |
|--------|--------------|
| `tools/bash.py:191` | `build_bwrap_argv(["bash","-c",command], [working_dir]+additional_dirs, tmp_bind=session_tmp)` → `Popen(argv, shell=False, env=clean_env())` |
| `sandbox.py:235`（`FileSandbox._run_sandboxed`） | `build_bwrap_argv([python,"-B","-E","-s",str(_WORKER)], …, tmp_bind=…)` → `subprocess.run(argv, input=json_request, env=clean_env())` |

集成建议：抽成**一个**函数，两个调用点都改用它：

```python
def build_sandbox_argv(command, writable_dirs=(), tmp_bind=None) -> tuple[list[str], dict[str, str]]:
    """返回 (argv, env)：env 已含 clean_env() + 后端所需的环境变量。"""
```

- `bwrap` 后端：`argv = build_bwrap_argv(...)`，`env = clean_env()`（**逐字节保持现有行为**，回归风险为零）。
- `proot` 后端：`argv = ["proot", *bind_args, *command]`，`env = clean_env() + {"TMPDIR": str(tmp_bind)}`。
- `preload` 后端：`argv = command`（不加包装），`env = clean_env() + {"LD_PRELOAD": prepend(已有, so_path), "TRILO_SANDBOX_WRITABLE": …, "TRILO_SANDBOX_TMP": str(tmp_bind), "TMPDIR": str(tmp_bind)}`。注意 **prepend 而非覆盖**（§3.4）。

`FileSandbox.enabled`（`sandbox.py:225`）从 `enabled and bwrap_available()` 变成 `enabled and backend != "none"`；`bash.py:164` 同理；`server.py:1200` 的 `_fs_tmp_root` 必须同步改（它决定文件管理器把 `/tmp` 映射到哪个 host 目录，逻辑必须与 bash/文件工具一致）。

**`/tmp` 语义的坑**：`doc/product/file_access.md` 现在承诺"bash 写 `/tmp/foo` 与五个文件工具看到的 `/tmp/foo` 是同一个文件，路径原样传递、不做任何重写"。降级后端下这条要重新表述：`preload`/`proot` 档是**重写**（`/tmp` → 会话 `tmp/`，语义不变、实现变了）；`none` 档是宿主共享 `/tmp`（与 `use_bwrap=false` 一致）。

### 5.4 打包与分发

| 方案 | 做法 | 问题 | 判定 |
|------|------|------|------|
| A. wheel 里带预编译 `.so` | 用 NDK 交叉编译 `aarch64-linux-android` | PyPI/uv 的 platform tag 只认 `linux_x86_64`/`linux_aarch64`（glibc），**没有 `android` tag**；且仓库 `.gitignore:4` **全局忽略 `*.so`**（要进包得靠 `MANIFEST.in` 的 `recursive-include`，它绕过 `.gitignore`，与 `static/` 同一招） | **不推荐** |
| B. 运行时编译（源码进 wheel） | 把 `sandbox_guard.c` 打进 wheel（`recursive-include`），首次用时找 `cc`/`clang`/`gcc` 编译到 `~/.config/trilobite/sandbox/libtrilo_guard_<arch>.so` 并缓存 | **[实测]** rootfs 里 `gcc`/`cc` 都在，30 行 interposer 编译一次成功；Termux 上 `pkg install clang` 后 `cc` 可用；**无架构/ABI 耦合**（用目标自己的编译器）；失败则降级 `none` | **推荐** |
| C. 纯 Python 实现 preload | 不可能（`LD_PRELOAD` 必须是 `.so`） | — | 排除 |

其它打包注意：

- `pyproject.toml`（`version = "1.5.13"`，`include-package-data = true`，setuptools 后端）无需改；只需在 `MANIFEST.in` 加一条 `recursive-include`。
- 编译产物落在**用户配置目录**（`~/.config/trilobite/`，与 `config.py` 的 seed 逻辑、`access_token.txt` 同处），不要写进 `site-packages`（只读、升级丢）。
- 仓库 `.gitignore`（`*.so`）不用动 —— wheel 里只带 `.c` 源码。
- `sandbox_guard.c` 用 `#ifdef __linux__` 包住；非 Linux 平台永不编译。

### 5.5 对 Windows / macOS 的影响

- 现状：`bwrap_available()` 在非 Linux 上本来就返回 `False` → bash 与文件工具走"无沙箱"分支 + 一句警告。
- 新方案必须显式**平台短路**：`sandbox_backend()` 第一行 `if not sys.platform.startswith("linux"): return "none"`，否则 macOS 上会去试 Linux 专属的 syscall 号。
- macOS 的 `DYLD_INSERT_LIBRARIES` 受 SIP 限制且要单独编 Mach-O `.dylib`；Windows 无等价机制 —— **本轮不做**。
- 净效果：Windows/macOS 行为完全不变（仍 `none`），只是提示文案更准确。

---

## 6. 推荐方案与分阶段实施建议

基于本机实测（§8），**proot 在"已身处 proot"的部署下不可用、Landlock 在该内核上不可用**，所以能落地的路径收敛为：`LD_PRELOAD + TMPDIR` 为主，`proot` 为条件启用的增强。

| 阶段 | 内容 | 涉及文件 | 风险 |
|------|------|----------|------|
| **P0**（本文） | 调研报告 + 实机验证 | `doc/draft/degraded_sandbox.md` | 无 |
| **P1** | 后端抽象与探测：`sandbox_backend()` + `preload_available()` / `proot_available()` 探针；**只加探测与文案，不改执行路径** | `sandbox.py`、`tools/bash.py`、`server.py:1200`、`SessionSidebar.vue`、`types.ts`、`doc/product/file_access.md` | 低：bwrap 行为逐字节不变 |
| **P2** | **`TMPDIR` + LD_PRELOAD 后端**：`build_sandbox_argv` 返回 `(argv, env)`；`.c` 源码进 wheel、首次运行编译并缓存 `.so`；`/tmp` 重写；拒绝用 `EROFS` | `sandbox.py`、`sandbox_guard.c`（新）、`tools/bash.py`、`tool_call.py`、`MANIFEST.in`、`doc/product/file_access.md` | 中：接口覆盖面靠 §7.3 测试表兜底 |
| **P3** | **proot 后端**（可选增强）：`proot_available()` 探针通过才启用（解决静态二进制的 `/tmp` 重写）；嵌套/探针失败自动退 P2 | `sandbox.py`、`doc/product/file_access.md` | 中：本机嵌套实测失败，必须靠探针挡住 |
| **P4**（备选） | 若将来内核开了 Landlock，加一档内核级写入限制（`ctypes` 三个 syscall，无 C 代码） | 独立模块 `sandbox_landlock.py` | 低（本机不可用，故不排期） |

### 推荐结论

1. **P1 + P2 先做**：`TMPDIR` + LD_PRELOAD 是唯一在本机实测跑通、且零外部依赖的组合。
2. **P3 只在探针通过时启用**（`proot /bin/true` rc==0）；探针失败要静默退 P2，不能报错也不能退化成 182。
3. `use_bwrap` 开关与 UI 保持——它仍然是用户可见的"有护栏 / 无护栏"开关。

---

## 7. 风险与验证方式

### 7.1 风险

| 风险 | 缓解 |
|------|------|
| 用户误以为降级沙箱是安全边界 | UI 与 bash 结果文案都写明 `degraded — not a security boundary`；文档同步 |
| 探测靠猜（`which proot` 有结果但跑不起来） | **必须真跑一次探针**（`proot /bin/true`）；本机就是反例（§8.3） |
| 运行时编译失败（没装 `clang`/`gcc`） | 缓存 `False`，降级 `none`，提示"install clang to enable the degraded sandbox" |
| 拦截接口不全导致"看起来拦住了其实没有" | §7.3 测试表必须逐项跑过；**没测过的接口不算拦住了** |
| bwrap 路径被改坏 | P1 前提：bwrap 后端的 argv/env 逐字节等于今天；加对比测试 |
| 用户环境已有 `LD_PRELOAD`（Termux 的 `libtermux-exec.so`）被覆盖 | 拼接而非覆盖（§3.4） |
| `_fs_tmp_root` / `session_tmp_dir` 与后端不一致 → 文件管理器与工具看到两个 `/tmp` | 所有 `/tmp` 映射判断统一走 `sandbox_backend()` |

### 7.2 验证方式（Termux 真机检查清单，本机已跑部分）

```bash
# 0) 基线：确认 bwrap 不可用
bwrap --ro-bind / / --dev /dev --proc /proc --die-with-parent -- true   # 非 0
unshare -m true; unshare -U true                                        # EPERM / EINVAL  [实测]

# 1) Landlock 支持探测（444/445/446 是三个 syscall 号）
python3 - <<'PY'
import ctypes, os
libc = ctypes.CDLL("libc.so.6", use_errno=True)     # glibc；bionic 用 libc.so
n = libc.syscall(444, None, 0, 1)                   # LANDLOCK_CREATE_RULESET_VERSION
print("landlock abi:", n, "errno:", ctypes.get_errno(), os.strerror(ctypes.get_errno()))
PY
# 本机结果：-1 ENOSYS (Function not implemented)  [实测]

# 2) LD_PRELOAD 是否真的生效
printf '#include <stdio.h>\n__attribute__((constructor)) static void hi(void){fprintf(stderr,"PRELOAD OK\\n");}\n' > /tmp/t.c
cc -shared -fPIC -o /tmp/t.so /tmp/t.c && LD_PRELOAD=/tmp/t.so /bin/echo hello   # stderr 有 PRELOAD OK  [实测]

# 3) Termux 自己的 preload 库在场（证明机制可行 + 我们要拼接而非覆盖）
echo "$LD_PRELOAD"; ls -l $PREFIX/lib/libtermux-exec.so

# 4) proot 探针（必须真跑，别用 which）
proot /bin/true; echo "proot rc=$?"     # 内层嵌套时 = 182  [实测]
strace -f /bin/echo hi                  # 正常 → ptrace 本身没被禁  [实测]

# 5) /proc 可用性
cat /proc/self/status | grep -E 'NoNewPrivs|Seccomp'; ls /proc/self/fd | head -3
```

### 7.3 拦截接口测试表（P2 落地时逐项跑）

每行都是"用被拦的入口以写模式碰一个白名单外路径，期望 `EROFS`；碰白名单内路径，期望成功"：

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

### 7.4 仓库内可验证的部分

- 本仓库**没有 pytest 测试目录**、也没有 CI workflow；前端有 `vitest` 依赖但 `frontend/package.json` 的 scripts 只有 `dev`/`build`/`typecheck`，没有 `test`。所以"验证"在本项目的默认形态是真机手跑清单 + `npm run typecheck` + `./build.sh`。
- 本轮是纯文档变更，不触发构建；验证 = `git diff` + 人工 review。

---

## 8. 实机验证记录（Termux → proot-distro Debian，aarch64）

环境：`uname -a` → `Linux localhost 6.2.1-PRoot-Distro #1 SMP PREEMPT … aarch64 GNU/Linux`；`/proc/self/status` → `CapEff: 0`、`NoNewPrivs: 1`、`Seccomp: 2`、`Seccomp_filters: 2`。

### 8.1 bwrap 不可用（符合预期）

```
$ unshare -m true   →  unshare: unshare failed: Operation not permitted
$ unshare -U true   →  unshare: unshare failed: Invalid argument
```

### 8.2 Landlock 不可用

```
$ python3 -c 'import ctypes,os; libc=ctypes.CDLL("libc.so.6",use_errno=True); \
              print(libc.syscall(444,None,0,1), ctypes.get_errno())'
-1 38        # ENOSYS: Function not implemented
```

→ 内核 6.2.1 但没编 `CONFIG_SECURITY_LANDLOCK`。**把 Landlock 从推荐阶梯里去掉。**

### 8.3 嵌套 proot 不可用（exit 182）

```
$ which proot && proot --version     →  /usr/bin/proot, 5.1.0
$ proot /bin/echo hi                 →  rc=182（无输出）
$ proot -r /  /  -0  /  -b /tmp:/tmp →  全部 rc=182
$ proot /tmp/…/s   （gcc -static 静态二进制） → rc=182
$ PROOT_NO_SECCOMP=1 proot /bin/echo hi       → rc=182（不是 seccomp 加速的锅）
```

`-v 20` 显示内层 proot 起来了、也 exec 了它自己的 loader（`loader: /tmp/prooted-…`），然后立刻退出。查 proot v5.1.0 `src/loader/loader.c`：

```c
#define FATAL() do { SYSCALL(EXIT, 1, 182); __builtin_unreachable(); } while (0)
```

调用点全是 **ELF loader 阶段**的失败（`open()` < 0、或 `MAP_FIXED` 的 `mmap` 没落到目标地址）→ **182 就是 proot 内部 loader fatal**，不是权限被拒。

对照实验（说明不是内核禁 ptrace）：

```
$ strace -f -e trace=execve /bin/echo hi   →  正常，execve 可见，exit 0
$ ./pt   （自写 PTRACE_TRACEME 探针）       →  child exit=0
```

→ ptrace 对子孙进程可用；是 proot-inside-proot 自身的双层打架（路径翻译/loader 注入/seccomp 过滤叠加）。**结论：启用 proot 必须真跑探针，不能 `which` 了就用。**

### 8.4 LD_PRELOAD 重写 `/tmp` 实测通过

30 行 interposer（拦截 `open`/`open64`/`openat`，把 `/tmp/…` 改写到 `$TRILO_TMP/…`）：

```
$ cc -shared -fPIC -o g.so g.c && TRILO_TMP=/tmp/…/private LD_PRELOAD=./g.so bash -c 'cat > /tmp/probe.txt <<< hi'
[remap] open /tmp/probe.txt -> /tmp/…/private/probe.txt = 3        # 落到私有目录 ✓

$ … python3 -c "open('/tmp/py.txt','w')"
[remap] open64 /tmp/py.txt -> /tmp/…/private/py.txt = 3            # 落到私有目录 ✓
```

### 8.5 静态二进制绕过（已知边界）

```
$ gcc -static -o s s.c && TRILO_TMP=…/private LD_PRELOAD=./g.so ./s
wrote via static
$ ls -l /tmp/static.txt      # ← 写在共享 /tmp，不是私有目录
```

→ LD_PRELOAD 对静态二进制无效（§1.5、§4.1）。`TMPDIR` 是这一档的缓解措施。

---

## 附录 A：涉及的文件清单（调研路径）

| 文件 | 与本调研的关系 |
|------|----------------|
| `src/trilobite/sandbox.py` | `BWRAP_BASE_ARGS`、`_GPU_DEVICE_PATHS`、`_DROP_ENV`、`clean_env()`、`system_python()`、`bwrap_available()`（:140）、`session_tmp_dir()`、`build_bwrap_argv()`、`FileSandbox`（:209，`enabled` :225，`_run_sandboxed` :235）。**降级后端的落点** |
| `src/trilobite/tools/bash.py` | `use_sandbox` 判定（:164）、`sandbox_warning`（:166）、`build_bwrap_argv` 调用（:191）、`_SANDBOX_DENIAL_MARKERS`/`_SANDBOX_DENIAL_HINT`（:15/:21，`EROFS` 约定） |
| `src/trilobite/file_ops.py` | 文件操作 worker：`request`/`run_op`/`main`（:559/:564/:576），stdin JSON → stdout JSON；仅标准库 |
| `src/trilobite/tool_call.py` | `use_bwrap` 传入 bash（:274）、构造 `FileSandbox`（:283-287，`tmp_bind=session_dir/"tmp"`） |
| `src/trilobite/server.py` | `/api/sessions/{name}/bwrap` 端点（:725-741）、session info 的 `use_bwrap`（:923）、`_fs_tmp_root`（:1191，判定 :1200）、`session_tmp_dir`（:1375） |
| `src/trilobite/agent.py` | `use_bwrap` 属性与 `set_use_bwrap`（:1044-1058，子 agent 继承）、session.json 读写（:1825） |
| `src/trilobite/image_storage.py` | `session_tmp_dir` 使用（:164）——`/tmp` 语义变化的间接受影响方 |
| `src/trilobite/wbs_scheduler.py` / `wbs_tools.py` | `session_tmp_dir` 使用（:170 / :329） |
| `frontend/src/components/SessionSidebar.vue` | `Use bwrap` 行（:164-171，`bwrap-toggle` :166）、`useBwrapEnabled`（:388） |
| `frontend/src/store.ts`（:1076）、`frontend/src/types.ts`（:120） | `use_bwrap` 的前端状态与类型 |
| `doc/product/file_access.md` | 沙箱挂载布局、`/tmp` 语义、`clean_env()`、被拒反馈。**行为变更必须同步更新这里** |
| `pyproject.toml` / `MANIFEST.in` / `.gitignore` | 打包（setuptools + `include-package-data`；`MANIFEST.in` 的 `recursive-include` 绕过 `.gitignore`；`.gitignore:4` 忽略 `*.so`） |

## 附录 B：哪些是实测、哪些是通识

- **[实测]**（§8）：bwrap 不可用（`unshare` EPERM/EINVAL）、Landlock `ENOSYS`、嵌套 proot 182 及其 loader 出处、ptrace/strace 正常、LD_PRELOAD 重写 `/tmp` 通过（bash + python3）、静态二进制绕过、gcc 可用。
- **通识（未在本机逐条验证）**：bionic 的 `AT_SECURE` 行为、Android 内核默认 `CONFIG_USER_NS` 关闭、Landlock 的语义（syscall 号与继承规则）、`libtermux-exec.so` 的实现方式、PyPI 无 android platform tag。P1/P2 实施前应补跑相应确认。
