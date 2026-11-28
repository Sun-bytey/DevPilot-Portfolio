# BGE 中文 tokenizer

tokenizer.json 来自本机已固定的 Qdrant/bge-small-zh-v1.5 快照 `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`，仅包含词表与分词配置，不包含模型权重。

SHA-256：`48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26`。

原模型 [BAAI/bge-small-zh-v1.5](https://huggingface.co/BAAI/bge-small-zh-v1.5) 标记 MIT 许可，保留 FlagEmbedding 上游 LICENSE。转换来源：[固定快照](https://huggingface.co/Qdrant/bge-small-zh-v1.5/tree/46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59)。仅用于离线、确定性的片段长度与出处映射；不执行向量推理。

统计前禁用 tokenizer 自带截断和 padding。默认片段正文最多 510 tokens，预留 CLS/SEP 两个 token，确保当前 512-token 模型窗口内可完整输入。修改分词器或切分默认值时必须更新 chunker_version 并重新索引。
