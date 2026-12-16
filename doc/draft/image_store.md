# 用户贴入图片落 session scratch（/tmp/images）

## 目的

用户贴入聊天的图片，除了作为 `image_url` content part 送给模型，还在 session 的 scratch 目录（沙箱内的 `/tmp`）下留一份可读文件，并在拼给模型的消息里告知这个路径。这样：

- session 在之后的轮次里能**重新读取自己之前看到过的图片**（用 `read` 读该路径即可再次得到图片输入），不必让用户重发。
- 历史被压缩（`CompactMarker` 之前的内容不再进 API 请求）之后，模型只要还记得路径就还能把图找回来。
- 非视觉模型（`enable_vl: false`）下图片不会被丢弃得无影无踪：图仍然保存，模型拿到路径，自己决定怎么处理（`bash`、交给用户、忽略等）。

## 存储位置

- 图片本体仍由 `image_storage.save_image()` 存到 `sessions/<id>/images/<hash>.<ext>`（内容寻址，SHA256 前 12 位）。
- 同一份字节额外放一份到 `sessions/<id>/tmp/images/<hash>.<ext>`。
  - 沙箱开启时 session `tmp/` 被 bwrap 绑定为 `/tmp`（bash 与文件工具共用同一布局），所以模型视角下就是 **`/tmp/images/<hash>.<ext>`**。
  - 文件名与 `images/` 下完全一致（hash + 扩展名），不做 original_name 映射：original_name 可能含空格/中文/重复，而 hash 天然去重、稳定、可推导。
- 用**复制**而不是硬链接：`/tmp` 在沙箱内对 bash 可写，模型若改动或删除 `/tmp/images/x.png`，硬链接会把 `images/` 里的历史原件一起改坏。复制多占一份空间（图片已在 `low_quality_images` 下压缩过，量级可忽略）。
- 写入时机：`save_image()` 落盘 `images/` 之后顺手 stage 一份，幂等（`tmp/images/<hash>.<ext>` 已存在同尺寸则跳过）。这样两个入口自动覆盖：用户上传（`/message`、`/revert`、subagent 转贴）和 `read` 工具读到的图片。低画质的 `.orig<ext>` 备份文件**不** stage。
- `/tmp` 是 session 私有的 scratch，`session clean` 删除 session 目录时一并消失；`/tmp` 路径本身隐式允许（不触发权限审批），详见 `doc/product/file_access.md`。

## 拼消息时的路径告知

拼给模型的消息由 `messages.py` 的 API 投影动态生成（`UserMessage.to_api_dicts` + `combine_new_messages`），历史里只存 `Image` 元数据（`filename/mime_type/original_name/date`），**路径文本不落盘**，每次请求重算——所以历史消息的路径永远和当前存储策略一致。

每张图对应一条自闭合 marker，风格照抄 `read` 工具已有的 `<image .../>` marker（只是这里用 `path` 代替 `filename`）：

```
<image path="/tmp/images/abc123456789.png" original_name="Screenshot.png" mime="image/png" />
```

`path` 是 `/tmp/images/<filename>`，`filename` 就是 `Image.filename`（不需要更多状态）。

### enable_vl: true

marker 作为一个独立的 `text` part，**紧贴在它所指的 `image_url` part 之前**。一张图一个 marker，模型逐图对位，同一消息多图也不会串。

单条带图：

```json
{ "role": "user", "content": [
  { "type": "text", "text": "这张图里是什么？" },
  { "type": "text", "text": "<image path=\"/tmp/images/abc123456789.png\" original_name=\"Screenshot.png\" mime=\"image/png\" />" },
  { "type": "image_url", "image_url": { "url": "data:image/png;base64,<…>", "detail": "auto" } }
] }
```

同条消息多图：每个 `image_url` 前各有一个自己的 marker。

### enable_vl: false

不发送 `image_url` part，但**仍然发送 marker**：content 保持纯字符串（一些纯文本网关不接受数组 content），marker 作为文本行追加在该条消息文本之后（每图一行）。模型因此知道有哪些图片文件、在哪，怎么处理由它自己决定。

```json
{ "role": "user", "content": "这张图里是什么？\n<image path=\"/tmp/images/abc123456789.png\" original_name=\"Screenshot.png\" mime=\"image/png\" />" }
```

### 各种 multi message 情形

判据从 `has_images = enable_vl and any(m.images ...)` 改成两个独立概念：

- `has_images` —— 有没有图（不看 enable_vl），决定"是否要产出 marker"；
- `enable_vl` —— 决定"是否产出 `image_url` part"，也决定 content 是数组还是字符串。

即：无图 → 行为完全不变；有图 → 无论 enable_vl 都必须有 marker。逐条消息展开，图片/标记紧跟其所属消息的文本（`<multi_message/>\n` 前缀规则沿用现状：`i > 0` 才加）。

