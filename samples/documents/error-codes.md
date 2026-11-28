# DemoShop 错误码

本文为自建模拟资料，通用于演示版本。

- INVALID_REQUEST：请求字段不符合接口规则，需要修正输入。
- IDEMPOTENCY_CONFLICT：同一请求 key 绑定了不同载荷，需要用户确认新的逻辑操作。
- DEPENDENCY_UNAVAILABLE：暂时依赖故障，应先检查状态，再按原操作标识重试。

## 错误解释

错误码只说明该次接口返回的分类，不能单独证明数据库已经提交或尚未提交。
