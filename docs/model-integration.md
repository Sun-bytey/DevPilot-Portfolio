# S01 模型接入与向量模型说明

更新时间：2026-10-26。S01 模型适配、S05 实际索引及 S06 持久化引用问答已实现；Agent 自主工具决策进入后续 S07。本节保留 S01 能力与模型解释。

S04 更新（2026-10-24）：已实现离线解析和切分，不执行向量推理。固定 BGE tokenizer 随代码校验 SHA-256；当前 512-token 模型窗口使有效目标/重叠/上限为 510/80/510，预留两个特殊 token，而非直接沿用原方案 600/80/900。来源及许可见 tokenizer/README.md，行为决策见 [ADR 003](adr/003-document-sources.md)。S05 接入实际 Embedding 与索引激活，S04 的 pending 不表示已生成向量。

## 两种模型在项目中的分工

DeepSeek 是负责理解任务、生成回答和提出工具调用的大语言模型。向量模型（Embedding 模型）把一段文本变成一组数字，使程序能够计算两段文本的语义相似程度。这里的一组数字有 512 个分量，称为 512 维向量；它不是 512 个关键词，也不是 512 条回答。

例如，用户问“数据库连不上怎么办”，资料中写的是“PostgreSQL 连接超时”。即使关键词不完全相同，合适的向量模型仍可能让两段文本靠近。检索系统可以据此取回相关资料，再交给 DeepSeek 组织回答。相似度只是检索信号，不是回答正确的概率，也不保证一定找到正确材料。

后续知识问答的目标流程是：文档切分后生成向量并存入 PostgreSQL/pgvector；提问时把问题也转换成向量，在当前用户有权访问的文档中检索；将找到的原文和来源交给 DeepSeek，生成带引用的回答。S01 已验证模型能运行和形状契约，切分、权限过滤、检索、引用和答案评价分别属于后续 S04–S07。

本机使用 `BAAI/bge-small-zh-v1.5`，由 FastEmbed 的 ONNX Runtime 在 CPU 上运行。首次需要下载权重，固定快照缓存完成后无需向在线 Embedding 服务传送文本，不收取供应商 API 调用费；仍会占用本机内存、CPU 和电力。它不需要额外常驻一个向量模型服务，也不需要 GPU。适配器在第一次向量请求时加载并复用模型，推理放到后台线程，避免阻塞 API 事件循环。

