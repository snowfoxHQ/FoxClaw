# Foxclaw 配置指南

所有密钥统一在项目根目录的 `.env` 文件里配置，不写死在代码中。这样密钥不随代码分发，换密钥也只改一处。

## 三步开始

1. **复制模板**

   把项目根目录的 `.env.example` 复制一份，改名为 `.env`：

   ```powershell
   Copy-Item .env.example .env    # Windows
   cp .env.example .env           # macOS / Linux
   ```

2. **填入你的 Key**（用文本编辑器打开 `.env`，等号后面填，不要加引号）

3. **启动**

   ```powershell
   foxclaw serve
   foxclaw config check           # 只读检查拼错的键、类型写错、互相矛盾的组合
   ```

   浏览器打开 http://localhost:8000（默认只监听 `127.0.0.1:8000`，`--host` / `--port` 可改）。

启动时看日志确认：

- `✓ 已加载配置文件 .env` —— `.env` 被读到了（设置了 `FOXCLAW_SKIP_DOTENV=1` 时不打印）
- `✓ 模型路由: <provider>（<model>）` —— 括号里是当前生效的模型
- 若显示降级提示 —— 会注明原因（缺 Key 或缺库）

## 各项 Key 说明

### 大模型（至少配一个，系统才真实工作）

配任意一个即可，系统自动探测启用。默认探测优先级：Claude → GPT → DeepSeek → Gemini → 通义 → 本地 → MiniMax → 通用 OpenAI 兼容。

显式指定时用 `LLM_PROVIDER`（旧名 `FOXCLAW_PROVIDER` 仍兼容），模型名用 `LLM_MODEL`（旧名 `FOXCLAW_MODEL` 已弃用）。

| 配置项 | 模型 | 获取地址 | 备注 |
|--------|------|----------|------|
| `DEEPSEEK_API_KEY` | DeepSeek | platform.deepseek.com | |
| `ANTHROPIC_API_KEY` | Claude | console.anthropic.com | |
| `OPENAI_API_KEY` | GPT | platform.openai.com | |
| `GOOGLE_API_KEY` | Gemini | aistudio.google.com | 需 `pip install -e ".[gemini]"` |
| `DASHSCOPE_API_KEY` | 通义千问 | dashscope.aliyun.com | |
| `LOCAL_LLM_BASE` | 本地模型 | Ollama / vLLM 的地址 | 如 `http://localhost:11434/v1` |
| `MINIMAX_API_KEY` + `MINIMAX_GROUP_ID` | MiniMax | platform.minimaxi.com | 两项需同时配置 |
| `LLM_API_KEY` + `LLM_BASE_URL` | 通用 OpenAI 兼容 | 自建或第三方兼容端点 | 两项需同时配置 |

`openai` 和 `anthropic` SDK 已随项目安装，无需单独装。不配任何模型 Key 也能运行，但 LLM 回复是占位文本，部分语义能力也会简化。

行程距离按经纬度直线估算，前端绘制坐标示意图，不需要额外地图 Key。

### 检索模型（留空即用内置默认）

记忆与知识库的语义检索靠它。留空使用内置默认模型，首次启动自动下载、之后可离线。换模型会让已落盘的向量维度不匹配，启动时告警并要求重建索引。

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `EMBEDDING_MODEL` | Embedding 模型名 | 内置默认 |
| `HKC_EMBEDDING` | 向量后端：`auto` 本地优先 / `local` 强制本地 / `stub` 关闭语义 / `tei` 远程服务 | `auto` |
| `HKC_EMBEDDING_URL` | `tei` 模式下的远程服务地址 | `http://localhost:8080` |
| `HKC_EMBEDDING_MODEL` | 仅 HKC 使用的模型，留空则跟随 `EMBEDDING_MODEL` | 空 |

