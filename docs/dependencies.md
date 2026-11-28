# 依赖管理

S04：锁文件共 130 个 Python 包。`tokenizers 0.23.3` 明确列为直接运行依赖，用于离线校验 BGE 的实际输入窗口；固定 tokenizer 与 MIT 许可见 `backend/src/devpilot/knowledge/tokenizer/`。新增 `reportlab 4.5.1` 只属于 dev 组，用于可重复生成自编文本 PDF；生产镜像使用 --no-dev，不安装 PDF 生成器或浏览器测试工具。pypdf 与 markdown-it-py 已用于实际解析，jieba/rank-bm25 继续等待检索阶段。

以锁文件中的版本为准，本文描述用途。Python 要求 `>=3.12,<3.13`，本机固定为 3.12.15；Node 要求 `>=24.14,<25`，本机、CI 与前端容器选用 24.14.0。

| 范围 | 已安装工具/依赖 | 用途 |
| --- | --- | --- |
| Python 管理 | uv 0.13.1、`backend/uv.lock` | 独立解释器、虚拟环境和可重复安装 |
| API | FastAPI、Uvicorn、Pydantic / Settings、HTTPX、multipart | API、配置、HTTP 和上传基础 |
| 数据 | SQLAlchemy、psycopg binary/pool、Alembic、pgvector | PostgreSQL、迁移和向量存储 |
| 后台任务 | Redis、Celery | 后续 Linux Worker、队列与缓存 |
| AI | LangChain、LangGraph、PostgreSQL checkpoint、MCP | 后续 Agent、持久恢复和协议接入 |
| 本机向量推理 | FastEmbed 0.9.0、ONNX Runtime 1.31.0、tokenizers 0.23.3 | CPU 中文 Embedding；模型缓存于 `var/models/`，不进 Git |
| 文档检索 | pypdf、markdown-it-py、jieba、rank-bm25 | 后续解析、中文切词和检索 |
| 身份验证 | argon2-cffi | Argon2id 密码散列与登录时参数升级 |
| 后端开发 | Ruff、mypy、pytest、pytest-asyncio、pytest-cov | 规范、类型与测试 |
| 前端运行 | Vue 3、Router、Pinia、Element Plus、markdown-it、DOMPurify | 页面、状态和安全内容呈现 |
| 前端开发 | TypeScript 5.9、Vite 8、vue-tsc、ESLint、Prettier | 构建、类型与代码规范 |
| 前端测试 | Vitest、Vue Test Utils 2.4.6、jsdom 26、Playwright | 后续组件测试和浏览器回归 |
| S02 浏览器验收 | Python Playwright 1.64.0、pyee 14.0.0 | 真实 API/Vite 隔离验收；仅开发依赖，不进入生产安装 |

依赖安装不代表功能已实现。TypeScript 保留 5.9 系列以匹配当前 lint 工具支持范围。Vue Test Utils 使用 2.4.6，避免新版传递依赖要求 Node 24.15 而与本机 24.14 不一致。npm 安装可能提示旧版 glob 的弃用信息；本次 npm audit 未报告已知漏洞，仍应在后续升级时重新检查。

更新依赖时修改清单并由工具重新生成锁文件，运行相关验证，不手工编辑锁内容。后端使用 `uv add --project backend`，前端使用 `npm install --save-exact` / `--save-dev --save-exact`。本机 uv 位于 `.tools/bootstrap/Scripts/uv.exe`，可先加载 `scripts/_common.ps1` 并通过 `Get-UvPath` 获得路径。

S02 的 Python 锁文件解析共 129 个包，浏览器复用 `.tools/playwright` 中的 Chromium 缓存。`uv sync --no-dev` 排除 Python 浏览器测试工具。覆盖率使用 pytest-cov/coverage 的分支统计，配置 `concurrency=["thread","greenlet"]` 与 `patch=["subprocess"]`，覆盖 SQLAlchemy 异步执行和账号 CLI 子进程；统计范围为已有实现，空占位文件不证明相应功能完成。依据：[coverage 配置](https://coverage.readthedocs.io/en/7.16.2/config.html)、[pytest-cov 子进程支持](https://pytest-cov.readthedocs.io/en/latest/subprocess-support.html)。

第三方安装依据：[uv 安装](https://docs.astral.sh/uv/getting-started/installation/)、[uv Python 管理](https://docs.astral.sh/uv/guides/install-python/)、[Docker Desktop Windows 安装](https://docs.docker.com/desktop/setup/install/windows-install/)、[Vite 起步](https://vite.dev/guide/)。

S01 使用现有 HTTPX 实现薄适配，不增加供应商 SDK。Chat 锁定用户确认的 DeepSeek `deepseek-flash`，本机 Codex 配置也使用此 ID；官方说明其当前对应 V4.1-Flash-1017。JSON Output 的本地严格校验与服务端严格 Schema 能力分别描述。[DeepSeek 接口](https://api-docs.deepseek.com/)、[结构化输出说明](https://api-docs.deepseek.com/guides/json_mode/)。

本机向量模型为 MIT 许可的 `BAAI/bge-small-zh-v1.5`，通过 Qdrant 的 ONNX 转换权重推理，512 维，CPU 两线程；模型文件约 90 MB，首次下载需要网络，已缓存的固定快照可以离线推理。实测维度/profile/文件 SHA-256 见 `acceptance/S01-model-capabilities.json`，部署和重建见 `model-integration.md`。[FastEmbed 模型表](https://qdrant.github.io/fastembed/examples/Supported_Models/)、[原模型卡](https://huggingface.co/BAAI/bge-small-zh-v1.5)。