模型较小、适合先建立本项目的中文检索基线；实际检索效果仍要在 S06/S07 用自建语料测量。英文代码、长文档和领域术语的效果不能仅凭本次两个中文样例断言。[模型卡](https://huggingface.co/BAAI/bge-small-zh-v1.5)、[FastEmbed 支持表](https://qdrant.github.io/fastembed/examples/Supported_Models/)。

## 当前 Chat 配置

| 项目 | 当前值/规则 |
| --- | --- |
| provider | `deepseek` |
| Base URL | `https://api.deepseek.com` |
| model | `deepseek-flash`，与本机 Codex/OpenCodex provider 的实际配置一致 |
| 当前官方版本说明 | V4.1-Flash-1017；模型 ID 为可变化服务的别名，不承诺服务端权重永久冻结 |
| 协议 | OpenAI 兼容 Chat Completions；没有依赖 Codex/OpenCodex 代理运行 |
| 思考模式 | S01 适配器对 DeepSeek 显式 `disabled`；本次不验证思考模式 |
| 结构化结果 | JSON Output + 本地 Pydantic 严格验证；不宣称服务端严格 JSON Schema |
| 凭据 | 忽略的本机 `.env` 中 `LLM_API_KEY`；用户已授权从本机配置复用，不入库、不展示 |

与 Codex 保持一致指服务地址和模型 ID。DevPilot 的提示词、工具、协议入口和采样上下文独立，输出不承诺与 Codex 完全相同。[DeepSeek 首次调用](https://api-docs.deepseek.com/)、[Chat 参数](https://api-docs.deepseek.com/api/create-chat-completion/)、[JSON Output](https://api-docs.deepseek.com/guides/json_mode/)。

ChatClient 的 `complete()`、`stream()` 返回项目自己的 `ChatResult` / `StreamEvent`。工具参数只解析为 JSON 对象；参数业务校验与执行必须由 S06 工具注册和 service 完成。`response_model` 使用项目 Pydantic Schema，非法、截断或拒绝输出报 `MODEL_SCHEMA_INVALID`，不自动修补，也不因此再次收费调用。

网络超时、429/502/503/504 最多重试 `LLM_MAX_RETRIES` 次，采用退避和抖动；Retry-After 在 30 秒内时等待至少其要求的时间，超过 30 秒直接返回可重试错误，交由调用者稍后处理。401/403/400 不重试。已建立的流式读取发生中断时不重放请求、不生成 done；没有 `[DONE]` 或合法 finish reason 也不记成功。调用者取消流时应关闭异步生成器，释放连接。

每次请求尝试记录 HTTP 状态、provider request ID、耗时和供应商提供的 usage。未提供的 usage、未配置价格、故障请求费用保留 `None`，不填零；S01 不实现数据库用量账本和前端观测面板。API Key 不进入浏览器，ready 也不调用模型。

## 固定的 Embedding profile

| 项目 | 值 |
| --- | --- |
| provider | `fastembed` |
| 模型 / ONNX 仓库 | `BAAI/bge-small-zh-v1.5` / `Qdrant/bge-small-zh-v1.5` |
| HF revision | `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59` |
| profile | `bge-small-zh-v1.5-512-46fbe35-v1` |
| 实测维度 | `512`，替换原方案未经验证的 1024 默认目标 |
| ONNX SHA-256 | `1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38` |
| query 前缀 | `为这个句子生成表示以用于检索相关文章：` |
| document 输入 | 原始切分文本，不加 query 前缀 |
| 序列边界 | 模型为 512-token 截断型；S04 必须使片段与查询预处理尊重 tokenizer 上限，不能把它理解为 512 个汉字 |
| 输出 | FastEmbed 提供归一化向量；适配器检查数量、维度与有限数值 |
| 执行 | CPUExecutionProvider、两线程；单实例推理串行、批次 16；单次接口最多 128 条非空文本 |

所有缓存文件 SHA-256 和实测结果在 [验收摘要](acceptance/README.md)。运行时加载固定快照目录，并在加载前检查 ONNX 权重 SHA-256。本机配置中 `EMBEDDING_MODEL_PATH` 使用项目相对路径，容器挂载 `var/models` 后使用同一组文件。不要把 Windows 绝对路径写进可共享配置。

向量库中的向量必须来自同一个 profile。更换维度、模型、权重、前缀或预处理时更换 profile 并重建索引；不能将 512 维向量塞入 1024 维列，也不能混用不同模型的同维向量。S05 再实现 profile 的数据库绑定和激活校验。

## 新电脑重建

在项目根目录使用 PowerShell 7，先运行既有 bootstrap。它不会覆盖已有 `.env`：

```powershell
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/bootstrap.ps1
```

在 PowerShell 7 交互终端加载项目环境后，使用已锁定依赖中的 Hugging Face Hub 下载指定 revision，仅取模型所需五个文件：

```powershell
. ./scripts/_common.ps1
$uvExe = Get-UvPath
& $uvExe run --project backend python -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Qdrant/bge-small-zh-v1.5', revision='46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59', cache_dir='var/models/fastembed', allow_patterns=['config.json','model_optimized.onnx','special_tokens_map.json','tokenizer.json','tokenizer_config.json'])"
```

在本机 `.env` 填 Chat 配置和 Key；不要把 Key 发到聊天、截图或提交中。Embedding 填以下非敏感值：

```dotenv
EMBEDDING_PROVIDER=fastembed
EMBEDDING_MODEL=BAAI/bge-small-zh-v1.5
EMBEDDING_DIM=512
EMBEDDING_PROFILE=bge-small-zh-v1.5-512-46fbe35-v1
EMBEDDING_MODEL_PATH=var/models/fastembed/models--Qdrant--bge-small-zh-v1.5/snapshots/46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59
EMBEDDING_MODEL_SHA256=1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38
```

下载失败时先处理网络或完整性，不更换来源、关闭 TLS 校验或填造向量。当前机器已经完成下载、校验和真实推理，无需重复下载。模型缓存和原始权重不提交 Git。

## 验证入口与费用

S05 已将这个固定本机模型用于 Linux index Worker 的真实批量索引，`chunks.embedding` 为 `public.vector(512)`。完整模型调用记录在 job 关联的 model_calls：成功本机推理费用为 0，未提供的 token 用量保持 null，中断费用保持未知。普通统一检查使用确定性夹具；S05 浏览器回归实际运行本机 CPU，不调用付费 Chat。换模型/profile/维度需要协调迁移并重建索引，不能直接改 `.env` 继续混用旧空间向量。

确定性验证需要真实 PostgreSQL/Redis，不进行付费模型调用：

```powershell
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/verify.ps1
```

真实探针会收费，必须重新确认预算后由操作者显式运行；以下是命令参考，普通开发不重复执行：

```powershell
. ./scripts/_common.ps1
$uvExe = Get-UvPath
& $uvExe run --project backend python scripts/smoke_real_model.py --allow-paid-calls --budget-cny 1
```

能力探针面向经配置的 DeepSeek Flash 端点，使用项目自编样例，最多发送五次请求。探针限制请求体和输出，关闭自动重试。运行前参考供应商价格估算用量。 [官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

[演示与定向复测结果](acceptance/README.md)