### 运行参数（可选）

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_DATA_DIR` | 数据目录 | `./foxclaw_data` |
| `HKC_DATA_DIR` | 知识库数据目录 | `./hkc_data` |
| `FOXCLAW_PORT` | HTTP 监听端口 | `8000` |
| `FOXCLAW_CONTEXT_MAX_TOKENS` | 单次 LLM 调用的上下文上限，超过则分级压缩；置 0 关闭压缩 | `6000` |
| `FOXCLAW_TOOL_TIMEOUT` | 单个工具调用硬超时（秒），超时跳过该步 | `45` |
| `FOXCLAW_TOOL_TIER` | 工具 schema 分级：`core` 首屏只给核心工具，感知工具按需加载；`all` 全部下发 | `all` |
| `FOXCLAW_UPDATE_CHECK` | 设为 1 后启动时查一次新版本（24h 缓存），默认关 | `0` |

### 知识库调优（通常不用改）

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `HKC_MAX_CHUNKS_PER_DOC` | 单文档最多切多少 chunk；0 或负数表示不限制 | `800` |
| `HKC_EXTRACT_CONCURRENCY` | 抽取并发数 | `4` |
| `HKC_EXTRACT_BATCH` | 每批条数 | `1` |
| `HKC_LLM_TIMEOUT` | 单次抽取 LLM 超时（秒） | `60` |
| `HKC_VECTOR_IVF_THRESHOLD` | 向量数超过此值时索引升级 Flat → IVF；0 禁用 | `10000` |
| `HKC_EMB_TORCH_THREADS` | embedding 计算线程数 | `2` |

### 记忆后端

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_MEMORY_BACKEND` | `hmr` 或 `vecrecall`；切换不迁移旧数据，切回原数据仍在 | `hmr` |
| `FOXCLAW_MEMORY_CHAIN` | 1 = 每条记忆写 sha256 区块哈希链（仅 vecrecall 生效，存储约翻倍） | `0` |

### 执行模式

写操作可以选择在本地执行，或交由受治理的执行服务处理：

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_EXECUTION_BACKEND` | 写操作执行模式：`local` 本地、`serve` 受治理、`auto` 自动选择；只读操作始终在本地 | `local` |
| `FOXCLAW_ADMIN_TOKEN` | 运行时切换执行模式所需的管理令牌；留空时拒绝运行时切换 | 空 |
| `FOXCLAW_SERVE_URL` | 治理服务地址 | 空 |
| `FOXCLAW_SERVE_TOKEN` | 访问治理服务的凭证，优先级高于 `FOXCLAW_SERVE_TOKEN_FILE` | 空 |
| `FOXCLAW_SERVE_TOKEN_FILE` | 凭证文件路径，仅在未设置上面的凭证时读取，去除首尾空白 | 空 |
| `FOXCLAW_SERVE_HEALTH_INTERVAL` | 健康检查间隔（秒） | `30` |
| `FOXCLAW_SERVE_STRICT_DOWNGRADE` | 设为 1 开启严格降级保护：`auto` 模式在 Serve 不健康时拒绝本地降级；留空保持默认降级 | 空 |

需要审计的操作不会在本地执行；治理服务不可用时，这类操作不会绕过安全限制。不要把凭证写入代码、日志或共享配置；推荐把 `FOXCLAW_SERVE_TOKEN_FILE` 指向仅服务账户可读的文件。

### 电脑操作范围

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_TOOL_USE` | Agent 工具循环；设 `0` 关闭，不支持 tools 的 provider 自动回退 | `1` |
| `FOXCLAW_DESKTOP_ROOTS` | 允许文件与 Shell 操作的工作目录 | 用户主目录 + 系统临时目录 |
| `FOXCLAW_OBSERVE_ALLOW` | 屏幕感知白名单，逗号分隔的 `source:scope`；留空使用内置默认 | `screen:*`, `windows:*`, `uia:*`, `ocr:*` |
| `FOXCLAW_DESKTOP_ACT_DENY` | 默认禁止的高危动作列表；留空使用内置默认 | 删除文件、执行 Shell |
| `FOXCLAW_BROWSER_HEADLESS` | 浏览器无头模式；`=0` 显示窗口 | `1` |
| `FOXCLAW_OBSERVE_DENY` | 屏幕感知黑名单，格式为 `source:scope`，优先级高于白名单 | 空 |
| `FOXCLAW_DESKTOP_ACT_ASK` / `FOXCLAW_DESKTOP_ACT_DENY` | 电脑操作需确认 / 默认拒绝的动作列表 | 内置默认 |
| `FOXCLAW_BROWSER_ACT_ASK` / `FOXCLAW_BROWSER_ACT_DENY` | 浏览器操作需确认 / 默认拒绝的动作列表 | 内置默认 |
| `FOXCLAW_DESKTOP_PROTECT` | 额外受保护的敏感路径 | 内置默认 |
| `FOXCLAW_BROWSER_GUARD_REQUESTS` | 浏览器网络请求防护 | 开启 |

