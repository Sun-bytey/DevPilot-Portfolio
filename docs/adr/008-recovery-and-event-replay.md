# ADR 008：运行恢复、执行退出证明与事件补读

日期：2026-10-29。状态：已实施，阶段验收见 S09 报告。

沿用 run/job/outbox、事务写入和官方 PostgreSQL checkpoint；不新增另一套运行系统。新图版本 single-agent-v4；恢复必须匹配当前图、Prompt、模型和预算快照，旧版本提示新建任务。

心跳超时与 PostgreSQL advisory lock 空闲不能证明旧执行进程退出。增加执行期间持有的非阻塞本机文件锁：Linux 使用 flock，Windows 使用 msvcrt；所有 Linux Worker/Dispatcher 共享同一 Docker 本机 named volume。正常结束或进程退出才释放文件描述符，数据库断连不释放。扫描先取得 PostgreSQL 锁，再取得相同运行文件锁，证明旧执行区间已结束后才能驱动同一 checkpoint；数据库锁空闲而文件锁仍占用时失败关闭为 RECOVERY_REQUIRES_OPERATOR，不自动双写。不得删除正在使用的锁文件，不适用于多机/网络文件系统部署。

新运行从初始输入开始；普通故障以原 thread、None 输入继续 checkpoint；中断只在批准后 Command(resume)，preparing 与 checkpoint 的发布缺口通过扫描协调。终态以业务表为准，不重放副作用。队列丢失依数据库 outbox 和代次重投；自动及显式恢复共用最多3次累计上限。权限、来源、非法配置、版本不匹配和预算耗尽不自动恢复。

活跃秒数跨执行累计，等待审批不计时；模型/工具/token预算保持数据库累计。取消先锁 run 阻断后续调用，旧代次不能提交；已提交写入结果优先返回。

心跳保存已观测活跃时长，正常退出保存最后一段；崩溃扫描保守预留一个心跳间隔作为未观测尾段。停机等待、队列等待和人工批准等待不累计；预留不是精确 CPU 用时。恢复不会重新获得300秒或重置模型/工具/token额度。

事件按 run 行锁分配序号。引入保留边界，过期游标返回明确错误；前端重新取快照并提示历史缺口，按run/seq去重。重连使用1/2/5/10秒退避，退出/切换/卸载清理旧连接。

本阶段 SSE 交付的是已持久化的计划、工具、审批和运行事件补读；答案继续在结构与引用校验后整体发布。原方案描述的供应商 token 增量批量落库与生成中文本尚未接入，不能把进度 SSE 称为逐 token 输出。此项作为 F07 剩余项登记，后续需单独实现与验证，不能据 S09 故障恢复通过宣布 F07 全部完成。

依据：[LangGraph 同线程恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)、[Python flock](https://docs.python.org/3/library/fcntl.html)。保证限于本机文件锁正常工作的单主机环境，无法确认旧执行区间结束时保持人工处理状态。
