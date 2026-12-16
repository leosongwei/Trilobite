# Project（会话分组）

## 概述

Project 是给 session 分组的轻量"文件夹"：sidebar 顶部的 session 列表按 project 分组展示，同时便于用户基于某一工作目录快速创建 session。Project 记录**名称**、**工作目录**和**副目录**（secondary directories，给成员 session 额外增加的允许访问目录）；成员 session 保留各自的 `working_dir`，仅通过 `project_id` 引用所属 project。改动归属只影响 sidebar 的展示层级与副目录授权的继承，不改变 session 的 cwd 与历史。

不考虑多层嵌套：session 归属于至多一个 project，project 下只有 session 一层，session 的 subagent 仍挂在对应 session 下展示（并继承同一 project，包含副目录）。

## 数据与持久化

* project 列表持久化在 `get_sessions_dir()/projects.json`（`{"version": 1, "projects": [...]}`），每个 project 含 `id`（uuid）、`name`、`working_dir`、`additional_dirs`（副目录，规范化绝对路径列表）、`created_at`。
* 副目录以规范化形式存储（`~` 展开、符号链接解析、相对路径基于该 project 的 `working_dir` 解析，见 `normalize_dir`），与 session 的 `additional_dirs` 同规则。
* session 的归属写入 `session.json` 的 `project_id` 字段；无该字段即不属于任何 project。subagent 派生的子 session 继承父 session 的 `project_id`。
* 删除 project 只移除分组与副目录授权：成员 session 保留并变为未分组（`project_id` 被清除，cwd 不动）。

## 副目录的语义

* 副目录属于 project，对该 project 的所有成员 session（含其 subagent）生效：与 session 自己的 `additional_dirs`、config 的 `allowed_dirs` 一样计入有效授权目录（`Agent.all_additional_dirs`），`read`/`edit`/`write`/`glob`/`grep` 可直接访问，`bash` 沙箱中可写，无需权限审批。
* 副目录在 system 消息的 `<env>` 块中列出（`Project: <name>` + `Secondary directories (pre-approved extra directories): - <path>`），并配合 `SYSTEM_PROMPT` 的 Permissions 段告诉模型这些是 project 的副目录、已预授权、可像工作目录一样自由读写。env 块与 system 消息一样在 session 启动时固化（compaction 时重建），之后修改 project 配置不改变已开始会话的提示词，但磁盘授权对运行中的 agent 立即生效（副目录增删实时同步）。
* 修改 project 的 `working_dir` 只影响后续从该 project 创建的 session 及其相对副目录的解析；已有成员 session 的 `working_dir` 保持不变。
* sidebar 的 Allowed directories 列表把副目录显示为灰色 `project` 标签条目（与全局 `allowed_dirs` 一样不可在 session 级移除，由 project 配置面板管理）。

## 后端 API

* `GET /api/projects` — 项目列表。
* `POST /api/projects` — 创建项目 `{name, working_dir}`。
* `PUT /api/projects/{id}` — 更新项目配置 `{name?, working_dir?, additional_dirs?}`（不存在返回 404）；副目录变更实时同步到该 project 的运行中 agent。
* `DELETE /api/projects/{id}` — 删除项目，成员 session 自动解除归属并收回副目录授权。
* `PUT /api/sessions/{name}/project` — 设置/解除 session 归属 `{project_id: string | null}`（project 不存在返回 404），运行中的 agent 随即刷新 project 名称与副目录授权。
* `POST /api/sessions` 接受可选 `project_id`，创建时直接归属项目。
* `GET /api/sessions/{name}/info` 与 stream `init` 事件返回 `project_dirs`（当前 session 所属 project 的副目录），供 sidebar 的 Allowed directories 展示。

## 前端（sidebar）

* **创建**：sidebar 顶部的创建框只有 working directory 一个输入框；"+ Session" 与 "+ Project" 复用该字段，session/project 的名称自动取 working directory（两者均可后续重命名/修改）。"+ Chat" 不需要输入框，直接创建一个聊天模式 session（见 `doc/product/chat.md`）。
* **展示**：项目行显示在 session 列表顶部（创建顺序），前面有展开箭头（`ms-expand`，进入时旋转 90°）和文件夹图标（`ms-folder`）；点击项目行**进入**该文件夹，此时列表只显示该项目及其成员 session，其他 project 和未分组 session 全部隐藏；再次点击已进入的项目行即折叠并回到顶层视图（多项目与未分组 session 重新出现）。同一时刻至多进入一个 project；进入状态仅存内存，刷新后自动重新进入当前选中 session 所属的 project（无选中或其无归属时停在顶层）。
* **状态点**：每个 session 和 project 行前常驻状态点，优先级固定：运行（绿点闪烁）> 挂起中（蓝点，`sleep_until` 挂起的会话）> 空闲（灰点）。project 的状态点由其成员 session 决定（任意成员运行 → 绿，任意成员挂起 → 蓝，否则灰）；状态计算与样式映射抽象在 `frontend/src/utils/sessionStatus.ts`。
* **项目行操作**：行尾 hover 出现齿轮（打开项目配置面板）、`+`（以项目的名称和工作目录创建 session 并归属于该项目，创建后自动选中并进入该项目）和 `×`（删除项目，确认后成员 session 保留为未分组；若正在被删除的项目内则自动退回顶层视图）。
* **项目配置面板**：齿轮弹出 `ProjectConfigDialog` 模态框，可修改项目名称、主目录（working directory）并管理副目录列表（逐行输入框 + 删除按钮 + "Add directory" 新增行）。Save 一次性 `PUT /api/projects/{id}`，Cancel 丢弃草稿；保存后当前 session 属于该项目时同步刷新 Allowed directories。
* **缩进层级**：项目下 session 再缩进一层（`project-session`），其 subagent 继续缩进（`project-child`），与普通 session 的 subagent 缩进相对关系一致。
* **归属选择**：session 信息面板（Session/cwd/Allowed directories 那组）新增 `project:` 下拉行，可把当前主 session 归属到任意项目或 "(none)"，视图跟随归属变化（归属到某项目即进入该项目）；subagent session 不显示该下拉（它们始终挂在父 session 下）。
* 引用已删除项目的 session（残留 `project_id`）按未分组展示，不丢失。
