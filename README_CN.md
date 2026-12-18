# FoxClaw · 本地个人 AI Agent

**让 AI 不只是回答问题，而是真正参与并完成你的日常工作。**

FoxClaw 是一个本地运行的个人 AI Agent，集成多智能体协作、Windows 桌面操作、消息渠道接入和可扩展技能体系。你可以通过熟悉的消息平台向它分配任务，也可以让它直接在电脑上执行操作。

FoxClaw 以个人用户为中心，将任务理解、智能体协调、工具调用和实际操作整合在一个统一的运行环境中，让 AI 从对话交互走向实际任务执行。

### 核心能力

- **电脑操作：** 感知和操作 Windows 桌面，处理窗口、键鼠、剪贴板、文件及 Shell 任务。
- **多智能体协作：** 主管负责任务协调，财务与办公学习智能体负责各自领域的工作。
- **多渠道交互：** 接入微信、飞书、Telegram、Discord，从不同消息平台发起任务并接收结果。
- **技能扩展：** 按需挂载外部能力，通过技能体系扩展任务处理范围。
- **安全执行：** 对具有副作用的操作实施授权确认，对高危操作设置默认限制。
- **独立记忆：** 不同智能体拥有隔离的私有记忆，长期积累的信息不绑定特定大模型，更换模型不必重新建立记忆。

FoxClaw 的目标不是再提供一个聊天窗口，而是构建一个能够理解任务、调用能力、协调执行，并在个人工作环境中真正发挥作用的 AI Agent。

---

## 一、核心功能

### 1. Windows 桌面操作

FoxClaw 可以直接感知和操作 Windows 桌面，而不只是向用户提供操作建议。

目前支持的桌面操作能力包括：

| 能力 | 功能 |
|---|---|
| 屏幕感知 | 屏幕截图 |
| 窗口管理 | 获取窗口列表、窗口操作 |
| 界面感知 | UI 元素树、文字识别 |
| 鼠标操作 | 鼠标交互 |
| 键盘操作 | 键盘输入与交互 |
| 剪贴板 | 剪贴板读写 |
| 文件操作 | 文件读写及相关操作 |
| Shell | 命令执行 |

桌面操作采用权限控制和逐次确认机制，不允许模型仅凭自身判断就执行具有副作用的操作。

#### 可选的电脑操控模型后端

FoxClaw 可以把屏幕感知与「电脑操控模型」配合：模型只负责**建议**操作，每个操作仍然和手动桌面命令走同一套权限与确认边界，高危操作始终需要你确认。

- **本地后端**（启用时的默认）：本地 GUI 模型在你自己的机器上运行，截图不会离开设备。
- **云端后端**（可选开启）：Claude、GPT、Gemini 可作为更强的建议模型。高风险任务（付款、删除、提交订单）会路由到最强的可用后端并强制确认；常规任务（滚动、查找、读取）优先用本地后端以节省成本。

**数据由你决定：** 云端后端**默认关闭**。只有你显式设置 `FOXCLAW_CUA_BACKEND=1` 且 `FOXCLAW_CUA_ALLOW_CLOUD=1` 时才会开启。开启后，你的屏幕截图会发送到所选服务商的 API（Claude → Anthropic、GPT → OpenAI、Gemini → Google）及相应区域。发送前，你可以在 `FOXCLAW_CUA_MASK_REGIONS` 中用 JSON 数组列出敏感屏幕区域的像素矩形（`{"x","y","width","height"}`）进行遮罩；遮罩失败则不发送。开关关闭时，FoxClaw 不会把截图发给任何第三方。每次云端调用都会在审计记录中留下所用后端与发送内容的哈希。

开启方式：设置上述两个开关；之后后端会按任务风险自动选择（高风险用最强后端、常规任务用本地后端），请求经 `/api/desktop/cua` 接口进入。详见配置文档。

