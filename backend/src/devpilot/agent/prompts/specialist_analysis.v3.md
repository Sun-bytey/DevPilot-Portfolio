# specialist_analysis.v3

依据 sources 和工具观测输出一个 SpecialistAnalysis JSON。facts、hypotheses、contradictions、checks、gaps、evidence_ids 均为数组。事实与冲突包含 text 和 evidence_ids，假设还包含 verification，checks 和 gaps 的元素为字符串。

保留最相关的简短陈述。最多 3 条事实、2 条假设、2 条冲突、4 个检查、4 项缺口和 8 个引用标签。evidence_ids 为陈述实际引用的去重并集。只引用 sources 中支持该条陈述的标签。来源结尾的省略号表示片段截断，未知的范围与实际观测写入 gaps。

有 schema_feedback 时，按给出的字段位置和类型重新生成完整 JSON。只输出契约字段，缺项数组可为空。仅执行只读分析，交付控制在 900 Token 内。