敏感目录与凭据文件始终受保护，不因上述配置放行。每次写操作仍需单独确认，确认一次性有效。

### 电脑操控后端（可选）

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_CUA_BACKEND` | 启用可插拔电脑操控模型后端（`1` 开启） | 关闭 |
| `FOXCLAW_CUA_ALLOW_CLOUD` | 允许云端电脑操控后端 | 关闭 |
| `FOXCLAW_CUA_PROVIDER` | 强制指定电脑操控云端服务商；留空自动选择 | 空 |
| `FOXCLAW_CUA_BACKEND_MODEL` | 覆盖云端后端模型名 | 空 |
| `FOXCLAW_CUA_MASK_REGIONS` | 发送截图前遮罩的屏幕区域，JSON 数组，元素为 `{"x","y","width","height"}` 像素矩形 | 空 |
| `FOXCLAW_CUA_AUTO_MASK` | 云端截图前自动识别并遮罩敏感输入区域（`0` 关闭） | 开启 |

云端后端默认关闭。启用云端访问并完成遮罩配置后，截图才会发送到所选服务商；遮罩失败时不发送。

### 安全与部署（可选）

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_API_KEY` | 设置后非本机接口请求需带 `X-API-Key` 头；本机默认免密 | 无 |
| `FOXCLAW_LOOPBACK_BYPASS` | 设为 0 则本机也强制校验（前端不会自动带 key，浏览器访问会 401） | `1` |
| `FOXCLAW_CORS_ORIGINS` | 逗号分隔的允许来源；留空只放行回环，`*` 全开（危险） | 空 |
| `FOXCLAW_ALLOWED_HOSTS` | 逗号分隔的 Host 白名单，自建域名/反代访问时填这里 | 空 |
| `FOXCLAW_BROWSER_ALLOW_PRIVATE` | 设为 1 允许 Agent 访问局域网地址 | `0` |

服务默认只监听本机；对外暴露前必须设置访问密钥。

### 渠道接入

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_CHANNEL_TRUSTED_SENDERS` | 只有列出的发送者按「指令」执行，其余包成不可信数据块；支持 `sender_id` / `channel:sender_id` / `channel:*` | 空 |
| `FOXCLAW_CHANNEL_TRUST_ALL` | 显式开启「所有渠道所有发送者都可信」，仅在清楚后果时设置 | 空 |
| `FOXCLAW_CHANNEL_SIGNING_SECRET` | 与自建网关共享的 HMAC 密钥，留空不签名；配置后签名失败即不发送 | 空 |
| `FOXCLAW_CHANNEL_SIGNING_KEY_ID` | 密钥轮换对账用，随签名发送但不参与签名计算 | 空 |
| `FOXCLAW_TRUSTED_MODE` | 设为 1 后调用方传 `mode="trusted"` 才可能跳过确认步骤 | 空 |

### 凭证存储（headless 部署）

API key / MCP headers / 聊天凭证的保管链：**OS 凭据库（keyring）→ 加密文件 Vault**，两者皆不可用时**拒绝保存**（fail-closed），不提供可还原混淆回退。桌面环境（Windows/macOS/带桌面会话的 Linux）默认即安全，无需配置。

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_CRED_VAULT` | Broker Vault 后端：`keyring` / `file` / `memory`（仅测试） | `keyring` |
| `FOXCLAW_CRED_VAULT_KEY` | 加密文件 Vault 的主密钥（32 字节 hex）。headless 裸机注入此项即启用持久化 | 无 |
| `FOXCLAW_CRED_VAULT_FILE` | 加密文件 Vault 落盘路径 | `<数据目录>/credential_vault_<ns>.bin` |
| `FOXCLAW_CREDENTIAL_BROKER` | `1` 开启凭证隔离：聊天凭证经回环代理，SDK 只持会话令牌，原始 key 不进主进程 | 关 |

