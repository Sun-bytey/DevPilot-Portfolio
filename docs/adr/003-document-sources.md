# ADR 003：不可变资料原文、版本指针与解析定位

日期：2026-10-24。范围：S04 / DP-008、DP-009。

## 存储与事务

PostgreSQL 的 documents/document_versions 保存空间归属、不可变版本载荷及相对 object_key，原文使用 `UPLOAD_ROOT` 的本地文件系统。文件名仅显示和下载使用，存储位置由空间/资料/版本 UUID 生成，不接受客户端提供路径。`.md`、`.markdown` 统一保存为 source.md；PDF 为 source.pdf。API 不返回 object_key。

上传请求先复核身份及写权限，再流式写入随机 .tmp 文件并计算 SHA-256。临时文件、最终文件同处一个根目录，使用原子替换将文件发布到新建的版本目录，不覆盖旧版本。耗时文件校验与读写在线程中执行；数据库不跨整个上传过程持有行锁。正式写事务重新授权，按空间→资料加锁，分配单调递增版本号，版本、指针、审计及幂等响应一并提交。

文件系统与数据库不是一个分布式事务。发布文件后 DB 回滚允许留下孤儿文件，不允许生成半条可见版本记录。`scripts/cleanup_uploads.py` 默认 dry-run；只有显式 --apply 才删除超过 24 小时、符合服务端生成路径、没有任何 document_versions 引用的文件及临时文件。软删除版本仍保留数据库引用，因此不会被此清理器误删。文件清理与事务之间保留 24 小时宽限，不把新上传当作孤儿清理。它不作为自动周期任务运行。

## 重复输入与版本指针

POST 使用既有用户/scope/Idempotency-Key 事务幂等机制；同键不同载荷返回 409。一个资料内 SHA-256、parser_version、chunker_version、embedding_profile 和规范化 applicable_versions 全部一致时复用历史版本；新建另一个资料不会跨资料去重。版本标签去重排序，* 必须独占。改变业务版本或解析/切分/向量 profile，即使原文字节相同也生成新版本。

历史复用只返回原版本，不将它重新设为最近提交或当前检索版本。新版本递增 next_version_no，移动 requested_version_id，保留旧 current_version_id。两个指针由复合外键约束必须属于同一资料；current 指向非 ready 版本会被延迟约束触发器拒绝。版本原文、哈希和适用版本等载荷禁止 UPDATE，处理状态和错误/警告字段可更新。

S04 上传版本固定为 pending，返回 job_id=null，current_version_id 初始为 null；没有创建 job/outbox、向量或切片持久化记录。解析、定位和切分通过纯函数及检查 CLI 直接验证。上传时仅做有限的类型、结构、页数和可提取文本校验，不在 API 执行完整解析切分。PDF 校验找到首个有文本的页面即通过；后续逐页解析失败由完整解析器明确报错，不能将 pending 当作全部解析/索引已成功。S05 接通队列、完整逐页处理、错误/警告持久化、原子激活及重试。

## 输入限制与访问控制

默认单文件 20 MiB、文本 PDF 300 个物理页、空间 200 份未删除资料；本机配置可调低，不能超出需求上限。ASGI 接收层限制请求总字节为文件上限加 64 KiB multipart 开销，文件层独立检查实际文件大小；不依赖 Content-Length。Nginx 接收上限 21m，为 20 MiB 文件留出封装空间，关闭代理请求缓冲。完整文本另设 1,000,000 个字符的解析资源上限，超限明确报 TEXT_LIMIT_EXCEEDED，不截断或伪造成功；Markdown 在上传校验时检查，PDF 在完整解析时累计检查。此附加资源边界是本 ADR 的明确实现决策，文件体积合规不保证文本量一定合规。

UTF-8/UTF-8 BOM Markdown 可上传，CRLF/CR 规范化为 LF 后定位；拒绝非法编码、NUL、伪装 PDF 与空文件。PDF 使用 strict 读取，拒绝损坏、加密、超页数和无可提取文本文件；全扫描/空白返回 OCR_REQUIRED，不提供假 OCR。混合 PDF 空白页保留原物理页编号并给出 PDF_PAGE_NO_TEXT 警告，低文本量或替换字符给出 PDF_PAGE_LOW_QUALITY 警告。警告不是 OCR 或准确率证明。

owner/maintainer 上传、追加版本与软删除；member/viewer 只读。下载每次验证用户、实际空间成员关系、未删除资料及文件 SHA-256；跨空间、撤权、删除、文件缺失/篡改均不能取得原文。响应为附件，并带 no-store、nosniff 与 sandbox。删除需 expected_revision，清空两指针、所有版本 discarded、空间 corpus_revision 递增，同事务追加审计。重复删除幂等。S06 等后续阶段再完成检索缓存、历史证据与运行引用控制。

## 来源定位与模型窗口

Markdown 用 markdown-it-py AST 的 map 取得标题层次、列表、段落、代码块、语言及原文行区间。保留源切片而非只保存渲染文本。行号从 1 开始且末行包含在内；字符偏移从 0 开始、左闭右开，基于 LF 规范化原文。

PDF 用 pypdf 提取物理页文本，按空行段落拆分；页码/段落号从 1 开始，字符偏移在各页规范化提取文本内计算。该定位不是屏幕坐标、印刷页码或 OCR 字框。单页只有一个可识别段落时，仍保留完整页文本及该段落号。

切分优先按标题与物理页分组，代码块尽量独立，过长代码按行边界分割并以 continued_from 关联。source_spans 保存每个真实源区间，定位 envelope 只供粗定位；用 source_spans 的源切片以换行连接可重建 chunk.text。切片 UUID 由版本及 ordinal 确定，文本另有 SHA-256；输出包括 document/version ID、适用业务版本、标题路径、locator、token 数与解析/切分版本。

当前固定本机 BGE-small-zh-v1.5 为 512-token 窗口，因此原方案默认 600/80/900 的目标/重叠/最大值在当前 profile 下约束成 510/80/510，预留 CLS/SEP 两个 token；每片用相同 tokenizer 再编码验证。tokenizer.json 固定来自 S01 的 Qdrant 快照，SHA-256 为 48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26，随 MIT 许可入库，不携带模型权重，不需要联网或付费推理。更换 tokenizer、profile 或切分语义须变更版本标识并重建索引。

## 接口与页面

前缀均为 `/api/v1/spaces/{space_id}`。

| 方法与路径 | 行为 |
| --- | --- |
| GET /documents | 创建时间/UUID 倒序游标分页，排除软删除资料 |
| POST /documents | multipart：title、file、applicable_versions JSON 字符串；返回真实资料/版本、reused、job_id=null |
| GET /documents/{id} | 资料详情、当前/最近提交指针及最近提交版本 |
| DELETE /documents/{id}?expected_revision=N | 软删除，204 |
| GET /documents/{id}/versions | 版本号倒序游标分页 |
| POST /documents/{id}/versions | multipart 新版本；沿用既有资料标题 |
| GET /versions/{id} | 版本元信息与所属资料 |
| GET /versions/{id}/source | 鉴权并校验后下载原文件 |

页面 `/s/{space_id}/knowledge?document={document_id}` 提供目录、上传、历史、原文下载、校验信息与二次删除确认。上传失败保留文件/输入及幂等键；改变文件或规范化输入才换键。小屏选择资料后定位并聚焦详情标题，可返回目录。角色和归档状态控制操作展示，同时以服务端鉴权为准。任务重试及索引进度在 S05 实现。
