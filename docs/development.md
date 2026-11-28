# 开发与运行

本页说明宿主开发、服务端口、迁移和调试。首次运行与 DemoShop 演示见 [README](../README.md#从源码启动)，验证结果见 [验收摘要](acceptance/README.md)。

## Windows 本机环境

项目根目录：`./`。

本机已有 Git 2.53.0、Node.js 24.14.0 / npm 11.9.0，继续复用。系统 Python 3.11.9 保持原样，本项目单独安装 Python 3.12.15。Python、uv 引导环境、浏览器均放在 `.tools/`，应用虚拟环境在 `backend/.venv/`，下载缓存放在 `var/cache/`。编辑器的 Python 解释器应选择 `backend/.venv/Scripts/python.exe`。

Docker Desktop 安装在当前用户的 `%LOCALAPPDATA%\Programs\DockerDesktop`，使用 WSL 2 后端。WSL 和 Docker 的系统组件、虚拟磁盘由它们自身管理，不属于 Git 仓库。Celery worker 使用 Linux 容器，后续不在 Windows 原生进程中作为正式 Worker 运行。

在项目根运行：

```powershell
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/bootstrap.ps1
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/verify.ps1
.\scripts\dev.cmd
```

`bootstrap.ps1` 使用现有系统 `python` 建立 uv 引导环境，安装固定 Python、锁定后端依赖、`npm ci` 和 Chromium。当前机器已经完成这些安装，无需每次启动重复运行。新机器仍需先具备 Git、Node 24.14.x、一个可运行的 Python 以及 Docker Desktop / WSL 2。脚本不会自行重启电脑。

`_common.ps1` 仅为当前脚本进程设置项目工具、缓存路径，并补充 Docker CLI/凭据助手目录；不会覆盖用户全局 Python 或 Git 身份。若终端中找不到刚安装的 `docker`，可重新打开终端，也可在项目根执行：

```powershell
. .\scripts\_common.ps1
$dockerExe = Get-DockerPath
& $dockerExe compose ps
```

## 启动模式与端口

所有 Windows 终端操作使用 PowerShell 7（`C:\Program Files\PowerShell\7\pwsh.exe`），`dev.cmd` 已固定调用此路径。

| 服务 | 本机地址/端口 | 说明 |
| --- | --- | --- |
| Vue / Vite | `127.0.0.1:5103` | `/api` 代理到后端 |
| FastAPI | `127.0.0.1:8103` | `/docs`、`/api/v1/health/live`、`/api/v1/health/ready` |
| PostgreSQL | `127.0.0.1:15433` | 容器内部 5432，启用 vector 扩展 |
| Redis | `127.0.0.1:16383` | 容器内部 6379 |

`dev.cmd` 默认启动数据库容器、应用迁移和两个本机应用进程。若端口占用，脚本直接报错并保留原进程。日志在 `var/logs/`。`-CheckOnly` 在验证后自动关闭自己创建的应用进程。`-SkipInfrastructure` 只跳过容器启动，仍要求数据库已就绪以应用迁移；迁移失败会阻止 API 启动。

Windows 本机 API 启动时显式使用 `--loop asyncio:SelectorEventLoop`，解决 psycopg 异步连接与 Windows 默认 Proactor 循环不兼容的问题。独立异步数据库脚本也应使用 `asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)`；后续 Windows 数据库异步测试须选同样的循环。Linux 容器保留默认循环。依据：[psycopg 官方说明](https://www.psycopg.org/psycopg3/docs/advanced/async.html)、[Uvicorn 循环配置](https://uvicorn.dev/concepts/event-loop/)。

容器模式与停止命令：

```powershell
. .\scripts\_common.ps1
$dockerExe = Get-DockerPath
& $dockerExe compose up --build -d
& $dockerExe compose ps
& $dockerExe compose down
```

开发覆盖使用 `compose -f compose.yaml -f compose.dev.yaml up --build`，挂载后端源代码并启用 reload。`down` 保留数据卷，不默认添加 `-v`。当前 `.env` 与初次创建的数据卷密码应保持一致；修改配置不会自动修改已有数据库密码。

`--profile workers` 启动 `worker-agent` / `worker-index`，但当前没有业务任务，不代表 Agent 或索引已经实现。Dispatcher 和 checkpoint 初始化仍需对应任务完成后启用。

## 每日启动与关闭

只阅读、修改代码或文档时，可关闭 Docker。运行完整本地开发环境、访问数据库或调试 Worker 时，Docker Desktop 和它使用的 WSL 2 后端需要运行；Docker Desktop 窗口可以关闭到托盘，不必一直显示。WSL 无需单独打开终端，由 Docker 使用后台环境。

在项目根目录启动本地开发环境。脚本启动 Docker Desktop，等待 PostgreSQL、Redis 和 Worker 就绪，完成迁移后启动本机 API/Vite。浏览器打开 <http://127.0.0.1:5103>。

```powershell
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/lifecycle.ps1 -Action start
```

结束开发时，在项目根目录停止服务。脚本校验受管理进程的身份与 Compose 项目的工作目录，停止当前项目的应用和容器。

```powershell
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/lifecycle.ps1 -Action stop
```

关闭脚本保留 Docker Desktop 和 WSL 后台，因为它们可能被其他项目共用。它也能停止同一仓库的全容器模式。没有进程记录、记录已失效或 PID 被重用时，不据此结束其他进程；遇到端口被未受管理的程序占用或 Compose 同名项目来自其他目录时，会报告并保留对方。原 `scripts/dev.cmd` 前台模式仍使用 Ctrl+C 停止其本机进程。

再次执行启动命令会复用已验证的本项目进程；重复关闭也可执行。启动和关闭通过项目内文件锁串行执行。启动失败后可用关闭脚本清理已启动的本项目服务。若 Docker 引擎不可访问，关闭脚本会停止已确认的本机进程，并提示容器状态无法确认。

启动时复用已有 Worker 镜像，缺少镜像时由 Compose 构建；修改 Worker 使用的 Python 代码或依赖后，按开发需要先执行带 `--build` 的 Compose 命令更新镜像。数据库数据使用命名卷，日常关闭执行 stop，不删除数据卷。

## 配置与业务开发

`.env.example` 是可提交模板，`.env` 由 `scripts/init_local_env.py` 生成随机本地密码和签名密钥，生成器拒绝覆盖已有文件。Settings 已接入基础、模型、会话和登录限流配置；Agent 全局预算等随对应业务阶段实现。

本机 Chat 已配置 DeepSeek Flash，Embedding 已配置本机 CPU 的 BGE-small-zh-v1.5（512 维），重建步骤见 [模型接入说明](model-integration.md)。真实模型 smoke 已实现，需显式授权和预算，不在普通验证中调用。`seed.py` 已实现本阶段工单样例导入；资料导入、`init_checkpoints.py`、业务评价和备份恢复仍在后续阶段。

迁移 head 为 `0004_document_versions`：S03 增加工单、修订、评论和编号 sequence；S04 增加资料、版本和原文/指针保护。CLI `db upgrade` 应用升级，`db check` 检查 ORM 与迁移后的结构是否还有差异。Windows 启动脚本与容器 API 在监听前执行 upgrade；容器迁移失败会直接退出。已有数据卷继续使用，不通过删除卷修复结构。

接口修改后，通过 uv 执行 `scripts/export_openapi.py`，再在前端运行 `npm run generate:api`。统一验证脚本已包含这两个步骤。账号、空间、工单接口及错误模型以 `docs/api/openapi.json` 为准。live 不连接依赖；ready 检查数据库、vector 扩展、Redis 和 migration revision，不发起模型调用。数据库连接故障的业务请求返回可重试 503，不暴露连接串。

## 账号与会话管理

在项目根目录的 PowerShell 7 终端执行；先用日常入口启动数据库。账号管理属于持有本机数据库权限的管理员操作，网页没有公开注册或密码找回入口。

```powershell
& '.\backend\.venv\Scripts\python.exe' -m devpilot.cli account create myname
& '.\backend\.venv\Scripts\python.exe' -m devpilot.cli account reset-password myname
& '.\backend\.venv\Scripts\python.exe' -m devpilot.cli account disable myname
& '.\backend\.venv\Scripts\python.exe' -m devpilot.cli cleanup
& '.\backend\.venv\Scripts\python.exe' -m devpilot.cli db check
```

用户名为 3–64 位 ASCII 字母、数字或 `_ . -`，保存为小写。创建/重置时交互输入两次密码，12–128 字符。禁用和重置会撤销该账号全部 Session；cleanup 只清理到期 Session 和 7 天到期幂等记录，不删除账号、空间或审计。自动化需要密码时可用 `--password-env ENV_NAME`，CLI 从自己的进程环境读取并移除，调用方负责清理自身环境；不得把密码写进参数或源码。

Cookie 为 HttpOnly、SameSite=Lax，路径 `/api/v1`，默认 12 小时。CSRF 只在页面内存中保存，刷新后通过 `/auth/me` 恢复；登录轮换 Session，退出立即撤销。写请求要求精确 Origin 白名单和当前 CSRF，登录要求 Origin。`ALLOWED_ORIGINS` 为逗号分隔的完整源，开发默认允许 localhost/127.0.0.1:5103；换访问地址要同步配置。生产必须 HTTPS 且 `COOKIE_SECURE=true`。默认登录计数为每 300 秒账号 10 次、实际连接 IP 30 次，Redis 故障时拒绝登录；暂不信任客户端转发 IP 头。

空间写操作由服务端重查当前权限，资源不可见返回 404、可见但无操作权限返回 403。owner/maintainer 管理设置与成员，owner 独享归档和所有权转移；普通成员与 viewer 当前只读。创建/动作 POST 需 `Idempotency-Key`；成员与设置更新需当前 `expected_revision`，409 时刷新并确认后重试。归档后所有现有业务写入口只读。

## 工单开发与样例

空间内工单入口为 `/s/{spaceId}/issues`，详情为 `/s/{spaceId}/issues/{issueId}`。表单中复现步骤与验收条件每行一项；owner/maintainer 管理全部工单，member 编辑自己创建或负责的工单，viewer 只读。409 编辑冲突保留草稿，点击重新加载并确认后才替换输入。评论不增加内容 revision，状态流转和内容编辑增加修订并保留快照。

编号由 PostgreSQL sequence 分配，全局唯一且允许回滚间隙。历史与评论只追加。源码和浏览器都不替服务端决定权限，后续工具/Agent 调用应复用 `issues.service`，不能另写一份状态/权限规则。

如需导入三条自建 DemoShop 工单样例，使用已有空间 UUID 和已有有效账号显式执行。命令不创建账号或空间，不清空数据，稳定 seed_key 保证重复执行不增加副本；人工编辑过的样例不会被覆盖。样例内容属于人工自建模拟场景，不代表真实故障或模型输出。

```powershell
# 把示例 UUID 替换为地址栏 /s/ 后的实际空间 UUID
& '.\backend\.venv\Scripts\python.exe' scripts/seed.py --space-id '00000000-0000-0000-0000-000000000000' --actor-username myname
```

CLI 默认导入 S03 工单；S05 加 `--include-documents` 可导入 12 个文件至 10 份逻辑资料并建立真实索引任务。永久 seed_key 支持幂等过期后的重复导入，不覆盖后续人工版本。完整评价问题集仍待 S06。工单 API 的可见性、分页、幂等及增量迁移说明见 [ADR 002](adr/002-manual-issues.md)。

## S02/S03/S04 历史浏览器回归

下列是历史验收入口；S04 脚本保留 201/pending 契约，当前 head 请使用后文 S05 脚本。浏览器验收使用真实 API/Vite、真实 PostgreSQL/Redis和临时账号，独立 schema 在结束后清理。运行前关闭已有 DevPilot 前后端以释放 5103/8103，单独保留两个数据服务；不要与日常应用并行占用相同端口。

```powershell
. .\scripts\_common.ps1
$uvExe = Get-UvPath
$dockerExe = Get-DockerPath
& $dockerExe --context desktop-linux compose --project-name devpilot --profile workers up -d --wait postgres redis
& $uvExe run --project backend python scripts/verify_s02_browser.py --report var/acceptance/S02-browser-local.json
& $uvExe run --project backend python scripts/verify_s03_browser.py --report var/acceptance/S03-browser-local.json
& $uvExe run --project backend python scripts/verify_s04_browser.py --no-screenshots --report var/acceptance/S04-browser-local.json

# 显式故障测试：会短暂重启本项目 PostgreSQL，选择无其他 DevPilot 操作的时段
& $uvExe run --project backend python scripts/verify_s02_browser.py --restart-database --docker-exe $dockerExe --report var/acceptance/S02-browser-local-restart.json
```

首次机器安装若缺少浏览器，可在加载上述项目环境后执行 `& $uvExe run --project backend playwright install chromium`。报告 JSON 记录用例与清理结果，S02/S03 截图分别位于 `docs/acceptance/S02-assets/`、`S03-assets/`，日志分别位于 `var/logs/s02-browser-*.log`、`s03-browser-*.log`。S03 不重启数据库，覆盖工单创建/编辑、双窗口冲突、状态/评论/历史、组合筛选、网络恢复与权限。验证不调用模型；截图更新后应检查差异再提交。

## 资料与版本开发

入口为 `/s/{spaceId}/knowledge`，query 中的 document 为资料 UUID。owner/maintainer 可上传新资料、追加版本、下载和软删除；普通成员及 viewer 只读。上限为 20 MiB/文件、300 个 PDF 物理页和 200 份有效资料。Markdown 必须 UTF-8；不支持扫描件 OCR 和加密 PDF，文本另有 1,000,000 字符解析资源边界。

S05 上传事务保存真实原文/版本并创建 job/outbox，返回 202 与实际 job_id。Dispatcher 投递、Linux Worker 完整解析并生成本机向量，完整结果才变为 ready。新建资料的 current 为空，追加版本保留旧 current，不通过前端假进度变成 ready。源文件下载必须通过鉴权接口，不配置 uploads 静态目录。上传失败重试保留文件、业务版本与幂等键。

原文在忽略的 `var/uploads`，数据库和文件都需要保留；不能仅备份其中一项。Windows 与 Linux 通过 Compose 的 uploads 挂载复用同一原文。文件发布后的 DB 回滚孤儿由限定路径的清理器处理；手工入口默认预览，Dispatcher 每小时清理超过 24 小时且无版本引用的文件；有版本引用的软删除原文不会被清理。运行解析检查与清理时：

```powershell
. .\scripts\_common.ps1
$uvExe = Get-UvPath
& $uvExe run --project backend python scripts/inspect_document.py samples/documents/claims-v2.1.md --output var/acceptance/markdown.json --applicable-version v2.1
& $uvExe run --project backend python scripts/inspect_document.py samples/documents/incident-runbook-v2.1.pdf --output var/acceptance/pdf.json --applicable-version v2.1
& $uvExe run --project backend python scripts/cleanup_uploads.py
# 已核对 dry-run 列表后才实际删除超过 24 小时的无引用文件
& $uvExe run --project backend python scripts/cleanup_uploads.py --apply
```

JSON 的 source_spans 可从规范化原文重建每个切片。Markdown 行号和 PDF 物理页号从 1 开始，字符偏移左闭右开；PDF 偏移在各页提取文本内计算。BGE tokenizer 随代码固定；有效窗口为 510 内容 token + 2 个特殊 token，不需要为此启动付费模型。

S04 浏览器验收创建临时上传目录及独立 schema，覆盖上传/复用/新版本、字节一致下载、只读/跨空间、网络恢复、删除确认和移动焦点。默认保存截图；重复验证可用 --no-screenshots，避免改动已审查截图。`verify_s04_runtime.py` 验证容器/本机存储及解析；`verify_s04_admin.py` 需显式账号和空间，从进程变量 DEVPILOT_TEST_ACCOUNT_PASSWORD 读取密码，并会保留带“S04 自编样例”标题的 2 份资料、3 个版本，只用于明确的演示验收。

实现约束和接口详见 [ADR 003](adr/003-document-sources.md)，样本说明见 [资料 manifest](../samples/documents/README.md)，实际证据见 [验收摘要](acceptance/README.md)。

## S05 索引运行与验收

本地开发环境会启动 PostgreSQL、Redis、一次性 migrate、两个 Linux Worker 和 Dispatcher，再启动本机 API/Vite；保留它们运行才能继续处理上传。关闭入口只停止 DevPilot，保留数据卷和 `var/uploads`。全容器模式使用 `scripts/dev.cmd -Mode container`，先关闭本机前后端，避免占用 5103/8103。迁移失败不会继续启动依赖服务，排查 `docker compose logs migrate`，不要删除卷重来。

日常启动复用已构建的镜像，不强制联系镜像仓库重建。首次没有镜像时 Compose 会构建；后续修改后端任务、迁移或依赖后，应在下一次启动前显式执行 `docker compose build`，再关闭并启动项目，使 migrate/Worker/Dispatcher 使用新代码。原 `scripts/dev.cmd` 开发入口仍会构建后台镜像。不要将宿主 API 已更新误认为容器 Worker 也已更新。

默认每批 16 片段、单批 60 秒，任务每 10 秒心跳；Dispatcher 每 30 秒扫描超过 60 秒失联且已无执行锁的任务，最多自动恢复 3 次。失败版本在资料页重试。慢速 CPU 或暂时断连时恢复可能需要等待，不通过手工改数据库状态强行激活。容量为单空间最多 10,000 个当前有效片段，超限的新版本失败且旧 current 保留。配置说明和降级限制见 [ADR 004](adr/004-reliable-indexing.md)。

```powershell
. .\scripts\_common.ps1
$uvExe = Get-UvPath
$dockerExe = Get-DockerPath
# 显式指定账号与空间；仅在需要导入自编演示资料时运行
& $uvExe run --project backend python scripts/seed.py --space-id '<空间 UUID>' --actor-username myname --include-documents

# 以下回归占用 5103/8103；先关闭日常前后端、容器 API/Web，保留数据库和 Redis
# 构建代码对应镜像，测试使用独立 schema、Redis 容器与临时原文目录
& $dockerExe compose build
& $uvExe run --project backend python scripts/verify_s05_browser.py --docker-exe $dockerExe --no-screenshots --report var/acceptance/S05-browser-local.json
& $uvExe run --project backend python scripts/verify_s05_browser.py --docker-exe $dockerExe --container-web --no-screenshots --report var/acceptance/S05-container-local.json
```

S05 浏览器回归会停止并恢复**本次测试创建且标签匹配**的专用 Redis/索引 Worker，核对旧版保留、补投、失败重试、PDF 下载和新代次恢复；不会停止公共 DevPilot 数据库或公共 Redis。Worker 实际退出后使用提前 90 秒的扫描时钟验证恢复条件，报告明确记录这一点。结束后移除本次私有容器、schema、目录和测试前缀。测试运行真实本机 CPU Embedding，不调用付费 Chat；普通统一检查使用明确的确定性模型夹具。

版本摘要提供真实 indexed_chunks/total_chunks；解析时总量尚未知，页面不展示伪进度。管理者可展开任务诊断及重试，viewer 仍可读取版本进度。下载原文与索引状态分别鉴权，不能通过静态文件路径绕过权限。

## Git 与交接

在 DevPilot 根目录执行 Git 命令，该目录是独立仓库。已配置 UTF-8、LF 通用行尾以及 CMD/PowerShell 的 CRLF 规则，忽略虚拟环境、安装包、缓存、凭据和运行文件。空目录通过 `.gitkeep` 保存。每次可验收改动只提交相关文件，更新任务表和交接记录；不自动 push。

统一检查依赖真实 PostgreSQL/pgvector 和 Redis，可通过日常启动脚本启动，也可只启动两个基础服务。后端测试创建随机 `s01_test_<uuid>` schema 和带随机前缀的 Redis 测试键，清理只针对本次创建项，不执行 Redis FLUSH 或删除数据卷。数据库角色需要当前测试数据库的 CREATE SCHEMA 权限。后端未收集到测试或依赖不可用均使检查失败；需要离线运行时可显式使用 `pytest backend/tests -m 'not integration'`，结果不等同完整阶段验证。

CI 已配置临时 PostgreSQL/pgvector、Redis 并启用 vector 扩展，尚未上传 GitHub 执行。前端现有 API 客户端单元测试，浏览器流程由独立 S02 验收脚本覆盖；统一检查不再允许前端空测试集。关键分支覆盖率按实际报告登记，SQLAlchemy greenlet 与账号子进程均纳入统计。跨阶段 T 用例随业务实现逐步关闭。

## S06 搜索、问答与回归

日常启停沿用上文入口。登录空间后，“知识搜索”按业务版本提供向量/混合/混合重排，“问答工作台”创建私有会话并提交任务，“运行历史”查看自己的结果和来源。每题独立检索，页面约 2 秒轮询运行快照，后台/隐藏页退避，失败保留输入和幂等键。资料更新后新运行使用新 current，旧运行标出资料基线变化；删除来源后旧结果隐藏，原文下载始终鉴权。

接口为 `POST/GET /api/v1/spaces/{space_id}/conversations`、`GET/PATCH /api/v1/conversations/{id}`、`POST /api/v1/conversations/{id}/runs`（202）、`GET /api/v1/spaces/{space_id}/runs`、`GET /api/v1/runs/{id}`、`GET /api/v1/runs/{id}/evidence/{evidence_id}` 和 `POST /api/v1/spaces/{space_id}/search`。输入/输出以 docs/api/openapi.json 与生成的 TypeScript 为准，浏览器不接触模型 Key。POST 写入使用 Idempotency-Key 与现有 CSRF/session。

检索固定 RRF k=60，BM25 k1=1.5、b=0.75；查询缓存 TTL 600 秒，仅存向量/候选 ID；BM25 LRU 最多 8 项、估算内存 256 MiB。生成上下文最多 8 片/6000 token/同资料 3 片。Prompt hash、pipeline version、模型/profile 与 manifest 写入 run 快照；修改 Prompt 后旧 queued 任务会因 PIPELINE_VERSION_MISMATCH 失败，不能静默混用版本。非终态失联任务在确无运行锁后失败关闭，由用户发起新任务；S09 才接 checkpoint 恢复。

```powershell
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/verify.ps1

# 仅在另行获准真实付费验证后执行；先关闭日常前后端，保留数据库和 Redis
. .\scripts\_common.ps1
$uvExe = Get-UvPath
$dockerExe = Get-DockerPath
& $dockerExe compose build
& $uvExe run --project backend python scripts/verify_s06_browser.py --docker-exe $dockerExe --allow-paid-calls --skip-baseline --no-screenshots --report var/acceptance/S06-browser-local.json
# 定向开发集复测可去掉 --skip-baseline 并指定 --sample-ids K-D-004 K-D-028
```

模型验收通过 --allow-paid-calls 显式启动，并记录在本地累计账本。网关限制输出，在请求前保守预留，完成后按已知用量结算。日常问答由应用配置的模型端点处理。

真实浏览器脚本用隔离 schema、Linux 两 Worker/Dispatcher 和真实 CPU 模型，结束按标签清理，仅开发集可送模型。evals/run.py 只能运行开发知识题，输出增量 JSON；S06-baseline.json 保存首次 40 题，不覆盖，S06-targeted.json 单列 v2 两题修复验证。14 个源文件/12 逻辑资料与 80 题全部 hash 冻结；保留集与未来任务未运行模型。独立人工语义评价仍需填写，不能将机器引用存在检查当作语义评分。

## S07 单 Agent 与图持久化

问答工作台选择“单 Agent 分析”，填写明确业务版本和任务，例如“根据v2.1规范和历史工单分析重复领取，并拟定修复草稿”。模型选择真实工具，页面显示计划、观察、分析和候选；点击“本次取得的证据”可核对部分失败已有来源。刷新历史后空白表单恢复该运行的模式；编辑中的问题保持草稿。候选不自动创建工单，S08 再开放审阅批准提交。

启动与关闭见[每日启动与关闭](#每日启动与关闭)。修改任务、图、Prompt、迁移后显式 docker compose build，再重启，使 API 和 Worker 使用一致版本；旧 queued 快照不匹配会失败。CLI db upgrade 应用 Alembic 和官方 checkpoint setup；初始化工具 scripts/init_checkpoints.py 可单独重跑，幂等且不删除状态。API/Worker 不争抢初始化。健康检查包含 checkpoints。

公共 checkpointer 在 devpilot_checkpoints，测试 schema 各自隔离；不要手工改其内部表结构，不要删除唯一开发库来修复迁移。S07 迁移在已有 single 运行/观察/工单证据时拒绝降级。存在 checkpoint 的运行当前不重放，失败后可新建任务；该行为不等同从原任务恢复。

`scripts/verify.ps1` 运行确定性检查，使用假模型而非真实 API；S07 夹具显式无效本地 URL 和测试 Key。脚本 `scripts/verify_s07_browser.py --docker-exe <路径> --allow-paid-calls` 仅在新获准费用后执行，需5103/8103/18263空闲；先停止日常前后端，保留公共 PostgreSQL/Redis。它使用独立 schema、专用 Linux Worker/Redis/Dispatcher，真实CPU与官方模型，结束清理本次资源。复用 S07 累计账本，不能清空后绕过1元授权；保留集不执行。当前阶段请求已完成，不加入普通 CI。

`scripts/verify_s07_linebreak.py --username <账号>` 从进程变量 DEVPILOT_TEST_ACCOUNT_PASSWORD 读取密码，以浏览器响应夹具验证输入换行。仅替换浏览器看到的候选字段，标题标注夹具；不写数据库、不调用模型。与真实管理员回答截图分开记录。运行密码只在本次进程存在，结束清除变量。

预算默认配置见 agent/budget.py 和 Settings。运行限制是步骤、工具、HTTP请求、token及时间；验收网关额外执行本次1元硬限额，正常日常调用未实现生产费用硬限额。工具内部检索固定混合RRF，不隐藏重排付费调用；普通搜索/RAG重排保留。

## S08 审批、正常继续与基础 SSE

工作台的单 Agent 若产生工单草稿，会等待人工决定。确认草稿和来源，修改需先保存，修订更新后再批准；拒绝不创建，24h到期结束。空间资料发生变化时取消当前任务再重新分析。取消若晚于建单提交，会返回已完成和真实编号。

接口为 `PATCH /api/v1/approvals/{id}`（expected_revision + payload）、`POST /api/v1/approvals/{id}/decision`（expected_revision + payload_hash + approve/reject，含 Idempotency-Key）、`POST /api/v1/runs/{id}/cancel`、`GET /api/v1/runs/{id}/events?after_seq=N`。写操作仍需Session、Origin与CSRF。审批通过运行快照返回，只有所有者可见。

新图 single-agent-v3、迁移0008_approvals。更新后端/图/迁移需构建所有镜像（含migrate），重启项目后统一升级。原S07候选不可直接批准；从新任务生成审批。正常批准以同run/thread继续，批准后不再调用模型；完整失败恢复属于S09。不要手改checkpoint内部表或清空数据卷。

```powershell
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/verify.ps1

# 先关闭本项目日常前后端并保留公共PostgreSQL/Redis，确保5103/8103/18263可用
. .\scripts\_common.ps1
$uvExe = Get-UvPath
$dockerExe = Get-DockerPath
& $dockerExe compose --profile workers build
& $uvExe run --project backend python scripts/verify_s08_browser.py --docker-exe $dockerExe --allow-paid-calls

# 明确浏览器响应夹具：不调用模型、不写业务数据；密码仅通过本次进程变量传入
& $uvExe run --project backend python scripts/verify_s08_save_handoff.py --username <本机账号>
```

真实浏览器验收使用独立的 PostgreSQL schema、checkpoint、Redis、Worker、Dispatcher 和上传目录。通过本次进程环境变量传入测试账号密码，验收结束后清理本次运行资源。

SSE逐轮检查Session/运行所有者/成员；Last-Event-ID优先，终态关闭，轮询作为基础回退。基本seq补读和去重已验证；事件保留过期、全部网络恢复与故障注入继续按S09实施。

## S09 同任务恢复与事件补读

当前迁移为 `0009_run_recovery`，新单 Agent 图为 `single-agent-v4`，执行协议为 `dual-lock-v1`。旧终态及回执保持可读；S08 及更早图不跨版本继续，旧待执行任务遇到不兼容配置会明确失败。日常使用 [PowerShell 启停命令](#每日启动与关闭)。更新版本时重建镜像，再关闭并启动本项目，使迁移、API、Worker、Dispatcher 使用同一代码。

暂时故障会在确认旧执行区间结束后恢复原 run/thread，不新建运行。自动扫描和页面“恢复本次任务”合计最多3次，原步骤、工具、请求、token和活跃时间额度持续累计；资料或权限变化、版本不匹配、预算耗尽不自动恢复。同会话有其他未结束任务时不能恢复旧任务。运行快照提供 `recovery_count`、`active_seconds`、`can_retry`、`history_truncated`；显式恢复为 `POST /api/v1/runs/{id}/retry`，需 Session、Origin、CSRF 和 Idempotency-Key。

取消正在执行的任务先显示“正在取消”，等待旧协程停止；写入若已提交，则返回原成功与真实工单编号。批准建单不重新调用模型。恢复等待点时保留原审批 ID、修订、hash和期限；原有 preparing 不是可批准状态。

所有 Linux Worker/Dispatcher 必须共享 `execution-locks` 本机 named volume。执行同时持有数据库 advisory lock 和本机文件锁；只根据心跳或数据库空闲不能接管。`RECOVERY_REQUIRES_OPERATOR` 表示不能确认旧执行者退出，此时页面不开放重试。管理员确认相关旧执行进程已停止后，在共享相同卷的 Linux Dispatcher 内执行：

```powershell
. .\scripts\_common.ps1
$dockerExe = Get-DockerPath
& $dockerExe compose exec -T dispatcher /app/backend/.venv/bin/python -m devpilot.cli run recover '<原 run UUID>'
```

命令仍会重新取得双锁并验证当前权限、图版本、上下文与预算；不会绕过限制。不能在宿主 Windows 上取得另一个目录的锁便声称容器执行已经退出；不得通过删除 lock 文件解锁。此实现限定本机共享文件锁，不提供多机/网络文件系统高可用。

SSE 在同源 Cookie 下按游标补读，合法 Last-Event-ID 优先于 after_seq。序号在 run 行锁内分配；客户端去重、版本合并、1/2/5/10秒重连，重连前取完整快照，切换/卸载清理旧连接。终态运行的连续早期事件默认保留30天，Dispatcher 每小时清理；`EVENT_RETENTION_DAYS` 可设1–365。过期游标返回410/`EVENT_HISTORY_EXPIRED`，快照提示历史缺口，正式结果、消息、审批、工单及审计不随事件清理。当前为进度事件流和校验后的整体答案；供应商 token 增量显示仍待接入。

```powershell
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -File scripts/verify.ps1

# 真实模型/真实容器验证，使用5104/8104和独立Schema、Redis、Worker，不占用日常端口
. .\scripts\_common.ps1
$uvExe = Get-UvPath
$dockerExe = Get-DockerPath
& $dockerExe compose build
& $uvExe run --project backend python scripts/verify_s09_browser.py --docker-exe $dockerExe --allow-paid-calls
```

容器故障脚本直接 `os._exit(86)`，覆盖建单提交前/后退出；三类已提交 outbox 的队列丢失与批准后真实 Redis 不可用分开验证。只有本次专用 Redis 的明确队列键会被删除，结束按名称/标签清理私有资源。报告记录显式提前90秒的扫描时钟，不将其当作生产恢复耗时。`fixture-*` 截图是明确的浏览器响应夹具，只验证稀有状态呈现与幂等键交互，不证明实际网络分区。

## S10A 会话摘要与用户记忆

S10A为DP-027、S10-01/02，已由用户验收。交付时业务head为`0010_conversation_memory`，单Agent图`single-agent-v5`、固定RAG`fixed-rag-v3`；上下文协议`conversation-memory-v1`，见[ADR009](adr/009-conversation-memory.md)和[验收摘要](acceptance/README.md)。当前MCP图版本见下一节。

选择空间后从侧栏进入“我的记忆”：人工新增即确认，候选需要主动确认，可修改、拒绝和删除。所有入口按Session中的真实用户和当前空间重新鉴权；普通成员及只读成员均管理自己的偏好，归档空间只读。API为GET/POST `/api/v1/spaces/{sid}/memories`、PATCH/DELETE `.../{mid}`、POST `.../{mid}/confirm`。新增需Idempotency-Key，修改/确认及删除需expected_revision；删除用查询参数，确认用JSON。CSRF和Origin规则与原写接口相同。删除后的同幂等键重放返回不可访问，不复活记忆。

工作台“会话上下文”显示可用摘要、版本条件及来源范围；达到最近6轮/保守4000字节历史上界后，在新run准备期间摘要较早内容，保存原消息范围和生成配置。原始输入超过有界摘要预算时停止并提示清空上下文；不在后台无限压缩。摘要与偏好不构成事实证据，仍从当前授权来源检索；旧assistant全文不会自动加入后续Prompt。

POST `/api/v1/conversations/{cid}/clear-context` 接收expected_context_revision和Idempotency-Key，仅在该会话无非终态运行时允许，页面两步确认。操作保留历史消息/运行/工单，设置新消息边界并递增context_revision。确认记忆独立存在，需要排除时在记忆页删除。记忆变化递增memory_revision，摘要失效，后续上下文重建；旧执行/审批的快照修订不再有效时明确停止。

真实联调入口为`backend/.venv/Scripts/python.exe scripts/verify_s10a_browser.py --allow-paid-calls`，必须有本阶段独立付费授权。端口5105/8105/18265与日常服务隔离，使用私有schema和带前缀Redis键，结束只清理自身进程与数据。脚本直接调用生产Runner，真实CPU、模型、数据库和Redis验证分别记录，不宣称此脚本验证了Celery投递。S10A独立账本`var/acceptance/S10A-budget.json`不可清空重用，默认1元上限；普通统一检查不调用该入口。

日常运行继续使用项目原有PowerShell 7启停入口。修改代码后重建镜像并由启动器迁移，旧图历史保持可读；不要把旧checkpoint强行套入新图。S10A验证不代表正式语义质量评分、MCP完成或完整1.0交付。

## S10B 本地 stdio MCP

MCP由生产Runner自动管理，不需要独立常驻Server。当前图为single-agent-v6，工具协议stdio-mcp-v1，迁移不变。每批查询和批准写入分别建立连接，等待审批时已退出；token、签名key与活连接不进入checkpoint。运行环境必须允许固定Python子进程启动，父子及恢复服务使用同一execution-locks本机卷，不得删除锁文件。

只读连接发现search_knowledge、read_document_excerpt、search_issues、get_issue，系统写连接只发现create_approved_issue。模型参数不承载当前用户/空间，写能力签名绑定当前approval_id和payload_hash。服务端每次核验权限、来源、记忆/会话修订、代次和父PG锁。过期/越权立即拒绝，子进程或协议中断标记MCP_TRANSPORT_LOST，确认退出后按原预算和恢复次数继续。

父进程日志包含mcp_session_opened/closed及子进程PID，stderr独立保存到var/logs/mcp-<run>-<session>.log；stdout只能传JSON-RPC。日志和专用环境不向模型暴露，子进程不接收模型API key。实现见[ADR010](adr/010-scoped-stdio-mcp.md)，验证见[验收摘要](acceptance/README.md)。

```powershell
. .\scripts\_common.ps1
$uvExe = Get-UvPath
& $uvExe run --project backend pytest backend/tests/unit/test_mcp_context.py backend/tests/contract/test_mcp_contract.py -q

# Docker Desktop中的Linux专项；临时容器安装锁定的测试依赖，不调用付费模型
$dockerExe = Get-DockerPath
& $dockerExe compose build api
& $dockerExe compose run --rm --no-deps -T api uv run --project backend --frozen pytest backend/tests/unit/test_mcp_context.py backend/tests/contract/test_mcp_contract.py -q
```

专项用真实stdio、CPU向量与PostgreSQL/Redis；完整Runner闭环仅LLM使用明确脚本夹具。既有业务/故障注入测试使用独立直连适配，不能以其数量替代stdio证据。十道只读多工具题见[验收摘要](acceptance/README.md)，答案对照固定自编DemoShop原文人工核验；未执行LLM评分，不属于S11正式冻结集评价。

子进程覆盖率需单独采集。S10B使用显式DEVPILOT_MCP_COVERAGE=1的Linux测试夹具：正常用例的固定生产模块入口改为测试启动器，导入依赖后测量原server.main，再以同一真实stdio/数据库执行31项。该开关只在测试文件使用，生产环境白名单不继承coverage配置。普通入口的协议证据与采样覆盖率分别归档，不跨平台合并；Windows全套报告中的server=0%属于采集缺口，不能解读为没有执行真实Server。

## S11A 受限多 Agent

工作台显式选择“多 Agent 协作”创建agent_mode=multi运行，新增multi-agent-v1，保持single-agent-v6、fixed-rag-v3与迁移0010_conversation_memory。最多Research、Analysis各一个任务；依赖Schema拒绝环、自依赖或未知角色。独立任务模型决策并行，依赖任务等待前驱报告，结构化结果按共享锁串行预留；每个任务最多两轮工具决策、每轮最多两个只读调用。模型、工具、步骤、token与活跃时间均累计在原run，无单独追加额度。

两个任务共享本批只读stdio连接；任务角色在registry、MCP写连接和建单service处拒绝越权。子任务只引用自己读取或显式依赖传入的证据，主流程只合并成功报告。局部模型/引用/Schema失败以事件和缺口保留；权限、资料、上下文、代次、取消与全局预算错误终止整批。完成批次以checkpoint保存，未完成批次恢复可能重做只读工作；已完成批次不重跑。主流程需要工单时独立生成草稿，经原propose_issue和人工批准，恢复同run后确定性建单，不新增模型调用。实现决策见[ADR011](adr/011-bounded-multi-agent.md)。

新增专项检查（真实PostgreSQL/Redis须就绪；模型为明确脚本夹具）：

```powershell
& '.\backend\.venv\Scripts\python.exe' -m pytest backend/tests/unit/test_multi_contract.py backend/tests/integration/test_multi_agent.py backend/tests/contract/test_multi_mcp.py
```

35项专项中，unit/integration共31项验证受限委派、引用、局部失败、全局预算、取消/删除、checkpoint和审批；其中业务工具使用显式直连夹具，不能当作stdio证据。contract另4项通过生产Runner、真实stdio/CPU验证共享连接、并行/依赖/草稿及取消后的进程退出。前端multi-agent.test.ts的2项验证模式请求与幂等键、子任务状态，计入总31项。

真实模型浏览器探针`verify_s11a_browser.py`使用独立schema、上传目录、Redis命名空间和5106/8106/18266端口，按实际模型usage累计到原S11A账本。它直接调用生产Runner，真实模型、CPU、数据库和stdio均参与，不证明Celery投递。启动前检查已有账本和剩余额度，不删除或重建账本；须已有用户预算授权，并显式传入付费开关：

```powershell
& '.\backend\.venv\Scripts\python.exe' scripts/verify_s11a_browser.py --allow-paid-calls
```

脚本要求两种任务均有两个specialist.completed，分别验证独立任务重叠、依赖顺序、历史恢复multi、桌面/移动截图、浏览器批准与唯一回执、批准后新增模型调用为0，退出时仅清理本次隔离资源。真实局部失败单独归档`S11A-partial-real.json`，不替代完整成功门槛。该阶段验证、平台限制及费用见[验收摘要](acceptance/README.md)。S11B补齐下述调用/费用观测，单/多Agent公平对照和冻结集评价留待S11-04。

## S11B 调用、用量与费用观测

迁移0011_call_metering给model_calls增加可空metering，新记录保存供应商/模型/角色、价格与每次尝试，原数据不回填。ChatClient在实际HTTP尝试前后通过任务局部观察器持久化，内部重试、Agent外层重试、格式失败、取消与未结算记录分别保留；原全局预算、工具权限和图版本不变。CPU索引与查询向量明确为零供应商API费，资源成本不在估算范围。

PRICE_TABLE_PATH为空时使用包内llm/prices.v1.json；可由开发者指定本机路径或相对PROJECT_ROOT的路径。表必须包含version和entries，各项按provider、model、base_url精确匹配（/v1后缀等价），支持CNY、unit_tokens及input_uncached/input_cached/output十进制费率，basis为peak_upper_bound，并记录source_url与checked_at。内置DeepSeek Flash费率于2026-11-15从官方页面核对，按实际缓存与输出用量算峰时估算上限，不能当作实际时段账单。兼容网关需要开发者显式核实并配置其端点价格，不按模型名猜测。

每次调用开始时固定价格快照，后来改表不重算旧记录。价格无匹配、配置不可用、缺输入/输出或缓存、缓存不一致及未适配的推理用量各有unknown原因；历史未保存快照的记录仍未知。金额使用十进制字符串，API不以旧Float字段作为计费依据。存在未知记录时总费用为null，同时提供known_cost_subtotal，禁止把未提供用量当成免费。

GET /api/v1/runs/{rid}/telemetry仅限运行所有者且须仍为当前空间成员，返回本次模型/Embedding调用、逐次用量/耗时/费用、工具记录和共享索引汇总。工具内容继续检查来源可见性；来源删除时隐藏输入与结果正文。工具时间取已保存事件间隔，可能包含恢复等待；缺失结束记录不补造耗时，批准建单以真实提交回执表示。当前资料清单中可见版本的索引单列，不能重复计入每次问答；独立搜索无run归属的调用不补造归属。接口不返回Prompt、载荷哈希、密钥或连接串。

运行详情增加“查看调用与费用”页内入口，沿用原生折叠展示价格版本、缓存/推理用量、失败及重试；读取失败可刷新，切换运行会清理在途请求和旧内容，较早计量响应不能覆盖已收到的新响应。真实付费探针须先获本阶段授权，再显式执行：

```powershell
& '.\backend\.venv\Scripts\python.exe' scripts/verify_s11b_browser.py --allow-paid-calls
```

探针使用独立5107/8107/18267端口、私有Schema/上传/Redis前缀及同一个S11B累计1元账本。通过明确的临时价格配置把本机限额代理映射至已核验的官方价格，不改日常.env。生产Runner直接执行真实CPU/stdio/模型；七条明确标注的历史请求夹具只用于触发真实摘要计量，不计作七次真实运行，也不证明Celery投递。验证并行、依赖草稿、摘要/RAG重排、逐项usage与十进制费用、批准后零新增调用，以及桌面/移动展示。失败与调试请求同样计费，S11A账本不可重用。见[验收摘要](acceptance/README.md)和[ADR012](adr/012-call-metering.md)。
