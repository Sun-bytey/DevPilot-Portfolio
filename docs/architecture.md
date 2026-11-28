# 当前架构

当前链路为浏览器 → Vue/Vite → 同源FastAPI → PostgreSQL/pgvector、Redis与outbox/Dispatcher → Linux Celery Worker。资料索引、固定RAG、单Agent、批准写入、运行恢复及会话记忆的验证结果见[验收摘要](acceptance/README.md)。

S10B中单Agent的查询批次通过官方stdio ClientSession启动固定MCP子进程，子进程复用业务service与数据库权限；系统写session单独绑定人工批准及载荷hash。checkpoint仅存序列化状态，不保存MCP session、密钥或活连接。原PG与本机文件锁增加子进程伴随锁，恢复前必须确认旧子进程退出。见[ADR010](adr/010-scoped-stdio-mcp.md)。

传输层调用服务层，工具与MCP复用相同权限、预算、证据和唯一建单规则。S11A的受限多Agent复用同一run与共享只读MCP连接，最多两项子任务，模型决策按独立性并行或按依赖顺序执行，全部资源计入原全局预算。子任务不具备写入和递归委派能力，主流程继续使用原人工批准链。

S11B的0011_call_metering给model_calls追加可空JSONB，按调用固定价格快照，并通过任务局部观察器记录实际HTTP尝试；历史不回填，金额为十进制字符串，缺失计费依据时保留unknown。私有telemetry接口复用当前权限和运行所有权，运行费用与共享索引分开，来源删除后隐藏工具内容。正式质量评价、独立部署及备份恢复仍在后续S11/S12范围，本机共享锁不能视为多机高可用。见[ADR012](adr/012-call-metering.md)。
