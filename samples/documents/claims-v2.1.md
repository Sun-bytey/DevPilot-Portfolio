# DemoShop v2.1 领取接口

适用业务版本：v2.1。本文为自建模拟规范。

## 幂等载荷

服务端将 X-Request-Key 与规范化请求体哈希绑定，保留 24 小时。
同 key 同载荷返回原领取回执；同 key 不同载荷返回 IDEMPOTENCY_CONFLICT。

```http
POST /v2.1/claims
X-Request-Key: demo-operation-001
Content-Type: application/json

{"activity_id":"demo-a","user_id":"demo-user"}
```

## 响应丢失

数据库已经提交而响应丢失时，使用原 key 重试。不得自动换 key 创建新的逻辑操作。