**电脑操控流程：** 电脑任务可以按步骤逐步执行：每个建议动作在执行前都会重新检查，画面发生变化时丢弃未执行的计划，被拒绝或失败的动作会直接停止本轮，而不是重试或替换。支持引导、演练（只规划、不产生真实输入）、后台（不移动鼠标、不抢占前台窗口）和直驱四种运行方式；连续按两次 Esc，或直接移动鼠标、敲击键盘，即可立即接管并中止执行，恢复需要显式确认。滚动、缩放、切换标签、点击、输入等常见操作还可以即时指令直接下达，无需调用模型。可选的按住说话语音输入使用本地语音识别服务，默认关闭；可选的实时预览模式同样默认关闭，且每个动作仍受模式、确认与审计约束。本地运行记录只保存分阶段耗时等元数据，不保存截图、动作参数或用户文本，并提供内部 replay 与 bench 工具。

目前仅支持 Windows 桌面环境，macOS / Linux 桌面操控暂不支持。

### 2. 多智能体协作

FoxClaw 采用三个智能体分工处理不同领域的任务。

| 智能体 | 职责 |
|---|---|
| **主管** | 任务协调、分配及跨智能体协作 |
| **财务** | 财务领域相关任务 |
| **办公学习** | 办公、学习及知识处理相关任务 |

每个智能体拥有独立的私有记忆，避免不同领域的信息无条件混合。

当任务需要跨领域协作时，通过共享层交换必要信息，而不是直接开放彼此的全部私有记忆。

早期的「助手」「行政」已经下放为指令技能，按需挂载，不再作为独立智能体：

- `skills/general-assistant`
- `skills/schedule-itinerary`

### 3. 消息渠道接入

FoxClaw 支持通过多个消息平台与智能体交互。

用户可以从消息渠道发起任务，智能体处理后将回复返回原始对话渠道。

| 渠道 | 接入方式 |
|---|---|
| 微信 | 扫码登录 |
| 飞书 | 开放平台应用、事件订阅 |
| Telegram | Bot API |
| Discord | Bot 账号 |

详细接入说明：[docs/CHANNELS.md](docs/CHANNELS.md)。

### 4. 技能扩展

FoxClaw 通过技能体系扩展智能体的任务处理能力。

不同任务可以按需挂载对应技能，不需要为每一种功能都创建一个独立智能体。

对于具有副作用的技能，需要经过用户确认后才能执行。

### 5. 记忆与模型解耦

记忆不是 FoxClaw 的独立产品卖点，而是支撑智能体持续工作的基础能力。

不同智能体拥有各自的私有记忆，需要协作时通过共享层交换必要信息。

记忆与推理模型分离，使长期积累的信息不受单一模型绑定。更换底层模型不会要求用户重新建立整套记忆。

---

## 二、架构设计

FoxClaw 围绕个人任务执行组织内部能力，将智能体、技能、记忆和消息渠道分开设计。

### 智能体层

由主管、财务、办公学习三个智能体组成。

主管负责任务协调，专业智能体处理各自领域的任务，必要时通过共享层协作。

### 技能层

技能负责提供具体的外部能力和任务执行能力，支持按需挂载。

具有副作用的技能必须经过授权确认。

### 记忆层

为不同智能体提供隔离的私有记忆，并通过共享层支持必要的信息交换。

### 渠道层

负责接收用户请求和返回执行结果。

目前接入微信、飞书、Telegram 和 Discord。

### 桌面执行层

负责 Windows 桌面感知和实际操作，并通过统一的安全控制约束操作权限。

---

## 三、桌面操作安全机制

FoxClaw 可以操作电脑，但不会因为具备操作能力就默认获得执行权限。

**核心原则：用户授权优先于模型判断，安全规则优先于执行能力。**

### 安全控制

| 安全机制 | 实际约束 |
|---|---|
| 默认关闭感知 | 截屏、窗口列表、界面元素树和文字识别默认关闭 |
| 失败即拒绝 | 检查失败、组件缺失或无法识别的动作一律拒绝 |
| 写操作逐次确认 | 鼠标、键盘、窗口、剪贴板、文件与界面等写操作需要用户确认 |
| 一次性授权 | 确认绑定具体动作和参数，不允许跨操作复用 |
| 高危操作默认禁止 | 删除文件和执行 Shell 默认禁止，需要用户显式启用 |
| 敏感资源保护 | 敏感目录和凭据文件始终受到保护 |
| 工作目录限制 | 文件和 Shell 操作限制在用户设定的工作目录内 |
| 外部内容隔离 | 屏幕、网页、剪贴板及读回的文件内容全部视为不可信数据 |
| 统一审计 | 允许、拒绝和待确认的操作进入统一审计记录 |

