# Windows 启停验证

## S05 复验（2026-10-26）

S05 迁移与 Dispatcher 已加入实际启停链路。标准 Compose 迁移成功后启动 API/Web/两个 Worker/Dispatcher；日常模式恢复为本机 API/Vite 与容器数据库/Redis/Worker/Dispatcher。实际重复启动保留受管理 PID 身份，关闭再启动保留原业务载荷和原文件，两个指定 Worker 返回 pong、Dispatcher 健康。最终状态和数据证据见 [验收摘要](acceptance/README.md)。

日常启动改为复用已有镜像，验证启动及重复启动均不强制 build；后端任务、迁移或依赖变更后须显式重建镜像再启停。外部仓库曾发生 GHCR TLS 超时，修正后已有镜像的日常启动不再依赖该次拉取。首次构建仍需相应镜像或网络。下文是 S00 历史记录。

日期：2026-10-20。范围：Windows PowerShell 7、Docker Desktop Linux/WSL 2、本机 FastAPI/Vite，以及 DevPilot 数据库和 Worker。业务模块没有新增实现。

## 入口与实现

Windows 生命周期由 [scripts/lifecycle.ps1](../scripts/lifecycle.ps1) 管理。启动、停止及前台调试命令见 [开发说明](development.md#每日启动与关闭)。

启动使用 Docker Desktop CLI 打开 Docker，并等待 Linux 引擎可访问。随后以显式 `--context desktop-linux`、`--project-name devpilot`、`--project-directory` 和 `--file` 限定操作位置，启动 PostgreSQL、Redis、agent/index Worker。两个指定 Worker 都返回 pong 后，本机前后端启动，经过 Vite 代理的 ready 接口必须返回 ready，才报告启动成功。

本机应用以后台进程运行，进程记录位于忽略的 `var/dev-processes.json`，包括 PID、启动时间、可执行文件和命令行。Windows 虚拟环境的 Python 会启动实际执行 Uvicorn 的子进程，因此父子进程均记录并在关闭时验证。应用状态仅在全部健康检查成功后标记 ready。

关闭时只终止匹配身份及项目路径的应用进程；容器操作前核对 Compose 工作目录，随后执行当前 DevPilot 项目的 stop，保留容器和命名数据卷。Docker Desktop、WSL 及其他项目不在关闭范围。启动/关闭通过项目内文件锁串行执行。

## 实际结果

| 检查 | 结果与证据 |
| --- | --- |
| Docker 未运行时启动 | 启动入口实际打开 Docker Desktop，等待引擎后继续，成功 |
| 健康检查 | 前端代理 ready=ready，PostgreSQL/Redis=ok，pgvector=0.8.1；两个目标 Worker 返回 pong |
| 后台运行 | 启动命令退出后前后端仍可访问，PID 身份记录有效 |
| 重复启动 | 复用原有受管理进程，前后端 PID 不变 |
| 正常关闭 | 实际 Uvicorn 子进程和 Vite 均停止，8103/5103 无监听，进程状态文件移除 |
| 重复关闭 | 成功，不要求应用进程记录存在 |
| 数据保留 | 创建专用测试表并写入随机标记，关闭后重新启动读取值一致，数据库卷创建信息不变；验证后删除专用测试表 |
| 失效 PID 记录 | 注入不匹配启动时间的验证进程 PID，关闭时保留该进程，验证继续成功 |
| 端口冲突 | 5103 被独立测试 HTTP 进程占用时，启动拒绝继续；该进程及响应保持不变，验证后清理测试进程 |
| Compose 工作目录冲突 | 对实际归属检查函数提供隔离的元数据样本：其他目录被拒绝，当前仓库被接受 |
| 健康检查失败清理 | 仅在验证子进程中设置错误数据库凭据，ready 返回 503，启动非零退出；本次前后端进程和状态记录均清理，端口释放 |
| PowerShell 与格式 | 所有 `.ps1` 通过 PowerShell 7 语法解析；CMD/PowerShell 文件使用 CRLF；Git diff 检查通过 |

本次没有运行中的其他项目容器，实际容器快照计数为 0；跨目录冲突采用元数据样本验证，没有启动或修改其他项目的真实容器。上述结果是环境启停证据，不计作业务功能或 T01–T42 验收。

本机原始记录在 `var/logs/lifecycle-verification.log`、`var/logs/lifecycle-failed-readiness.log`、`var/logs/lifecycle-port-guard.log`、`var/artifacts/lifecycle-results.json` 和 `var/artifacts/lifecycle-guard-results.json`，均不进入 Git。最终验证结束后，DevPilot 应用和容器已关闭，数据库卷保留；Docker/WSL 后台未关闭。

## 使用边界

启动脚本会报告端口占用。在启动相应程序的终端用 Ctrl+C 停止它后，可以重试。

关闭时若 Docker 引擎不可访问，会清理可验证的本机进程，并提示容器状态无法确认。Worker 代码或依赖修改后，需要按开发说明更新对应镜像；日常启动复用已有镜像。
