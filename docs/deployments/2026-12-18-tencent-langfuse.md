# 腾讯云 Langfuse 部署记录

2026-12-18，在用户指定的 115.159.157.65 上重新核查，Docker 中容器和镜像均为零，/opt/langfuse 为空，未发现已有 Compose 部署。按照用户“确实没有就部署”的授权，完成 Langfuse 4.101.0 单机部署及内部采集验证。

部署目录为 /opt/langfuse，项目为 anlan2。Web、Worker、PostgreSQL、Redis、ClickHouse 和 MinIO 均通过健康检查，Caddy 已运行。项目密钥鉴权返回 200。使用安澜现有 Python SDK 5.3.0 生成合成追踪，OTLP 接收返回 200，并通过 v2 Observations API 查到同一 Trace 的两条观测记录。未调用真实模型，未导出安澜既有业务流量。

服务器为 4 vCPU、约 4 GiB RAM，按低流量验证设置组件内存上限，并增加 2 GiB Swap。该规模低于官方推荐的单机容量，未做生产负载或高可用验收。数据使用 Docker 命名卷保存，容器设置 unless-stopped，所有实际部署镜像均固定到拉取后的仓库摘要。

初次拉取遇到 Docker Hub DNS 与连接问题，保留原 Docker 配置备份后设置腾讯云镜像加速。MinIO 使用上游 Compose 推荐的 cgr.dev 镜像。ClickHouse 启动时调整了后台线程与全局线程池配置，Web 和 Worker 明确绑定 0.0.0.0，并使用官方 wget 健康检查。公网只计划开放 Caddy 的 80/443，应用 3000 仅绑定本机，数据库及对象存储端口不直接对公网开放。

计划入口为 https://langfuse.115.159.157.65.sslip.io。该临时地址通过 sslip.io 指向用户服务器。外部客户端及 ACME 验证连接 80/443 均超时，服务器本机防火墙未阻拦这些端口，正在等待用户放行腾讯云安全组或轻量应用服务器防火墙。尚未完成公网 HTTPS 与页面访问验收，安澜上报继续关闭。

随机管理员密码、项目 Public Key 和 Secret Key 位于服务器私有 /opt/langfuse/.env。已提取到本地 .runtime/tencent-langfuse/access.private.json 和 selfhost.env，并限制私有目录访问权限。这些文件已被 Git 忽略，公共部署模板没有实际密钥。管理员账户初始化为 admin@anlan.local。原始 SSH 密码未写入部署模板或仓库。

配置见 [部署模板](../../deploy/tencent/langfuse/compose.yaml)，去敏结果见 [验证证据](evidence/2026-12-18-tencent-langfuse.json)。继续完成的步骤为放行端口、确认可信证书和公网健康、验证跨服务器 SDK 上报，再按既有发布约定启用安澜的元数据采集。

依据包括 [官方 Compose](https://github.com/langfuse/langfuse/blob/main/docker-compose.yml)、[初始化参数](https://langfuse.com/self-hosting/administration/headless-initialization) 和 [健康检查](https://langfuse.com/self-hosting/configuration/health-readiness-endpoints)。
