# ADR 010：绑定运行能力的本地 stdio MCP

日期：2026-10-29。状态：S10B开发自测通过，待用户验收。S10A已由用户验收，S11未开始。

沿用已锁定的mcp 1.30.0（<2）与Python业务服务，不升级SDK。标准initialize/list_tools/call_tool使用官方ClientSession与stdio transport；四个查询工具复用registry、业务service、证据和工具预算，propose_issue仍是本地草稿校验。系统建单节点独立打开写session，绑定当前approval_id/payload_hash，继续使用唯一写事务，模型工具列表不包含写能力。

Worker在每个工具批次创建短生命周期session，等待审批前已关闭；批准继续时创建新的写session。执行程序固定sys.executable，参数固定为-m devpilot.mcp.server，cwd固定项目根目录。运行身份由Worker签发15分钟HMAC-SHA256能力，通过子进程专用环境传递；密钥是每session随机值，不进入模型、checkpoint、命令行或日志。能力包含run/actor/space/job、执行与投递代次、父数据库锁PID、工具白名单及可选批准绑定。服务端每轮仍复核数据库owner、成员、状态、代次、上下文和原父执行锁。身份与call_id不作为工具参数，call_id放入客户端设置的MCP元数据。

现有ProcessLock增加子进程伴随锁：父执行开始及恢复检查时必须证明上次MCP子进程锁空闲，子进程从初始化到退出持有伴随锁。父进程失联而子进程未退出时失败关闭，不自动并行接管。业务事务内继续核验代次和批准，父进程数据库锁丢失后不授权新操作。

stdout仅为JSON-RPC，业务打印和JSON日志走stderr并脱敏。官方transport关闭stdin、等待退出并按需终止自己创建的进程；超时/断连不盲目重试写入，原业务回执仍为权威。工具协议是stdio，不开放远程HTTP/OAuth入口。

既有单Agent与故障注入确定性测试在测试夹具中使用明确的直连适配，以保持原业务断言和可注入故障位置；S10B另用真实stdio子进程验证协议、权限、结果一致性、退出与清理，并在真实CPU/数据库环境验证生产Runner默认MCP路径。不以单纯SDK依赖或mock传输声称MCP完成，不调用付费模型。

覆盖率单独测量：普通进程环境白名单不继承coverage变量。Linux专项仅在显式DEVPILOT_MCP_COVERAGE=1时换用tests/mcp_coverage_process测试启动器，依赖导入后测量同一个server.main；正常31项保留生产模块入口。Windows提前插桩会放大依赖启动开销，停止该诊断并清理自身资源；没有修改生产初始化时限或环境白名单来适应采样。不同平台覆盖率分别报告。

参考：[Python SDK v1文档](https://py.sdk.modelcontextprotocol.io/v1/)、[stdio传输规范](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports)。
