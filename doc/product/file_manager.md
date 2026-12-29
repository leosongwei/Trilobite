# 文件管理器

## 概述

文件管理器是一个面向用户的轻量文件浏览/编辑界面（类 IDE），与 agent 运行完全解耦：用户可以直接查看工作区文件、对比文件与某个 git 分支的差异、编辑并保存文件，无需经过 agent 的对话流程。文件树只对**主 session** 提供（subagent 视图不显示）。

三个核心能力（issue #49）：

1. **查看 diff**：文件与某个 git 分支（默认自动探测出的仓库主干分支）的差异，复用聊天里的 `DiffView` 组件渲染（分屏/统一双视图）。
2. **编辑文件**：textarea 全文件编辑，保存直接落盘，不受 agent 运行状态限制。
3. **代码高亮**：只读查看模式用 highlight.js 渲染语法高亮（依赖小、易集成；若集成成本过高可砍掉，不影响前两项）。

## 入口与布局

* 文件树**内嵌在 sidebar**（`SessionSidebar` 底部，"Session files" 区域，仅主 session），默认展开工作区根目录——无需单独打开文件管理器即可浏览文件、查看 vs 分支的改动高亮。点击文件在 main 区域打开文件内容视图（顶栏提供"返回对话"按钮）。
* 文件树根 = 工作区 + 授权目录 + **会话的 `/tmp`**。这个 `/tmp` 就是 agent 工具看到的那个：`use_bwrap` 开启时为 session scratch 目录（bwrap 把它 bind 到 `/tmp`），关闭时为宿主 `/tmp`；切换沙箱开关后树重建。`/tmp` 根默认折叠（宿主 `/tmp` 往往很大），悬停 title 标明是 session scratch 还是 host。
* sidebar 中 session 列表与下方面板（会话信息 + 文件树）之间有一条**可上下拖拽的分划线**，调整两部分高度。拖动基于 pointer 事件，鼠标与触屏都能拖（分划线 `touch-action: none`，触屏拖动时不会顺手滚动列表；触屏上分划线加粗到 14px 方便按住，`:hover` 高亮只在支持悬停的设备生效）。
* sidebar **宽度**可通过其右边缘的竖向分划线拖动调整（200px 到视口 40%），持久化到 localStorage；窄屏（≤768px）下 sidebar 仍是隐藏的抽屉，不显示宽度分划线。
* 切换会话时自动关闭文件视图回到对话，文件树随之重建。
* 文件视图布局：顶栏（Back、文件路径、base 分支下拉（仅 diff 模式）、View/Diff/Edit 切换（segmented tabs）、Save/Cancel 按钮）+ 内容区（只读高亮视图、图片视图、`DiffView`、编辑 textarea 或 markdown 预览）。
* **图片查看**：打开浏览器能显示的图片文件（png/jpg/jpeg/gif/webp/bmp/ico/avif/svg）时只在 View 模式显示图片本身——图片文件没有 diff、不可编辑（Diff/Edit tab 禁用），也不走文本接口。内容区顶部是缩放条（缩小 / 当前百分比（点击回到适应窗口）/ 放大），图片初始按窗格宽度等比适配（不放大超过原始尺寸），放大后可拖动平移（鼠标与触屏按住拖动即滚动，容器本身也可滚动）。图片尺寸超过窗格宽度时左右拉得动，滚轮照常滚动。图片被 agent 改写后随 `fsRefreshTick` 重新请求。
* **Markdown 预览**：打开 `.md` 文件时自动切到 Preview 模式，顶栏出现 Preview tab（可手动切回其它模式），用与模型输出一致的方式渲染整个文件（`renderMarkdown` + MathJax 公式）。MathJax 只作用于预览元素本身，不触碰文件管理器其它 UI 文本（其中的 `$` 会被误判为公式分隔符）；代码块/行内代码中的 `$` 保持字面量（`renderMarkdown` 的 LaTeX 保护跳过代码区域，且 MathJax 原生跳过 `<pre>`/`<code>`）。

### Markdown 预览测试样例

以下内容（与 `preview_demo.md` 相同）用于回归检查预览渲染：行内/块级公式、表格/引用/列表混排，以及代码块与行内代码中的 `$` 保持字面量。

````markdown
# Markdown 预览测试

