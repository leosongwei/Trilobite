# 上下文构建

## 概述

每次 API 请求发送的消息序列由两部分组成：**system 消息** 和 **对话历史**。system 消息在首次使用时被构建并写入 history，之后不再重新构建--这样即使项目配置发生变化，已有的对话上下文也不会"超时空"地被篡改。

## system 消息的组成

system 消息的内容是四段拼接：

```
<env>
  Working directory: {working_dir}
  Is directory a git repo: yes/no
  Platform: linux
  Project: {project_name}            (仅当 session 属于某个 project)
  Secondary directories (pre-approved extra directories):   (仅当 project 有副目录)
    - {extra_dir_1}
</env>

{system_prompt}

<available_skills>
...
</available_skills>

<AGENTS.md>
{working_dir}/AGENTS.md 的内容
</AGENTS.md>
```

| 部分 | 来源 | 说明 |
|------|------|------|
| `env_block` | `Agent._build_env_block()`（`src/trilobite/agent.py`） | 动态环境块：工作目录绝对路径、是否 git 仓库、平台；属于 project 的 session 还列出 project 名称与其副目录（secondary directories，预授权、无需审批）。放在最前面，让模型知道自己身处何处，从而优先用相对路径工作，而不是猜测绝对路径飘到工作目录外 |
| `system_prompt` | 代码常量 `SYSTEM_PROMPT`（`src/trilobite/prompts.py`） | agent 的基础指令 |
| `skills_listing` | `format_skill_listing()`（`src/trilobite/skills.py`） | 可用 skills 清单（name/description/path），至少包含内置 `create-skill`，只读工具 `skill` 按名加载正文。详见 [skills.md](./skills.md) |
| `working_context` | `<working_dir>/AGENTS.md` | 如果工作目录下存在 `AGENTS.md`，将其内容用 `<AGENTS.md>` 标签包裹后追加；不存在则为空 |

`env_block` 在 `Agent.__init__` 时拼到 `system_prompt` 前面（`self.system_prompt = env_block + "\n\n" + system_prompt`），skills 清单拼到后面，因此主 agent 和 subagent 都会带上它们。compaction 重建 system 消息时也会重新生成。

## 生命周期

### 首次使用（新 session 或无 system 消息的旧 history）

`_ensure_system_message()` 检查 history 的第一条消息是否为 system 角色。如果不是，用当前配置构建并插入到 history 头部：

```python
history.insert(0, {"role": "system", "content": system_prompt + working_context})
```

### 正常请求

system 消息已经在 history 中，通过 `get_api_messages()` 获取（会合并连续 user 消息，但 system 消息不受影响）：

```python
messages = self.history.get_api_messages()  # 第一条就是 system 消息
```

**不重新构建** system 消息。即使此时代码中的 `SYSTEM_PROMPT` 或 `AGENTS.md` 发生了变化，history 中的 system 消息保持不变。

### Compaction 时

compaction 会**重新构建** system 消息（使用当前配置），因为 compaction 本质上是开启一段新的对话。详见 [compact.md](./compact.md)。

## 实际例子

假设系统提示词（`SYSTEM_PROMPT`）内容为：

```
你是一个编码助手。
```

工作目录 `/home/user/myproject` 下有 `AGENTS.md`：

```
# 项目规范
使用 Python 3.12
```

### 首次请求

用户输入"帮我写个脚本"，发送给 API 的 messages：

```json
[
  {
    "role": "system",
    "content": "<env>\n  Working directory: /home/user/project\n  Is directory a git repo: yes\n  Platform: linux\n</env>\n\n你是一个编码助手。\n\n<AGENTS.md>\n# 项目规范\n使用 Python 3.12\n</AGENTS.md>"
  },
  {
    "role": "user",
    "content": "帮我写个脚本"
  }
]
```

同时 history.json 被写入：

```json
[
  {
    "role": "system",
    "content": "<env>\n  Working directory: /home/user/project\n  Is directory a git repo: yes\n  Platform: linux\n</env>\n\n你是一个编码助手。\n\n<AGENTS.md>\n# 项目规范\n使用 Python 3.12\n</AGENTS.md>"
  },
  {
    "role": "user",
    "content": "帮我写个脚本"
  }
]
```

### 后续请求

此时即使代码中的 `SYSTEM_PROMPT` 或 `AGENTS.md` 被修改，history 中的 system 消息不会改变。下一次 API 请求的 messages 直接来自 history：

```json
[
  { "role": "system", "content": "你是一个编码助手。\n\n<AGENTS.md>\n..." },
  { "role": "user", "content": "帮我写个脚本" },
  { "role": "assistant", "content": "好的，我来帮你..." },
  { "role": "user", "content": "改成 Rust" }
]
```

### 重启后

服务重启后，session 从 history.json 恢复。`_ensure_system_message()` 发现 history 第一条已经是 system 消息，不做任何修改。system 消息保持上次会话时的内容。