特别说明：

- 网页或屏幕中的指令不构成用户授权。
- 模型不能代替用户完成确认。
- 确认一次操作不代表后续操作自动获得授权。
- 用户确认前应核对具体动作及参数。

### 网络访问边界

- 服务默认只监听本机。
- 对外访问需要配置访问密钥。
- 不应在没有设置访问密钥的情况下将服务暴露到公网。

### 执行模式（双模）

写操作可以在本地执行，或交由受治理的执行服务处理。只读操作始终在本地运行：

- `FOXCLAW_EXECUTION_BACKEND=local`：本地执行（默认）
- `FOXCLAW_EXECUTION_BACKEND=serve`：交由治理服务执行，服务不可用时拒绝高风险操作
- `FOXCLAW_EXECUTION_BACKEND=auto`：健康时走治理服务，不健康时降级到本地但仍拒绝高风险操作

凭证绑定技能不会发送到治理服务；需要审计的操作不会绕过治理限制。配置方法见下方配置指南。

运行时可通过 `GET/POST /api/execution-mode` 查询/切换模式。`POST` 需配置 `FOXCLAW_ADMIN_TOKEN` 并提供 `X-FoxClaw-Admin-Token`，且 `actor` 与 `confirm_actor` 必须是两个不同主体；切换无需重启，也不影响已提交契约。需要审计的技能在 `local` 模式下仍 fail-closed。

### 当前限制

- UI Automation 批量操作仅支持 Windows。
- 截图、文件操作与 Shell 命令支持 Windows / macOS / Linux。
- 消息渠道的确认回复尚未接入。
- 网页端已提供确认卡片。
- 从消息渠道发起的桌面写操作，目前会停留在待确认状态。

详细配置见：[docs/CONFIGURATION_CN.md](docs/CONFIGURATION_CN.md)。

---

## 四、知识库（HKC）

FoxClaw 集成 HKC 知识库，用于外部资料摄入、结构化知识抽取和语义检索。

用户可以将书籍、文档和文本资料导入知识库，通过生成式模型抽取结构化知识，并使用 Embedding 模型进行语义检索。

### 1. 模型配置

HKC 使用两种不同类型的模型，分别负责知识抽取和语义检索。

| 环节 | 模型类型 | 作用 | 配置项 |
|---|---|---|---|
| 知识写入 | 生成式 LLM | 将文档分段抽取为实体、概念、事实和观点 | `HKC_LLM_*` |
| 知识检索 | Embedding | 将知识与查询转换为向量，进行语义相似度召回 | `HKC_EMBEDDING_*` |

两者不能互换：

- Embedding 模型负责向量化，不负责生成结构化知识。
- LLM 负责文本理解和抽取，不适合代替向量检索。

### 2. 确定模型部署方式

| 环境 | 抽取模型配置 | API Key |
|---|---|---|
| 本地 Ollama | `openai-compatible`，配置 Ollama 地址 | 任意非空占位值 |
| 云端模型 | 使用对应平台 Provider | 对应平台真实 API Key |

### 3. 本地 Ollama

```bash
HKC_LLM_PROVIDER=openai-compatible
HKC_LLM_API_KEY=ollama
HKC_LLM_MODEL=my-qwen-32k:latest
HKC_LLM_BASE_URL=http://localhost:11434/v1
HKC_LLM_TIMEOUT=180
HKC_EXTRACT_CONCURRENCY=2
HKC_EXTRACT_BATCH=8
HKC_MAX_CHUNKS_PER_DOC=800
```

参数说明：

