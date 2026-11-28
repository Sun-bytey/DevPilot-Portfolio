# ADR 007：工单审批与持久化中断

日期：2026-10-26。状态：S08 已实现并自测，待用户阶段验收。

沿用既有 run/job/outbox、工单服务、PostgreSQL saver 和 run advisory lock。新增 `0008_approvals`；S07 历史运行与候选保持只读，不补造审批。新 single 图为 `single-agent-v3`，旧图快照不跨版本强行恢复。

一个 run 使用由 run_id 派生的稳定 approval_group_id。草稿规范化后持久化为 preparing，图独立等待节点只调用 interrupt；Runner 读取同 thread 的持久化 task interrupt，核对组后才发布 pending、waiting_approval 与 waiting job。审批等待不计入活跃执行时间。业务表和 checkpoint 分属不同事务，preparing 发布前故障的自动协调归 S09。

修改使用 expected_revision，旧记录 superseded、新记录 pending，同事务提交；组不变、有效期不延长。规范 JSON 按键排序、紧凑分隔符及 UTF-8 计算 SHA-256。批准只接受当前 ID、revision、hash、决定；数据库载荷是唯一建单输入。拒绝、过期、取消不建单，终态与消息、事件一致提交。

批准事务增加原 job dispatch_generation，写同事务 outbox。Worker 持原 run 锁，以同 thread_id 的 Command(resume=...) 恢复唯一等待点，确定性写节点复核当前权限、资料 revision、有效期和执行代次，不调用模型。issues.source_approval_id 唯一并关联审批；工单、首修订、审计、executed、回执、assistant 消息、稳定业务事件和运行成功同事务提交。取消与创建都锁同一 run 行，按事务提交顺序如实返回结果。

基础 SSE 使用同源 Cookie，每次补读重新检查 Session、所有者和成员；按 runs 行锁下提交的 seq 读取。Last-Event-ID 优先，终态补读后关闭，Nginx 关闭缓冲。前端保留快照轮询作为基础回退；完整历史过期策略、恢复扫描与各故障点协调在 S09 完成。

正常人工审批恢复与任意故障恢复分别验收，不以新建 run 替代恢复证据。

依据：[LangGraph Interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)、[Persistence](https://docs.langchain.com/oss/python/langgraph/persistence)，2026-10-26 查阅；具体 API 以锁定安装版本及集成测试为准。