headless 主密钥来源必须是 vault 所在盘/权限域之外：推荐 systemd `LoadCredentialEncrypted` 或 KMS 注入环境，不要与数据目录同盘明文存放。不注入主密钥且无凭据库时，保存凭证会得到 503（报错含指引），已保存的功能重启后需重配。

### 内容闸门

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_CONTENT_GUARD_MODE` | `enforce` 拦截 / `audit` 只记录 / `off` 关闭 | `enforce` |
| `FOXCLAW_CONTENT_LEXICON` | 外部词表文件路径，多个用逗号分隔 | 无 |
| `FOXCLAW_SENSITIVE_WRITE_MODE` | 高敏感记忆写入三档：`audit` / `warn`（记录+告警不拦截）/ `enforce`（转待确认） | `warn` |

详见 [CONTENT_GUARD_CN.md](CONTENT_GUARD_CN.md) / [CONTENT_GUARD.md](CONTENT_GUARD.md)。

### 其他

| 配置项 | 说明 | 默认 |
|--------|------|------|
| `FOXCLAW_SHADOW_ROUNDS` | Harness 影子校准轮数，越小越快进入拦截模式 | `20` |
| `FOXCLAW_UPDATE_CHECK` | 设为 1 后启动时查一次新版本（24h 缓存），默认关 | `0` |
| `FOXCLAW_TRACE_SLOW_MS` / `FOXCLAW_TRACE_SAMPLE` / `FOXCLAW_TRACE_RETAIN` | 慢请求阈值（毫秒）、采样率、内存保留条数 | `1000` / `0` / `5000` |
| `FOXCLAW_GATEWAY` / `FOXCLAW_GATEWAY_RATE` / `FOXCLAW_GATEWAY_QUOTA` | 网关限流开关、速率与配额 | 默认行为 / `600` / `20000` |
| `FOXCLAW_LLM_COOLDOWN` | provider 失败后的重试冷却基准（秒） | `20` |
| `FOXCLAW_CLAWHUB_REGISTRY` | `foxclaw skills install` 走的 ClawHub 地址 | `https://clawhub.ai` |
| `FOXCLAW_IMPORT_ROOTS` | 额外允许导入的目录（逗号分隔） | 空（仅数据目录内） |
| `FOXCLAW_MCP_SERVER` | 设为 1 启动时暴露 MCP 端点供外部 Agent 接入 | `0` |
| `HF_HUB_OFFLINE` | 设为 1 跳过模型版本联网校验（模型尚未下载过时不要开） | 未设置 |

## 安全提示

- `.env` 已加入 `.gitignore`，不会被 git 提交或随代码分发
- 不要把 `.env` 发给别人或上传到公开仓库
- 若 Key 不慎泄露，去对应平台重置（作废旧的，生成新的）
- 服务默认只监听本机；对外暴露前必须设置访问密钥

## 常见问题

**Q: 启动显示 stub 降级，但我配了 Key？**

- 检查日志里的降级原因
- 确认 `.env` 在项目根目录（和 `pyproject.toml` 同级），不是在 `foxclaw/` 里
- 确认等号后面没加引号、没多空格
- 想强制用某个 provider 时，检查 `LLM_PROVIDER` 是否填了不支持的值

**Q: 行程地图是空的？**

- 行程点没填经纬度 → 只显示「暂无坐标」提示，填入坐标后自动画示意图
- 经纬度顺序是「经度,纬度」

**Q: 端口被占用（10048）？**

- 上一个进程没关。先结束该进程再启动，或用 `--port` 换端口