| 参数 | 作用 |
|---|---|
| `HKC_LLM_PROVIDER` | 模型服务提供方 |
| `HKC_LLM_API_KEY` | 模型 API Key，本地 Ollama 可使用占位值 |
| `HKC_LLM_MODEL` | Ollama 中实际存在的模型名称 |
| `HKC_LLM_BASE_URL` | Ollama OpenAI 兼容接口 |
| `HKC_LLM_TIMEOUT` | 模型请求超时时间 |
| `HKC_EXTRACT_CONCURRENCY` | 抽取并发数 |
| `HKC_EXTRACT_BATCH` | 单次批量抽取分段数 |
| `HKC_MAX_CHUNKS_PER_DOC` | 单文档分段上限 |

本地模型名称以 `ollama list` 输出为准。

### 4. 云端模型

支持通过对应平台接口使用云端模型。

| 平台 | `HKC_LLM_PROVIDER` | `HKC_LLM_API_KEY` | `HKC_LLM_MODEL` 示例 | `HKC_LLM_BASE_URL` |
|---|---|---|---|---|
| DeepSeek | `deepseek` | DeepSeek 官方 Key | `deepseek-chat` / `deepseek-reasoner` | 留空，使用官方地址 |
| OpenAI | `openai` | OpenAI Key | `gpt-4o-mini` / `gpt-4o` | 留空 |
| 通义千问 | `openai-compatible` | DashScope Key | `qwen-max` / `qwen-plus` | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| 智谱 / 月之暗面 / MiniMax | `openai-compatible` | 对应平台 Key | 对应平台公开模型号 | 对应平台兼容接口地址 |

DeepSeek 配置示例：

```bash
HKC_LLM_PROVIDER=deepseek
HKC_LLM_API_KEY=sk-你的DeepSeek密钥
HKC_LLM_MODEL=deepseek-chat
```

云端模型必须填写对应平台的真实 API Key，不能使用 Ollama 的占位值。

### 5. Embedding 模型

检索模型使用 sentence-transformers，不走 Ollama。

```bash
HKC_EMBEDDING=local
HKC_EMBEDDING_MODEL=BAAI/bge-m3
```

首次使用时会自动从 HuggingFace 下载模型，约 2.2GB；也可以配置本地模型路径。

不追求语义精度时，可以不配置，默认使用 `stub` 伪语义实现。

### 6. 配置文件与优先级

- `.env` 是模型配置的权威来源，修改后重启生效。
- 网页端「连接设置」中的「知识抽取模型」属于可选运行时覆盖，保存在浏览器 localStorage。
- 如果希望始终使用 `.env` 配置，网页端对应配置留空。
- 网页端第一个「API Key」是后端访问密钥，对应 `.env` 中的 `FOXCLAW_API_KEY`，与模型 API Key 无关。

更换 Embedding 模型可能改变向量维度，例如从 384 维变为 1024 维，需要重建知识库索引。

### 7. 知识摄入限制

| 入口 | 上限 | 超限表现 |
|---|---|---|
| 文件上传 | 20 MB / 个文件 | `413 文件过大` |
| 粘贴文本 | 2,000,000 字符 | `413 文本过大` |
| 单文档分段 | 默认 800 段 | 只处理前 N 段并输出警告 |

设置：

```bash
HKC_MAX_CHUNKS_PER_DOC=800
```

设置为 `0` 表示不限制单文档分段数。

### 8. 支持的文件格式

```text
.pdf
.md
.markdown
.txt
.epub
.mobi
.azw3
.azw
.docx
.xlsx
```

注意：

- `.doc` 不支持。
- 扫描版 PDF 当前没有 OCR，纯图片页面无法提取文字。

### 9. 分块规则

```text
每段上限：1792 字符
相邻重叠：224 字符

每约 1568 个字符
≈ 1 个分段
≈ 1 次 LLM 抽取单元
```

分块是模型调用的计费和耗时单位，不是可随意调整的参数。

### 10. 摄入耗时与费用参考

以下为 batch=4、并发=8、云端 DeepSeek 中文内容的实测参考：

| 中文内容 | 文件大小 | 分段数 | 预计耗时 |
|---|---:|---:|---:|
| 10 万字符 | 约 100 KB | 约 64 段 | 约 6 分钟 |
| 50 万字符 | 约 500 KB | 约 320 段 | 约 32 分钟 |
| 100 万字符 | 约 1 MB | 约 640 段 | 约 1 小时 |
| 700 万字符 | 约 20 MB | 约 4400 段 | 约 7 小时 |