这是一个用来测试文件管理器 **Preview** 功能的示例文档，包含行内公式、块级公式和代码块。

## 行内公式

欧拉公式 $e^{i\pi} + 1 = 0$ 被称为数学中最美的公式；勾股定理 $a^2 + b^2 = c^2$ 则是几何的基石。

二次方程求根公式：$x = \dfrac{-b \pm \sqrt{b^2 - 4ac}}{2a}$

## 块级公式

高斯积分：

$$
\int_{-\infty}^{\infty} e^{-x^2}\,dx = \sqrt{\pi}
$$

泰勒展开：

$$
e^x = \sum_{n=0}^{\infty} \frac{x^n}{n!}
= 1 + x + \frac{x^2}{2!} + \frac{x^3}{3!} + \cdots
$$

矩阵：

$$
A = \begin{pmatrix}
1 & 2 & 3 \\
4 & 5 & 6 \\
7 & 8 & 9
\end{pmatrix}, \quad
\det(A) = 0
$$

## 代码块里的 `$`（不应被当作公式渲染）

```bash
echo "PATH=$HOME/bin:$PATH"
grep -E "^def .*\(self\):$" app.py
```

上面的 `$HOME` 和行尾的 `$` 应该保持原样，不会被 MathJax 误判为行内公式。

## 列表与引用

- 行内公式混排：当 $n \to \infty$ 时，$\left(1 + \frac{1}{n}\right)^n \to e$
- 微积分基本定理：$\frac{d}{dx}\int_a^x f(t)\,dt = f(x)$

> 引用块里也可以有公式：$E = mc^2$

| 符号 | 含义 | 公式 |
|---|---|---|
| $\pi$ | 圆周率 | $C = 2\pi r$ |
| $\sigma$ | 标准差 | $\sigma = \sqrt{\frac{1}{N}\sum_{i=1}^{N}(x_i - \mu)^2}$ |
````

## 后端

### 新增模块 `src/trilobite/git_ops.py`

轻量 git 封装（与 `file_ops.py` 同风格，subprocess 调用、无第三方依赖）：

* `is_git_repo(root)` → bool（`git rev-parse --is-inside-work-tree`）
* `nearest_git_root(path, top)` → 从 `path` 向上到 `top` 之间**最近的带 `.git` 条目的目录**（clone 是 `.git` 目录，linked worktree 是 `.git` 文件），没有则返回 `top`
* `list_dir(root, relpath)` → 单个目录的条目清单 + git 状态：
  * git 仓库：`git ls-files -z -- <dir>` 取 tracked 文件 + `git ls-files -z -o --exclude-standard -- <dir>` 取未跟踪非忽略文件（被 .gitignore 忽略的目录如 `.venv`/`node_modules` 天然不出现；`-z` 保证中文等非 ASCII 路径不被转义），再配合 `git status --porcelain -z -uall -- <dir>` 标记 `modified/added/deleted/untracked`，其余为 `clean`；目录条目的状态由子树汇总——子树任意深度有改动就标 `modified`（含未跟踪文件，所以新增文件也会让各级上级文件夹涂色）
  * 非 git 仓库：`os.listdir`（复用 `file_ops.NOISE_DIRS` 剪枝噪音目录），全部标记 `untracked`
* `list_branches(root)` → 分支名列表 + 当前分支（`git for-each-ref refs/heads` + `git symbolic-ref --short HEAD`）
* `ref_exists(root, ref)` → 该 ref 是否解析为提交（分支、tag、`origin/main`、`HEAD` 均可）
* `default_diff_base(root)` → **仓库主干分支的自动探测**（不假设分支名），依次取：当前分支（当它本身就是 `main`/`master`/`trunk` 且已存在）→ 远端 HEAD（`refs/remotes/origin/HEAD`，同名本地分支优先于 `origin/<name>`）→ 已存在的 `main`/`master`/`trunk` 本地分支 → 当前分支 → `HEAD`；仓库无提交或无 git 时返回 `""`（没有可比基线）
* `show_base_content(root, base, relpath)` → `git show <base>:<relpath>` 的基线内容（`base` 可以是任意 ref）；ref 不存在时返回 None + 原因，文件在基线中不存在时返回 None + 空原因

### 新增端点（`src/trilobite/server.py`）

