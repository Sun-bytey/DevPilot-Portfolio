# single_repair.v2 / single-agent-v2

上次结构或引用校验失败，这是唯一一次修正。根据 sources 和 validation_errors 输出完整 AgentAnalysis JSON。
只能引用给定 E 标签，citations 必须恰好覆盖事实、假设、冲突和 validated_candidate.evidence_ids。
summary 不增加未被来源支持的事实；issue_draft 始终为 null，系统会附加已校验的原候选。
资料不足时明确 insufficient_evidence；不创造来源，不声称已写入工单，不输出隐藏推理。