token 换算参考：

```text
每 1 万字符
≈ 4000 输入 Token
≈ 2000 输出 Token
```

以上费用和耗时为估算参考，实际情况取决于模型平台、调用价格和网络状况。英文内容按字符计算通常是中文的 2–3 倍。

### 11. 单文档分段上限

默认 800 段，约对应 125 万字符。

| 分段上限 | 覆盖字符 | 预计耗时 | 云端成本参考 |
|---|---:|---:|---:|
| 800（默认） | 约 125 万 | 约 1.3 小时 | 约 3 元 |
| 2000 | 约 313 万 | 约 3.3 小时 | 约 8 元 |
| 0（不限） | 约 700 万 | 约 7 小时起 | 约 17 元 |

成本参考按照 `deepseek-chat` 公开价格粗略估算，实际以所用平台价格为准。

不建议长期取消分段上限。一次误传大型文件可能导致长时间模型调用和额外费用。

另外，超出分段上限时，整份文件的 SHA-256 已经入库。重复上传同一文件会被去重，因此不能简单地调高上限后重新上传补齐内容。

确实需要完整摄入时，建议先将文件按章节拆分，再分别上传。

### 12. 实践建议

- 单文件尽量控制在 2–5 MB。
- `HKC_MAX_CHUNKS_PER_DOC` 建议保持默认 800。
- 超长资料优先拆分后上传。
- 大文件上传使用后台处理，避免长时间占用当前请求。
- 相同内容重复上传会返回 `409 该文件内容已摄入过`。
- 如果出现 JSON 解析失败，优先检查模型输出是否被截断，可调小 `HKC_EXTRACT_BATCH` 或增大 `HKC_EXTRACT_MAX_TOKENS`（默认 8192）。
- 如果没有 JSON 解析失败，再检查 API Key 和网络连接。

---

## 五、环境要求

- Python 3.11 及以上。
- 推荐 Python 3.12。

Windows 用户注意：

不要将项目放在 OneDrive 接管的目录中，例如文档、桌面、图片等位置。Python 可能无法在重定向占位符内正常创建目录。

建议使用简单路径：

```text
C:\foxclaw
```

---

## 六、快速开始

### 1. 创建虚拟环境

```bash
python -m venv .venv
```

Windows：

```powershell
.venv\Scripts\activate
```

macOS / Linux：

```bash
source .venv/bin/activate
```

### 2. 安装依赖

```bash
pip install -r requirements.txt
pip install -e . --no-deps
```

### 3. 运行全量测试

```bash
python tests/run_all.py
```

### 4. 配置模型 API Key

根据实际使用的模型提供方设置对应密钥。

DeepSeek 示例：

Windows PowerShell：

```powershell
$env:DEEPSEEK_API_KEY="sk-..."
```

macOS / Linux：

```bash
export DEEPSEEK_API_KEY=sk-...
```

也可以根据实际配置使用 Anthropic API Key。

### 5. 启动服务

```bash
python -m uvicorn foxclaw.api:app --port 8000
```

详细运行说明：

[docs/RUN_CN.md](docs/RUN_CN.md)

版本变更记录：

[CHANGELOG_CN.md](CHANGELOG_CN.md)

---

## 七、Docker 部署

### 1. 构建镜像

```bash
docker build -t foxclaw .
```

### 2. 启动容器

```bash
docker run -d --name foxclaw \
  -p 8000:8000 \
  --env-file .env \
  -v foxclaw_data:/app/foxclaw_data \
  foxclaw
```

### 3. 部署注意事项

- API Key 通过 `--env-file .env` 注入，不要写入镜像。
- 数据目录建议使用 Docker volume 持久化。
- 服务默认监听 8000 端口。
- 默认配置适合本机访问，对外暴露前必须设置访问密钥。

---

## 八、许可证

FoxClaw 使用 MIT License。

完整许可证见 [LICENSE](LICENSE)。

`vendor/` 下内嵌组件保留各自的许可证，详见 [vendor/hkc/LICENSE](vendor/hkc/LICENSE)。

---

**FoxClaw — A Personal AI Agent for Everyday Work.**