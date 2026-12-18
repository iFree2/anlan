# 腾讯云 Langfuse 部署记录

2026-12-18，在用户指定的 115.159.157.65 上重新核查，Docker 中容器和镜像均为零，/opt/langfuse 为空，未发现已有 Compose 部署。按照用户“确实没有就部署”的授权，完成 Langfuse 4.101.0 单机部署及内部采集验证。

部署目录为 /opt/langfuse，项目为 anlan2。Web、Worker、PostgreSQL、Redis、ClickHouse 和 MinIO 均通过健康检查，Caddy 已运行。项目密钥鉴权返回 200。使用安澜现有 Python SDK 5.3.0 生成合成追踪，OTLP 接收返回 200，并通过 v2 Observations API 查到同一 Trace 的两条观测记录。未调用真实模型，未导出安澜既有业务流量。

服务器为 4 vCPU、约 4 GiB RAM，按低流量验证设置组件内存上限，并增加 2 GiB Swap。该规模低于官方推荐的单机容量，未做生产负载或高可用验收。数据使用 Docker 命名卷保存，容器设置 unless-stopped，所有实际部署镜像均固定到拉取后的仓库摘要。

初次拉取遇到 Docker Hub DNS 与连接问题，保留原 Docker 配置备份后设置腾讯云镜像加速。MinIO 使用上游 Compose 推荐的 cgr.dev 镜像。ClickHouse 启动时调整了后台线程与全局线程池配置，Web 和 Worker 明确绑定 0.0.0.0，并使用官方 wget 健康检查。公网只计划开放 Caddy 的 80/443，应用 3000 仅绑定本机，数据库及对象存储端口不直接对公网开放。

计划入口为 https://langfuse.115.159.157.65.sslip.io。该临时地址通过 sslip.io 指向用户服务器。外部客户端及 ACME 验证连接 80/443 均超时，服务器本机防火墙未阻拦这些端口，正在等待用户放行腾讯云安全组或轻量应用服务器防火墙。尚未完成公网 HTTPS 与页面访问验收，安澜上报继续关闭。

随机管理员密码、项目 Public Key 和 Secret Key 位于服务器私有 /opt/langfuse/.env。已提取到本地 .runtime/tencent-langfuse/access.private.json 和 selfhost.env，并限制私有目录访问权限。这些文件已被 Git 忽略，公共部署模板没有实际密钥。管理员账户初始化为 admin@anlan.local。原始 SSH 密码未写入部署模板或仓库。

配置见 [部署模板](../../deploy/tencent/langfuse/compose.yaml)，去敏结果见 [验证证据](evidence/2026-12-18-tencent-langfuse.json)。继续完成的步骤为放行端口、确认可信证书和公网健康、验证跨服务器 SDK 上报，再按既有发布约定启用安澜的元数据采集。

依据包括 [官方 Compose](https://github.com/langfuse/langfuse/blob/main/docker-compose.yml)、[初始化参数](https://langfuse.com/self-hosting/administration/headless-initialization) 和 [健康检查](https://langfuse.com/self-hosting/configuration/health-readiness-endpoints)。

公网补验已完成。控制台确认目标为上海轻量应用服务器 lhins-8o519qmk，新增 IPv4 来源 0.0.0.0/0、TCP 80/443 允许规则已显示在防火墙列表，其他规则保持。

原临时 sslip.io 域名的 ACME 验证返回连接重置及 DNSPod 拦截页响应。已将 Caddy 更新并固定为 2.11.9，申请受信任的 Let’s Encrypt IP 证书，最终入口改为 https://115.159.157.65，登录回调及媒体地址同步更新。已配置持久化证书存储和自动续期。IP 证书采用 shortlived profile，依据见 [Let’s Encrypt 官方说明](https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability)。

阿里云服务器跨主机验证得到 HTTP 308 跳转至 HTTPS、HTTPS 首页 200、健康接口 200，curl ssl_verify_result 为 0。使用 certifi 受信任根验证证书，签发者为 Let’s Encrypt YE1，SAN 为 IP Address 115.159.157.65，有效期至 2026-12-25 06:29:40 UTC。使用现有安澜适配器经公网 HTTPS 鉴权成功，发送合成追踪后，通过 v2 Observations API 查到两条同 Trace 记录。未调用真实模型，安澜既有业务上报仍关闭。

本地私有 selfhost.env 和 access.private.json 已更新为最终 HTTPS IP 地址，密钥未进入公共记录。前文关于端口阻塞的描述为初次部署时状态，以本段补验及 JSON 证据中的 public_https_verified 为准。
