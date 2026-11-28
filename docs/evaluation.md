# 评价

DevPilot 对检索、引用和 Agent 执行分别记录指标。检索使用 Recall@8 和 MRR@8。引用按资料版本与行号或页码核对。任务契约覆盖审批结果、空间权限、递归委派和工单写入次数。

- [题集和来源清单](../evals/datasets/manifest.json) 记录开发集、保留集与来源哈希。
- [评价配置](../evals/configs/) 定义向量、混合、混合加重排、单 Agent 和多 Agent。
- [登记协议](../evals/protocol.py) 校验划分与来源，并冻结运行配置。
- [评测入口](../evals/experiment.py) 支持先登记槽位、再显式启动模型调用。常规回归使用确定性模型夹具。

[各批次结果](acceptance/README.md)
