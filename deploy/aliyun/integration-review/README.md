# integration 7443 审核服务部署

当前主机的 7443 与 443 站点都指向 `127.0.0.1:8743`。新增独立服务在
`127.0.0.1:8744`，只更新 `/etc/nginx/conf.d/feetforceplate-seed.conf` 的五条代理。
443 站点继续指向 8743。路径验证覆盖 443 健康检查和生产站点文件摘要。

## 启动候选服务

1. 按审查通过的提交准备产品源码和依赖。候选 Linux 运行时须使用包含
   `0024_ffp_pending_review` 的 Foundation 已核验发布产物，记录两个提交、
   依赖锁和归档摘要。将版本目录和独立的 `venv` 放在
   `/opt/feetforceplate-integration-review`，令其 `current` 指向核验版本。
2. 保持现有 seed 环境只读。在仅服务用户和管理员可读的
   `/etc/feetforceplate/integration-review.env` 配置
   `FFP_PENDING_REVIEW_TENANTS`（专用联调机构 UUID 列表）和
   `FFP_PENDING_REVIEW_KEY_PROVIDER`（现有受管密钥工厂 `module:factory`）。
   工厂以服务身份访问密钥，提供公钥、密钥 ID 和解封操作。
3. 用候选 Foundation 迁移入口核对 seed 数据库安装账本并按现有备份流程取备份。
   本次预期变更为新增审核表和相应权限。如候选显示其他待迁移项，先核对已部署
   版本和迁移范围。通过既有 `python -m techflex_cloud_foundation.schema` 入口部署
   迁移。代理回滚后，保留审核表和审计记录。
4. 安装独立的 systemd 单元，执行 `systemd-analyze verify`、`systemctl daemon-reload`
   及 `systemctl start feetforceplate-integration-review.service`。
   用回环健康检查确认 8744 就绪以及审核公钥端点需要凭据。现有 8743 服务保持运行。

## 仅切换 7443

在候选版本根目录用独立 Python 运行下列命令。无参数时，只打印当前 7443
站点摘要、候选摘要和 443 站点摘要。

```sh
venv/bin/python -m cloud.api.integration_review_cutover
```

核对新后端和生产摘要后，以主机管理员身份执行。以下变量来自只读预检和已配置
的 TLS 入口，不包含私钥。

```sh
sudo venv/bin/python -m cloud.api.integration_review_cutover --apply \
  --expected-sha256 "$CURRENT_7443_SHA256" \
  --integration-origin "$INTEGRATION_7443_ORIGIN" --integration-ca "$INTEGRATION_CA" \
  --production-origin "$PRODUCTION_443_ORIGIN"
```

工具使用摘要校验避免覆盖其他修改，保留原文件的私有备份。它只替换 7443 的文件，
先运行 `nginx -t`，随后平滑重载。联调健康检查、审核路由验证或生产健康检查失败时，
自动恢复原配置。失败后核对退出信息和两个入口的健康状态。

需要在功能验收阶段手动回滚时，以当前 7443 站点的候选摘要作前置条件。

```sh
sudo venv/bin/python -m cloud.api.integration_review_cutover \
  --rollback "$ORIGINAL_7443_SHA256" --expected-sha256 "$CANDIDATE_7443_SHA256" \
  --integration-origin "$INTEGRATION_7443_ORIGIN" --integration-ca "$INTEGRATION_CA" \
  --production-origin "$PRODUCTION_443_ORIGIN"
```

## 线上核验和现场切换

用专用联调机构和固定的合成四阶段会话，记录会话 ID、清单摘要、各段摘要及原始
`255` 的位置或计数。重传核对摘要一致。收到同一会话回执后核对确认页显示
「待处理」，并确认账户未提供审核凭据时无法生成报告。由有权限的用户判定有效，
核对操作者及判定时间，以及插值和基础报告都属于同一会话。再用独立失败对照会话
核对无效或缺少正常邻点时报告不可用。

以上通过后，等待用户确认切换现场客户端，再继续 RAY-969 真机取证。
