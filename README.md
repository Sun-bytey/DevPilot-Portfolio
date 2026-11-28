# DevPilot

DevPilot 帮助研发团队按版本查找规范、核对回答来源，并把已确认的问题转成可追溯的工单。工作台把资料原文、Agent 草稿、人工审批和最终工单串在同一次运行中。

## 浏览器演示

DemoShop 的领取接口要求幂等键保留 24 小时。导入 v2.1 领取接口规范后，工作台给出答案，点击引用可定位到原文第 5–8 行。单 Agent 根据同一份规范拟出重复领取的修复草稿，经人工批准后生成工单 **DP-000006**。 [演示样例](samples/documents/claims-v2.1.md)

![带引用的资料问答与原文出处](docs/portfolio/qa-citation.png)

[已创建的工单详情](docs/portfolio/created-issue.png) · [待审批界面](docs/portfolio/approval.png)

问答和工单详情截图来自 2026-11-27 的浏览器实测。问答的 3 个引用和草稿的 2 个引用均可打开。批准后生成一张工单，工单详情记录了审批来源。DemoShop 资料和缺陷均为自编演示场景。

## 架构与实现

```mermaid
flowchart LR
    Vue[Vue 3 / TypeScript] --> API[FastAPI]
    API --> PG[PostgreSQL / pgvector]
    PG --> Dispatcher[Outbox Dispatcher]
    Dispatcher --> Redis[Redis]
    Redis --> Worker[Celery Worker]
    Worker --> PG
    Worker --> Embed[FastEmbed / CPU]
    Worker --> Agent[LangGraph / DeepSeek]
```

- **版本化检索与引用**。支持 Markdown 和文本 PDF。Worker 完成解析与向量索引后激活新版本。按业务版本组合向量与 BM25 检索，引用绑定文档版本与行号或页码。
- **审批与持久化运行**。单 Agent 查询资料和工单，把草稿存为待审批。批准载荷通过版本和哈希绑定，任务从 PostgreSQL checkpoint 继续并幂等建单。工作台以 SSE 提供进度，运行详情记录调用、耗时和用量。

权限、恢复、会话记忆、MCP 和受限多 Agent 的实现见 [架构说明](docs/architecture.md) 与 [Agent 设计](docs/agent-design.md)。

## 从源码启动

以下步骤使用 Docker Compose 的 Linux 容器。Windows 上先启动 Docker Desktop，使用 PowerShell 7。需要 Python 3.10 或更新版本运行一次标准库初始化脚本，也需要网络拉取镜像和固定版本的 Embedding 权重。

1. 在源码根目录生成本机 `.env`，脚本会生成随机数据库密码和 MCP 签名密钥。

   ```powershell
   python scripts/init_local_env.py
   ```

2. 将 `.env` 中同名的 Embedding 字段替换为下列值。保留初始的 Chat 字段为空即可体验登录、导入和混合检索。

   ```dotenv
   EMBEDDING_PROVIDER=fastembed
   EMBEDDING_MODEL=BAAI/bge-small-zh-v1.5
   EMBEDDING_DIM=512
   EMBEDDING_PROFILE=bge-small-zh-v1.5-512-46fbe35-v1
   EMBEDDING_MODEL_PATH=var/models/bge-small-zh-v1.5
   EMBEDDING_MODEL_SHA256=1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38
   ```

3. 构建镜像，下载固定模型权重，再启动网页、应用、迁移、Worker 与 Dispatcher。

   ```powershell
   docker compose build migrate api worker-agent worker-index dispatcher web
   docker compose run --rm --no-deps migrate /app/backend/.venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Qdrant/bge-small-zh-v1.5', revision='46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59', local_dir='/app/var/models/bge-small-zh-v1.5', allow_patterns=['config.json','model_optimized.onnx','special_tokens_map.json','tokenizer.json','tokenizer_config.json'])"
   docker compose up -d --wait --wait-timeout 180 web dispatcher worker-agent worker-index
   ```

