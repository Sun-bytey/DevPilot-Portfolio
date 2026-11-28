# DemoShop 资料样本

本目录全部为项目自编的模拟电商资料，不包含真实公司、客户或生产故障数据。Markdown 使用 UTF-8；PDF 使用 `scripts/generate_document_samples.py` 可重复生成，正文为英文，使用内置字体。

S06 当前语料为 14 个文件、12 份逻辑资料（领取规范有 3 个历史版本）。`manifest.json` 固定每个文件的稳定 source_id、适用业务版本和 SHA-256，种子导入按此清单执行；checkout/webhook 两份资料新增用于独立主题。S04 的 12 文件说明属于历史交付时点，评价问题及冻结策略见 `../../evals/datasets/manifest.json`。

| 文件 | 建议适用业务版本 | 用途与定位锚点 |
| --- | --- | --- |
| overview.md | * | 产品范围与资料边界 |
| claims-v1.md | v1 | 早期领取规范 |
| claims-v2.md | v2 | 幂等规则演进 |
| claims-v2.1.md | v2.1 | 当前模拟规范，24 小时幂等窗口 |
| error-codes.md | * | 错误码与处理建议 |
| release-notes.md | * | 版本差异 |
| troubleshooting.md | * | 排障流程与代码块 |
| issue-template.md | * | 人工工单模板 |
| database-constraints.md | v2.1 | 唯一约束与事务 |
| conflict-client-note.md | v2.1 | 故意保留的过时客户端建议，5 分钟及更换请求键 |
| conflict-server-note.md | v2.1 | 对应服务端约束，后续用于冲突证据检索 |
| incident-runbook-v2.1.pdf | v2.1 | 2 个物理页；第 1 页 `INCIDENT-CLAIM-001`，第 2 页 `INCIDENT-CLAIM-002` 与 `INCIDENT-NETWORK-003` |
| checkout-policy-v2.1.md | v2.1 | 自编结算、支付确认与退款边界 |
| webhook-policy-v2.1.md | v2.1 | 自编通知验签、去重与回执规则 |

`README.md` 是样本说明，不算第 13 份业务资料。S04 只交付可解析资料，不宣称已有评价集、检索效果或索引。未来 DP-016 继续建立问题、golden source、冻结划分和评价协议。

同一份资料演进时，在页面“上传新版本”依次上传 claims-v1/v2/v2.1；新建另一份资料不会进行跨资料合并。冲突笔记应分别建为两份资料。解析 JSON 的 Markdown 行号为从 1 开始的原文行，PDF 页码为从 1 开始的物理页；字符区间为规范化文本的左闭右开偏移，PDF 偏移在单页内计算。