所有端点挂在 `/api/sessions/{name}/...` 下，受现有 auth 中间件保护。路径参数一律传**绝对路径**，统一走 `file_access.resolve_file_path`（working_dir + additional_dirs 边界检查、敏感文件过滤），范围外或敏感文件直接返回错误（**不弹权限横幅**——这是用户主动 UI 操作，不是 agent 请求）。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/sessions/{name}/fs/list?path=<dir>` | 列单个目录的内容（懒加载，展开目录时按需请求） |
| GET | `/api/sessions/{name}/fs/file?path=` | 读文件全文 |
| GET | `/api/sessions/{name}/fs/image?path=` | 取图片字节（图片查看、回复正文里的 markdown 图片） |
| GET | `/api/sessions/{name}/fs/diff?path=&base=<ref>` | 文件 vs 基线的 diff（`DiffRow[]`，`base` 省略则自动探测） |
| PUT | `/api/sessions/{name}/fs/file` | 保存文件（body: `{path, content}`） |

### `/tmp` 根与嵌套 git worktree

* 会话的 `/tmp` 由 `_fs_tmp_root` 解析：`use_bwrap` 开启且 bwrap 可用时为 `session_dir/tmp`（session scratch，按需 `mkdir`），否则是宿主 `/tmp`。
* 路径参数里的 `/tmp/...` 由 `_fs_resolve` 映射到该目录（工作区本身在 `/tmp` 下时不做映射），所以 UI 的 `/tmp/foo` 始终指 agent 工具看到的同一个目录：模型在沙箱里 `git worktree add /tmp/foo` 落在 `session_dir/tmp/foo`，文件管理器的 `/tmp` 根里直接就能看到。
* 列目录与取 diff 的根不是固定写死的工作区根：`_fs_root_for` 从目标路径向上到所属 workspace 根，取最近的带 `.git` 条目的目录（`git_ops.nearest_git_root`）作为根。于是 `/tmp` 里 `git worktree add` 出来的目录被当成独立仓库——条目带自己的 git 状态徽章、分支下拉与 diff 基线（`default_diff_base` 落到该仓库的主干分支），diff 走该 worktree 的 `git show <base>:<relpath>`。

#### `GET /fs/list?path=<dir>`

```json
{
  "path": "/home/user/project",
  "name": "project",
  "is_git_repo": true,
  "current_branch": "feat/file-manager",
  "branches": ["main", "feat/file-manager"],
  "base": "main",
  "entries": [
    { "name": "src", "is_dir": true, "status": "modified" },
    { "name": "main.py", "is_dir": false, "size": 1024, "mtime": 1710000000, "status": "modified" }
  ],
  "truncated": false
}
```

* `path` 是绝对目录路径，根为 working_dir 或某个 additional_dir（文件树初始只请求各根，展开子目录时再请求该目录）。
* `base` 是本次 `status` 实际对比的基线 ref：请求里带的 `base` 仍能解析就用它，否则（缺省/已失效）回落到 `default_diff_base`；非 git 或仓库无提交时为 `""`。前端据此校准分支下拉框的选中项。
* `entries` 是**该目录的直接子项**（含子目录与文件），不递归——避免一次性拉全量文件树（`.venv`/`node_modules` 等大目录不会在未展开时传输，且 git 仓库中被 ignore 的目录直接不出现）。
* `status`：`clean | modified | added | deleted | untracked`（deleted 仅 git 仓库中出现，前端灰色显示，点击提示文件已删除）。**目录的 status 只看子树**：子树中任意深度有改动（已跟踪或未跟踪）即为 `modified`，否则 `clean`——文件夹里新增文件时它仍是 `modified` 而非 `added`（文件夹本身早就存在）。
* 单目录条目数超过 5000 时截断并置 `truncated: true`（提示目录过大），防止意外卡死前端。

#### `GET /fs/file?path=`

* 返回 `{"content": "..."}` 全文。
* 二进制检测（内容含 NUL 字节）→ 400 "二进制文件"；超过 512 KB → 413 "文件过大"（提示用 agent 的 `read` 工具分页）。
* 敏感文件被 `resolve_file_path` 拒绝（与 agent 工具行为一致）。

#### `GET /fs/image?path=`

* 直接返回图片字节 + 对应的 `Content-Type`（`ext_to_mime`）。扩展名白名单：`png/jpg/jpeg/gif/webp/bmp/ico/avif/svg`，其它文件 400 "not an image file"；文件不存在 404；超过 20 MB 返回 413。
* 前端只用 `<img>` 显示（`<img>` 里的 SVG 不执行脚本）；SVG 响应额外带 `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`，直接打开该 URL 也不会跑脚本。响应带 `X-Content-Type-Options: nosniff`。
* 与其它 `/api/*` 一样 `no-store`，前端在 URL 上加 `v=<n>` 参数，文件在磁盘上变化后重新请求。
* 回复正文里的 markdown 图片也走这个端点（`path` 是模型写的路径，`/tmp/...` 或项目文件；见 `doc/product/vlm.md`），那条路径不带 `v`。

#### `GET /fs/diff?path=&base=<ref>`

* `base` 省略或已失效（分支被删/改名）时自动用 `default_diff_base` 解析；非 git 仓库或无提交时基线为空，整个文件按 added 处理。
* 解析出的 ref 仍不存在 → 400 "branch not found"。
* 基线内容 = `git show <base>:<relpath>`；文件在基线中不存在（untracked/added）→ 基线为空，diff 为全 added。
* 当前内容（工作区）vs 基线内容，用 `difflib.SequenceMatcher(autojunk=False)` 全文件对比生成 `DiffRow[]`（`{type: equal|added|removed, old, new, text}`，1-based 行号，与 `tools/edit.py` 的 diff 格式一致，前端 `DiffView.vue` 零改动直接消费）。
* diff 行数超过 20000 拒绝（413 "diff too large"），防止前端渲染卡死。
* 文件同样受二进制/大小限制。
* 返回 `{"rows": [...], "base": "<实际使用的 ref>", "untracked": false}`。

#### `PUT /fs/file`（body: `{path, content}`）

* 直接落盘，**不走 agent**：文件管理器是用户自己的 IDE 操作，不产生对话历史、不经过 permission 拦截、不受 agent 运行状态阻塞。
* 行尾处理：读取时检测原文件行尾（CRLF/LF），保存时把提交内容还原为原行尾写回（复用 `tools/edit.py` 的 `_detect_line_ending`/`_materialize` 逻辑，提取为公共函数）。
* 父目录不存在 → 400；敏感文件 → 拒绝；working_dir/additional_dirs 之外 → 拒绝。
* 返回 `{"ok": true}`。

## 前端

### 新组件

* `FileManager.vue` — main 区域的**文件内容视图**（无自己的树）：顶栏（返回对话、base 分支下拉、查看/Diff/编辑 tabs、保存/取消）+ 内容区（highlight.js 只读高亮 / `DiffView` / textarea 编辑）。打开的文件由 props 从 sidebar 树传入；切换文件保持当前视图模式，diff 模式打开文件时预加载内容。保存后 emit `file-saved` 通知 sidebar 刷新树；agent 改文件时跟随 `fsRefreshTick` 自动重载当前文件（见「刷新时机」）。数据用组件内 ref 管理，**不进全局 store**。
* `FileTree.vue` — 递归渲染目录树：**懒加载**（展开目录时请求该目录内容并缓存，已加载目录内容缓存在组件内避免重复请求）、文件按 git 状态显示徽章（M/A/[U]/D）并按状态高亮文件名（modified 黄、added 绿、untracked 蓝、deleted 红删除线）、**diff 模式**（props `base`）下相对所选分支有改动的文件按同样规则着色；目录子树中有改动时目录标黄并显示 `M` 徽章（未展开也能看到，各级上级文件夹连带标记，从不显示 `A`），工作区根目录同样按其条目状态着色；`roots` 变化（切 session/增删目录）时重建。刷新时机见下文。
* diff 复用现有 `DiffView.vue`（props `rows: DiffRow[]`，含 split/unified 响应式切换）。
* 编辑模式：原生 textarea（全文件、等宽字体），Ctrl+S 保存、Esc 取消，未保存切换文件/视图时确认提示；保存成功后刷新 sidebar 树并回到查看模式。
* 查看模式：只读渲染 + highlight.js 高亮（语言按扩展名推断；未识别语言回落为纯文本）。
* 默认模式：git 工作区打开文件即 **diff 模式**（vs 后端探测出的主干分支 `base`，没有任何预设分支名），非 git 工作区自动落查看模式。分支下拉框额外把该 `base` 收入选项（例如 `origin/main` 这种非本地分支名）。

### 刷新时机

Agent 每个工具执行完毕后，后端判断该工具是否**可能改动工作区文件**：`read` / `glob` / `grep` / `TodoList` / `skill` / `sleep_until` 之外的任何工具（`edit` / `write` / `bash` / `task` 以及日后新增的工具）都算——模型经常用 `bash` 跑临时脚本改文件，判定不依赖工具语义而按"非白名单即可能写"。判定结果以 `fs_changed` 事件（`session, tool`）发布，纯 UI 提示、不进回放缓冲。subagent 的该事件**转发到父 session**（其流上没有文件树），所以子 agent 改文件时父 session 的树也会实时刷新。

前端收到 `fs_changed` 即递增 `fsRefreshTick`（`subagent_state` 与 run 终态 `done`/`cancelled`/`interrupted`/`error` 同样递增，作为兜底）：

* **sidebar 的 "Session files" 树**：防抖 500ms 后重载所有已展开目录（保留展开状态），新文件、删除与 git 状态徽章（M/A/[U]/D）随之更新，diff 基准分支的改动着色一并重算。
* **文件管理器打开的文件**：防抖 500ms 后重载其内容与当前视图（查看 / diff 重取，diff 跟随所选基准分支）；取内容时不闪 loading 占位；**编辑模式下有未保存改动时跳过**，绝不覆盖用户正在编辑的缓冲区。

不触发刷新：

* 上述只读工具的返回（不修改工作区文件；`read` 的 VLM 图片仅存 session 目录，不在树范围内）。
* 仅出新助手消息（`turn`/`text` 流式输出），不调工具。
* 用户经文件管理器保存文件时仅刷新该文件所在目录（`reloadDir`），不重载整树。

### `api.ts` 新增

`getFileList(id, path)` / `getFileContent(id, path)` / `getFileDiff(id, path, base)` / `saveFile(id, path, content)`，走现有 `authFetch`。

### 依赖

`highlight.js` 加入前端 dependencies（全量语言包，体积可接受；若嫌大可改为按需注册常用语言）。

## 边界情况

| 情况 | 行为 |
|---|---|
| 非 git 仓库 | 目录列表正常（`os.listdir` + 噪音目录剪枝），diff 按钮禁用（后端 400 "不是 git 仓库"），分支下拉隐藏 |
| git 仓库中被 ignore 的目录（`.venv`/`node_modules` 等） | 目录列表不出现（`git ls-files` 尊重 .gitignore），即使展开也不会传输 |
| base 分支不存在 | 下拉里只有真实存在的分支，不会出现 |
| untracked / added 文件 | diff 显示全 added（基线为空） |
| deleted 文件 | 树中灰色显示，点击提示"文件已删除，无法查看" |
| 单目录条目超过 5000 | 截断并提示"目录过大"（`truncated: true`） |
| 二进制文件 | 拒绝读取/编辑/diff，提示"二进制文件" |
| 超过 512 KB | 拒绝读取/编辑/diff，提示用 agent 的 `read` 工具分页查看 |
| 图片文件 | 只在图片视图显示（无 diff、不可编辑）；超过 20 MB 拒绝加载 |
| 敏感文件（.env 等） | 树中显示但读取/保存被后端拒绝 |
| working_dir / additional_dirs 之外 | 后端拒绝（不会出现在树中，除非手动构造请求） |
| `/tmp` 根 | `use_bwrap` 开启时指向 `session_dir/tmp`，关闭时指向宿主 `/tmp`；切换开关后树重建 |
| `/tmp` 里的 git worktree | 识别 `.git` 文件，作为独立仓库列目录/取 diff |
| 工作区本身在 `/tmp` 下 | `/tmp/...` 不映射到 session scratch，按普通工作区路径处理 |
| agent 运行中编辑文件 | 允许；用户自行承担与 agent 读取的时序一致性（与终端里手动改文件同等语义） |
| subagent 会话 | 无文件树 |

## 代码高亮取舍

只读查看模式使用 highlight.js；若构建体积或集成成本超出预期，可移除高亮只保留纯文本查看，不影响 diff 与编辑两个核心能力（需求方已确认）。
