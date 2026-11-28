# ADR 004：可靠资料索引与原子激活

日期：2026-10-26。状态：S05 已实施。承接 ADR 003，不修改原详细需求副本。

## 事务与消息边界

上传接口返回 HTTP 202；版本、`document_index` job、首代 outbox、审计及幂等响应在同一数据库事务提交。响应包含实际 job_id。重复上传复用同一版本及任务，读取时可能已经 ready；HTTP 202 表示此提交接口接收了动作，不承诺后台尚未完成。S04 的 201/job_id=null 是历史接口行为。

Dispatcher 用 `FOR UPDATE SKIP LOCKED` 领取最多 20 条待投记录，先提交 30 秒领取租约，再发送消息。消息仅含 job_id 与 dispatch_generation。Redis 不可用时保留 outbox，按 2–30 秒退避；发送成功才落 published_at。发送成功但确认事务失败可以重复投递，由 Worker 的任务锁和代次校验去重，不宣称消息 exactly-once。

Dispatcher 每 2 秒循环，30 秒扫描一次失联任务，每小时清理超过 24 小时且无任何版本引用的原文孤儿。健康文件仅在成功迭代后更新，15 秒过期。清理遵循服务端生成路径和引用保护，软删除资料的原文继续保留。

## 执行所有权与恢复

Linux Celery index 队列执行资料索引，agent 队列保留给后续 Agent。每个 job 使用稳定的 64 位键获取 PostgreSQL session advisory lock，独立连接持有至执行结束。短业务事务统一按空间→资料→job 加锁；不在数据库事务内等待解析或模型。

dispatch_generation 标识投递代次，execution_generation 标识实际领取次数。每次提交进度、失败或激活均重新检查两代次、running 状态和资料未删除。执行期间默认每 10 秒心跳，批次前后和激活前检查连接仍有效且锁仍持有；连接丢失不得通过重连继续激活。

恢复器只扫描 dispatched/running 的过期记录，默认 60 秒阈值；获得同一 advisory lock 后再次核对状态和时间，仍有实际执行者持锁时不重投。恢复增加 dispatch_generation、写新 outbox、重置进度，从原文重新构建，避免部分片段重复。默认最多自动恢复 3 次，之后失败并提供人工重试。人工重试仅允许失败版本，保持版本 UUID，不改 requested 指针；接口幂等。

网络分区时，尚未被数据库判定断开的旧连接可能继续占有锁。恢复器宁可等待锁释放，也不创建第二个有效执行者。这里实现的是索引任务恢复，不是 S09 的 Agent checkpoint、批准恢复或 SSE 恢复。

## 向量、来源与激活

继续使用 S01 固定的本机 CPU `BAAI/bge-small-zh-v1.5`、512 维和既有 profile/权重校验。向量列显式使用 `public.VECTOR(512)`，隔离 schema 的 search_path 无需包含 public 业务表。Alembic 比较器能识别向量维度漂移；不能将 256 维识别成合格的 512 维。

Worker 重新校验原文 SHA、完整逐页解析、警告与 parser/chunker/profile。有效内容窗口为 510 token。每片段持久化规范化文本、SHA、标题路径、source_spans、locator、适用业务版本及向量；`tokens_json` 预留给 S06 分词，当前为空。没有文本、扫描/损坏/加密/超限 PDF、丢失原文和配置不一致都失败，不能激活空索引。

默认每批 16 片段、单批超时 60 秒；批次返回数量、维度、有限数及 profile 都须正确。每次实际调用先持久化 model_calls，再记录结果、耗时、用量和费用。CPU 成功调用费用为 0，供应商未提供的 token 用量保持 null；中断调用费用未知也保持 null。记录请求哈希，不保存密钥或完整请求日志。

激活事务校验片段数量与已完成数、空间 profile 以及有效片段容量。**单空间最多 10,000 个当前有效片段**；单版本早期检查不能代替空间激活时的总量检查。当前资料被替换时从容量统计排除它的旧 current，其他资料仍计入。历史 ready 片段保留，不代表会被当前检索使用。

只有仍为 requested_version 的完整版本才能改变 current、递增 corpus_revision 并写激活审计，以上与 ready/job succeeded 同事务提交。旧任务可以成为历史 ready，却不能回退 current。失败始终保留旧 current。软删除清空指针、使版本 discarded、取消非终态 job 并增加代次；迟到模型结果不能重新激活。

## 迁移与运行

`0005_reliable_indexing` 新增 jobs、job_outbox、chunks、model_calls 和种子资料唯一索引，为未删除资料的 pending/parsing/embedding 版本补建 job/outbox。原账号、空间、工单和源文件保持原载荷。迁移定义为冻结 DDL，不从未来应用模型动态生成。

Compose 的 migrate 是一次性入口，API、两个 Worker、Dispatcher 都等待它成功；Web 等待 API ready。API 自身不再并发执行升级。独立 Worker/Dispatcher 必须调用 load_models 注册全部 ORM 表，避免仅在测试进程中因其他模块恰好导入而通过。

日常启动复用现有镜像。首次缺失镜像时由 Compose 构建。后端任务、迁移或依赖变更后，重建镜像并重启，再验证容器中的新代码。

已有 chunks 时降级会拒绝，防止误删实际向量。日常关闭保留卷和原文；需要历史回退应使用协调备份，不删除数据卷。当前镜像以 root 运行，非 root 生产加固与独立 Linux 备份恢复仍归 S12。

## 接口、页面与样本

版本摘要向所有有读取权限的成员提供 job_id、total_chunks、indexed_chunks。`GET /spaces/{space}/jobs/{job}` 仅 owner/maintainer 可读任务诊断；`POST .../versions/{version}/retry-index` 同样要求管理权限、空间可写且版本 failed。错误空间、删除资料和撤权后均拒绝访问。

资料页只在存在处理中记录时每 2 秒刷新已加载对象，失败后 5 秒退避；页面隐藏、表单提交或卸载时停止对应请求。保留分页及用户文件草稿，403/404 重新检查可见性。进度来自真实已入库片段，不估算解析百分比；网络错误保留当前内容并提供手动刷新，恢复后清除错误。

`scripts/seed.py --include-documents` 通过持久 seed_key 将 12 个源文件导入 10 份逻辑资料，领取规范按 v1→v2→v2.1 导入。即使幂等记录过期，重新运行也复用版本和 job，不覆盖后续人工版本。它是自编资料导入，不是完成 DP-016 的评价问题集或模型效果评价。

验证入口及实际结果见 [验收摘要](../acceptance/README.md)。