| # | 情形 | enable_vl=true 的 content parts | enable_vl=false 的 content（字符串） |
|---|------|--------------------------------|-------------------------------------|
| 1 | 单条无图 | `[text]`（现状：可能是裸字符串） | 同现状 |
| 2 | 单条带图 | `[text, marker, image_url]` | `text + "\n" + marker` |
| 3 | 单条两图 | `[text, marker1, img1, marker2, img2]` | `text + 两条 marker 行` |
| 4 | 多条合并，第二条带图 | `[text, "<multi_message/>\n" text, marker, image_url]` | `<multi_message/>\n` 拼接的文本，图所属消息后跟 marker 行 |
| 5 | 多条合并，第一条带图、第二条纯文本 | `[text, marker, image_url, "<multi_message/>\n" text]` | 同上（marker 行紧跟第一条文本） |
| 6 | 空文本纯图消息（粘贴无字 / `read` 触发的 `_append_image_user_message`） | `[marker, image_url]` | 仅 marker 行（不再是空字符串） |
| 7 | 文本消息 + 空文本纯图消息 | `[text, "<multi_message/>\n" marker?, image_url]` —— 纯图消息没有文本，只补一个含 `<multi_message/>\n` 的 text part 时把 marker 合进那个 part，或直接 `[text, marker, image_url]` | `text + "\n<multi_message/>\n" + marker` |
| 8 | 多条合并全部无图 | 完全现状（`<multi_message/>` 拼接） | 同现状 |
| 9 | 合并组里所有消息既无文字也无图 | `{"role":"user","content":""}` 现状兜底 | 同现状 |

第 7 条是这次唯一需要明确的取舍：纯图消息本来就为空文本，`<multi_message/>\n` 分隔符是为了告诉模型"这是另一条用户输入"，marker 本身已经是可辨识的标签，可以不额外补一个只有分隔符的 text part——推荐：`[text, marker, image_url]`（多图时 `[text, marker1, img1, marker2, img2]`），enable_vl=false 时用一个空行分隔。实现时以"每条消息产出：文本 part（若有）+ 每个图( marker, image_url )"为统一规则，空文本消息不生成空文本 part。

### 已经把 `/tmp/...` 读回来的情形

模型 `read /tmp/images/<hash>.png` 会走现有图片读取路径：`save_image` 得到同一 hash 文件（幂等），返回 `<image .../>` marker，并由 `_append_image_user_message` 追加一条空文本 `UserMessage`。这条新消息按上面的规则 6 带自己的 `/tmp/images/...` marker，与粘贴的图完全同构。

## 系统提示词

在 `IMAGE_READ_PROMPT` 之外新增一段（`prompts.py`，与它同风格），**两种 enable_vl 模式都注入**（非视觉模型也要知道路径的存在），措辞需覆盖：

- 用户贴入的图片存在 session scratch 的 `/tmp/images/` 下（沙箱内 `/tmp`）；
- 消息里的图片旁边会给出 `<image path="/tmp/images/..." ... />` 标记，之后可以 `read` 该路径重新查看这张图（非视觉模型可自行用 `bash` 等处理文件）；
- `/tmp/images/` 是图片存档区，**不要**往里写文件或删除里面的文件（这是把 scratch 和该目录区分开的唯一约束，防止模型把 `/tmp/images` 当成自己的草稿目录）。

`agent.py:_build_system_prompt` 现在只在 `enable_vl` 时追加 VLM 说明；新段落的拼装独立于该开关（`enable_vl` 的开关仍决定 `read` 工具是否 advertised 图片能力）。

## 压缩交互

`CompactMarker` 之前的消息不进 API 上下文，其中的 marker 也随之消失。为了让"压缩后还能重读旧图"成立，在 `compaction.py` 的 handoff 提示里加一条：若对话中提到过图片（尤其用户贴入的），在摘要里保留其 `/tmp/images/...` 路径。不复制图片内容、不转录 marker 全文，只留路径。

## 已知限制（接受）

- **未开启 bwrap 的 session 不处理**：沙箱关闭时 `/tmp` 就是宿主共享 `/tmp`，`/tmp/images/...` 不存在（文件在 `sessions/<id>/tmp/images/` 下），模型 `read` 该路径会失败。不做路径重写或宿主 /tmp 落盘——开启 bwrap 是默认配置。
- `/tmp` 是 scratch：模型自己 `rm`、`session clean`、手工清 tmp 都会让路径失效。不做自动补档（仅同 hash 再次 `save_image` 时会因幂等 stage 自动补回）。
- 图片在磁盘上存两份（`images/` 与 `tmp/images/`），无额外清理策略，随 session 目录一起删除。
- 导出 HTML 不包含 `/tmp/images/`（与现状一致，只带对话里的图片）。

## 改动清单

| 文件 | 改动 |
|------|------|
| `image_storage.py` | `save_image` 落 `images/` 后幂等复制一份到 `session_dir/tmp/images/` |
| `messages.py` | `Image` 增加 marker 文本生成（`path="/tmp/images/<filename>"`）；`UserMessage.to_api_dicts` 与 `combine_new_messages` 按上表在 `enable_vl` 两种模式下都产出 marker |
| `prompts.py` | 新增 `/tmp/images` 说明段落（两模式都注入）+ `compaction.py` handoff 指示保留图片路径 |
| `agent.py` | `_build_system_prompt` 无条件追加新段落，VLM 段仍跟随 `enable_vl` |
| `doc/product/vlm.md` | 更新"后端行为"与 marker 描述 |

前端、`server.py` endpoint、历史/存储格式均不变（路径由元数据推导，`session.json`/`history.json` 无新字段）。
