# Langfuse 接入

安澜使用 Langfuse Python SDK 5.3.0，通过环境配置启用 Cloud 上报。当前代码和 SDK 已部署，Cloud 项目尚未申请，上报处于 disabled。

一次新会话请求生成 conversation.request。意图识别、摘要与回复等模型调用通过 ModelGateway 记录 generation，带供应商返回的输入、输出和总 Token、响应内容指纹、调用尝试标识及错误类别。模型调用和业务记录沿用原有网关与数据库账本。

context.compaction 记录自动摘要触发和降级信息，context.assembly 记录最终对话上下文的指纹、大小及裁剪原因。conversation.route 记录识别意图和确定性路由，query.resolve 和 query.target 记录候选数量与实际查询对象。复核上下文记录纳入与排除决策，原工作流 Trace 也会生成相应事件。

用户、租户、会话、任务与消息标识经过哈希处理。SDK 原生 session_id 与 user_id 用于聚合多轮请求和用户视图，父子 observation 用于串联单次请求。原始问题、模型输入及响应默认只发送指纹和字节数。

配置项如下。

```dotenv
ANLAN_LANGFUSE_ENABLED=false
LANGFUSE_BASE_URL=https://cloud.langfuse.com
LANGFUSE_PUBLIC_KEY=
LANGFUSE_SECRET_KEY=
ANLAN_LANGFUSE_CAPTURE_CONTENT=false
```

需明确设置 Base URL 和项目密钥，启用开关才能创建 SDK 客户端。Base URL 使用项目所在区域的 HTTPS 根地址。配置缺失或格式无效时，业务仍可运行，info 返回相应状态。configured 仅表示初始化完成，不能证明 Cloud 已接收数据。

本地私有模板位于 .runtime/langfuse/cloud.env，已被 Git 忽略。后续可以从该文件读取配置，备份后合并到服务器私有 /opt/anlan2/shared/app.env，再重启服务并验证 Cloud 接收。密钥及备份不能进入源码、截图或公共日志。

开启 ANLAN_LANGFUSE_CAPTURE_CONTENT 后，输入输出才会附带有大小上限的正文。发送前过滤密钥字段、已配置模型密钥、Bearer 令牌、常见密钥格式、手机号及邮箱。该规则无法识别全部业务敏感信息，开启正文采集前应按实际数据补充规则。元数据模式适合先验证调用链和任务路由。

SDK 后台批量上报。接入控制的 HTTP API 和 OTLP 发送连接使用独立配置，不读取环境代理。SDK 错误不会中断业务，适配器记录固定错误类别。进程关闭时清理客户端与连接。会话重放不新增重复请求 Trace。

核心代码见 [observability.py](../../src/anlan/infrastructure/observability.py)。测试使用真实 SDK 的内存导出器和模拟模型 HTTP，并以真实 PG 验证会话、上下文和路由接入。尚未使用实际 Cloud 项目验收，也未新增模型请求。

资料依据为 [SDK 文档](https://langfuse.com/docs/observability/sdk/overview)、[自定义观测](https://langfuse.com/docs/observability/sdk/instrumentation) 和 [脱敏文档](https://langfuse.com/docs/observability/features/masking)。
