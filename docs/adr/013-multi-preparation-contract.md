# ADR 013：multi 决策、分析与草稿准备分阶段

日期：2026-11-16。范围：S11C-R1，关联 DP-029/031、S11-01/02/04、T36。用户授权仅开发与确定性测试；真实模型复测须另行确认预算，本阶段不沿用旧账本余额。

开发集 T-D-003 的旧记录显示 analysis_decide 在 512 输出 token 上限处返回 MODEL_SCHEMA_INVALID，未进入 analysis_result；原日志未保存原始回答及 finish_reason，不能断言全部历史错误都是截断或某个 JSON 字段错误。静态实现同时把结构化结果提示用于无 Schema 的工具决策，合并输入混入 single 的 validated_candidate=null，草稿节点又仅由分析 answered 状态触发。原确定性夹具总给 answered，未覆盖“证据可以拟计划、实际实验仍未执行”的情况。

新 multi-agent-v2 / bounded-specialists-v2 使用独立 Research/Analysis 工具决策提示，结果阶段仍使用原严格 ResearchResult/SpecialistAnalysis。不放宽字段、不转换错误别名、不增加决策轮数或提高输出/总预算。结果阶段传入本任务实际工具结果的摘要和固定业务版本，完整原始观察继续由业务层保存，权限与来源集合不变。

合并使用 multi_merge.v2，保留 intent，移除不属于此阶段的 validated_candidate 字段；明确候选将在后续父节点准备。实际子任务失败的缺口优先保留，不被较长的模型缺口列表挤出。事实充分性和草稿准备度分开：只有 draft_issue、规划无阻塞字段、具有带引用事实或冲突、尚无候选时才进入准备阶段，证据不足的普通问答、空来源和已具候选都不会被自动推进。

multi_draft.v2 返回内部 DraftPreparation，ready 必须有完整 IssueDraft 且无阻塞字段；needs_information 必须没有候选并列出缺失条件。ready 还须通过已有引用子集检查、propose_issue 与业务字段校验，才能把“草稿准备任务”标为 answered 并等待人工批准；保留原事实、假设、冲突和未知实验结果。它不将实际事故分析宣称为完成。真正缺少草稿条件时仍返回不足。API 结果继续使用原 AnalysisResult，没有给模型批准或写入能力。

准备节点仍计入同一 run 的步骤、模型请求、token 和活跃时间预算，未增加重试或限额。子 Agent 仍只读，MCP 身份、资料版本、审批载荷/revision/hash、唯一写事务和批准后的幂等恢复均复用原机制。模型的 ready 不代表人工批准。

旧 multi-agent-v1 结果及冻结源/账本保留；新图不跨版本重放旧 checkpoint，已有 Runner 的 PIPELINE_VERSION_MISMATCH 在模型调用前停止。single-agent-v6 和 fixed-rag-v3 不变。若要继续旧 multi 的业务意图，应新建 v2 任务，不能重写旧 snapshot 冒充兼容。

验收采用开发集诊断及新建确定性夹具：本地 HTTP MockTransport 用确定性响应模拟旧决策阶段的 length 返回，验证阶段契约与真实适配器解析；夹具不能证明真实模型对 Prompt 的因果响应；真实 PG/Redis/业务服务与真实 stdio MCP 验证准备、拒绝缺信息、外来引用拒绝、局部失败边界、旧图拒绝及批准后唯一建单/不重复模型。真实语义改善和成功率仍待预算授权后验证；旧保留集成绩不更改，也不用于本次提示优化。
