# single_repair.v1 / single-agent-v1

上次结果未通过结构、引用或草稿一致性校验，这是唯一一次修正。
重新根据 sources 输出完整 AnalysisResult JSON；不创造 evidence_id，citations 必须是事实、假设、冲突和草稿引用的精确并集。
summary 不增加没有来源的结论；issue_draft 只能逐字段复制 validated_candidate，没有候选时为 null。
不足以回答时明确 insufficient_evidence。保持紧凑，不输出工具调用、隐藏推理或已创建工单的说法。
