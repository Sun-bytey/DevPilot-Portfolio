# ADR 006：单 Agent 与 PostgreSQL 图持久化基础

日期：2026-10-26。状态：S07 已实现并完成开发自测，待用户验收。证据见 [验收摘要](../acceptance/README.md)。

S06 已由用户确认继续。本阶段扩展同一个创建运行 API，以 agent_mode=single 选择显式 StateGraph，保留 rag 模式。复用现有 rag_run job、agent 队列、事务 outbox、私有会话与运行锁，不另建聊天或调度系统。图依次执行结构化规划、模型原生工具决策、确定性工具节点、结构化分析与最多一次结果修正。

RunExecutionContext 由 Worker 构造，持有可信用户/空间、固定 manifest、客户端、会话工厂、运行锁与双代次。模型参数不能提供身份、空间、SQL、文件路径或批准能力。每次节点/模型/工具前后复核执行权和权限；对外结果和工具观察重新检查来源可见性。工具采用 5 项白名单：search_knowledge、read_document_excerpt、search_issues、get_issue、propose_issue。工具默认查询本次 manifest 的混合 RRF，独立 RAG/搜索仍可选重排；工具内部不隐式触发额外付费重排。

工具参数严格校验，返回统一 ok/data/error/evidence_ids/truncated。搜索摘要不是正式工单证据，get_issue 从真实服务读取具体修订后生成证据；新迁移允许 document/issue 两类证据，并用约束防止字段混杂。工单引用保留不可变修订快照，当前修订变化明确提示；资料删除/撤权则隐藏相应回答和工具正文。propose_issue 只返回经字段和来源检查的候选，最终候选须与工具最后一次成功校验的内容一致，issues 表不写入。批准、待批准对象、interrupt 和实际写入在 S08 实施。

官方 AsyncPostgresSaver 使用独立 schema：公共业务为 devpilot_checkpoints，隔离业务 schema 追加 _checkpoints，名称由已验证的 current_schema 派生。官方 setup 只由迁移入口显式初始化；运行期不自动建表。使用 run_id 作为 thread_id，JSON/MessagePack 只保存可序列化状态，不保存认证凭据、连接、客户端或运行上下文；禁用 pickle。每个图步骤同步持久化。checkpoint 不取代业务表；S07 不重放已有 checkpoint，不宣传异常退出后的继续执行。

默认决策步 8、工具 12、模型 HTTP 请求 12、累计 token 30000、单次输出 2000、工具 10 秒、模型至多 60 秒、活跃时间 300 秒。单次只读工具与瞬态模型错误最多重试一次，重试分别计入数据库共享预算。适配器在 Agent 路径关闭隐式重试；每次 HTTP 前按实际序列化请求字节和输出上限保守预留，已知用量结算、未知保持预留。预算耗尽失败关闭，保存部分证据/工具观察和明确不足，不发布完整 assistant 消息。所有配置与 Prompt hash 固定于 run 快照。

用户已授权 S07 新增真实模型费用上限 1 元，独立 S07 账本，不能复用或清空 S06 账本。普通 CI 仅使用确定性模型夹具，真实模型与浏览器演示单独归档，保留集不执行。本阶段只实现单 Agent，不实现业务上的多 Agent。

预发布联调发现整段关键词无法命中工单，以及旧观察/重复候选输出消耗过多预算，分别以有限词项回退、受限观察节选和确定性候选挂接修正。最终图升版 single-agent-v2，coordinator.v2 / single_analysis.v2 / single_repair.v2；原 Prompt 和探针保留。propose_issue 成功后直接汇总，模型只输出不含候选的 AgentAnalysis，程序附加经验证候选，避免再次模型决策或重写。测试用独立伪服务配置，普通 CI 不需要真实 Key。

参考：[官方持久化说明](https://docs.langchain.com/oss/python/langgraph/persistence)、[StateGraph API](https://reference.langchain.com/python/langgraph/graph/state/StateGraph)。以本机锁定 langgraph 1.2.15 / checkpoint-postgres 3.2.0 的实际接口及测试为准，不套用未验证版本。
