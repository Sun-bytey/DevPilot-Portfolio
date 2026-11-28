# ADR 001：Session、空间权限与业务事务

日期：2026-10-22。状态：S02 已实现，待阶段用户验收。范围：DP-002-B、DP-005、DP-006。

## 决策与原因

采用数据库 Session 与同源 HttpOnly Cookie，原始 Session 为 32 字节随机数的 URL-safe 编码，数据库只保存 SHA-256 摘要及到期时间。这样禁用、密码重置和退出可以立即撤销会话。CSRF 从当前随机 Session 派生，数据库另存摘要；浏览器只在内存保存 CSRF，通过 `/auth/me` 恢复。登录轮换 Session，不把任何会话令牌保存到 localStorage。

写请求要求精确允许的 Origin、当前 CSRF，并拒绝 `Sec-Fetch-Site: cross-site`；登录也要求 Origin。生产配置强制 HTTPS Origin 和 Secure Cookie。SameSite=Lax 作为额外保护。默认会话有效 12 小时，登录次数以 Redis Lua 原子累计账号和实际连接 IP 两个维度；Redis 不可用时拒绝登录并返回可重试错误。当前部署没有受信代理配置，不读取客户端提供的转发 IP。

Argon2id 处理密码，旧参数散列在成功登录时升级。散列计算放在线程并限制单个 API 实例并发数，不在持有用户行锁时等待计算。登录写事务锁定并重读用户，确认账号仍启用且密码散列未变化，避免计算期间禁用或重置后签发新会话。账号运维由本机 CLI 执行，密码使用 getpass 或指定环境变量，不接收明文密码参数。

`ActorContext` 只包含服务端构造的 user_id、space_id、role、acl_revision。路由负责认证和请求校验，service 在数据库事务内再次读取当前账号和成员；写操作锁定空间行，再改成员。模型输入和客户端角色字段都不能作为当前身份。不可见对象返回 404，可见但权限不足返回 403。新增工单、运行、工具、SSE、MCP 时复用这一边界并补齐资源级断言。

空间的 owner 由部分唯一索引限制最多一个，再由提交时执行的延迟约束触发器检查恰有一个且匹配 `spaces.owner_id`。这允许同事务先降低旧 owner、flush，再提升新 owner；对外从不提交无 owner 状态。成员主键不允许直接移动，移除和新增是明确的业务操作。审计记录在数据库层禁止 UPDATE/DELETE。

所有创建/动作 POST 以用户、语义 scope、Idempotency-Key 唯一登记，载荷规范化后散列；事务 advisory lock 串行化同 key。记录、业务写入、审计在同一事务提交，任一步失败全部回滚。同 key/同载荷回放响应，同 key/不同载荷返回 409；记录 7 天到期后可重新使用 key。回放前仍要求当前身份和资源可见性；转移成功后的响应回放不重复执行所有权变化。PATCH/DELETE 则使用 expected_revision 防止覆盖并发更新。

## 迁移与运行约束

`0001_accounts_spaces` 建立真实模型与 owner 约束；`0002_identity_integrity` 增加不可移动成员身份和追加审计保护。第二批约束以增量迁移实现，测试证明 0001 的已有业务数据在升级后保留。应用 ready 必须校验迁移 head，启动脚本及容器 API 在监听前执行升级。

Dockerfile 先安装锁定依赖，再复制业务源码；uv 下载使用 BuildKit 缓存。修改源码时不必重复下载全部依赖，修改锁文件后重新解析对应层。生产镜像不安装 Playwright 等 dev 依赖。

归档当前使设置、成员等已实现写入口只读。S02 尚无 run 模型，因此原方案“归档前结束非终态运行”的检查在运行模块出现时补齐。完整 T02/T03 的后续资源隔离、独立 Linux 部署和远程 CI 不在本次通过范围。

## 验证与依据

验证以真实 PostgreSQL/Redis 集成、CLI 子进程、并发所有权转移、数据库绕过写入约束和真实浏览器流程为准，详见 [验收摘要](../acceptance/README.md)。

参考：[OWASP Session Management](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)、[OWASP CSRF Prevention](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)、[argon2-cffi API](https://argon2-cffi.readthedocs.io/en/stable/api.html)。这些资料支持机制选择，不能替代当前实现的测试证据。