4. 创建本地账号，按提示输入两次至少 12 字符的密码。打开 <http://127.0.0.1:5103> 登录并创建空间。就绪检查在 <http://127.0.0.1:5103/api/v1/health/ready>。

   ```powershell
   docker compose exec api /app/backend/.venv/bin/python -m devpilot.cli account create demo-user
   ```

结束演示时运行 `docker compose stop`，数据库与原文仍保存在本机。

## 复现 DemoShop

1. 进入「资料」，上传 [`claims-v2.1.md`](samples/documents/claims-v2.1.md)，将资料标题填为「DemoShop v2.1 领取接口样例」，适用业务版本填 `v2.1`。等待索引状态变为「可检索」。
2. 进入「资料搜索」，选择「混合检索」，指定 `v2.1`，搜索「X-Request-Key 应保留多久」。打开命中片段，核对 `24 小时` 和来源行号。到这一步只使用本机 CPU Embedding。
3. 体验在线模型时，在 `.env` 将 `LLM_PROVIDER` 设为 `deepseek`、`LLM_BASE_URL` 设为 `https://api.deepseek.com`、`LLM_MODEL` 设为 `deepseek-flash`，并在本机填写 `LLM_API_KEY`。用 `docker compose up -d --wait --wait-timeout 180 --force-recreate api worker-agent web` 重新载入配置。发送问答或生成草稿时按模型用量计费。
4. 在「问答工作台」选择「固定资料问答」和「混合检索」，指定 `v2.1`，提问「根据领取接口规范，X-Request-Key 应保留多久？请引用原文。」点开回答中的引用。
5. 新开会话，选择「单 Agent 分析」，指定 `v2.1`，提交下面的题目。核对草稿和引用后点击「批准并创建工单」，再打开返回的工单编号。

   > 根据《DemoShop v2.1 领取接口样例》查证并引用原文，为以下模拟缺陷拟定修复工单，提交人工审批。DemoShop v2.1 的 `POST /v2.1/claims` 首次请求已成功提交数据库，但 HTTP 响应丢失。用同一个 `X-Request-Key` 和同一请求体重试后，系统生成第二条领取记录并返回不同回执。预期同键同载荷只产生一条记录并返回原回执，同键异载荷返回 `IDEMPOTENCY_CONFLICT`，幂等键保留 24 小时。写明复现步骤、实际与预期行为、验收标准和资料引用。

## 开发与验证

Windows 宿主开发在本机运行 Vue 和 FastAPI，由容器提供数据库、Redis、Worker 和 Dispatcher。安装依赖、启动和停止命令见 [开发说明](docs/development.md#每日启动与关闭)。

免费回归使用 Git 工作区、真实 PostgreSQL、pgvector、Redis 和确定性模型夹具。安装 [开发依赖](docs/dependencies.md) 后，Windows 用 [`scripts/verify.ps1`](scripts/verify.ps1)，Linux 用 [`scripts/verify.sh`](scripts/verify.sh)。构建、类型、接口和测试的 CI 入口见 [确定性检查工作流](.github/workflows/ci.yml)。

从干净源码副本首次启动通过，后端 553 项与前端 38 项免费回归通过。 [求职版验证记录](docs/portfolio/verification.md)

修复版定向复测完成 51 个槽位，覆盖历史版本召回、审批与跨空间访问边界。 [验收摘要](docs/acceptance/README.md)

## 源码目录

| 目录 | 内容 |
| --- | --- |
| `frontend/` | Vue 工作台、资料与工单界面 |
| `backend/` | FastAPI、资料索引、Agent、审批、迁移和测试 |
| `deploy/`、`compose.yaml` | PostgreSQL、Redis、容器和 Nginx 配置 |
| `samples/`、`evals/` | 自编资料与工单样例、评价协议和执行入口 |
| `docs/`、`scripts/` | 工程说明、验收摘要与运行脚本 |
