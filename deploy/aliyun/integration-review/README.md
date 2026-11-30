# Integration 7443 原始采集归档部署

当前主机的 7443 与 443 站点都指向 `127.0.0.1:8743`。新增独立服务在
`127.0.0.1:8744`，只更新 `/etc/nginx/conf.d/feetforceplate-seed.conf` 的五条代理。
443 站点继续指向 8743。路径验证覆盖 443 健康检查和生产站点文件摘要。

## 启动候选服务

1. 准备已核验且通过发布检查的 R6 Foundation 发布产物，记录提交、版本和 wheel 摘要。
   将候选版本与独立 `venv` 放在 `/opt/feetforceplate-integration-review`，
   令其 `current` 指向核验版本。
2. 保持现有 seed 环境只读。独立的 systemd 单元为 8744 进程设置
   `FEETFORCEPLATE_ARCHIVE_NONVALID_FORCE_PLATE=1`。该进程沿用现有上传加密，
   无需会话解封密钥或额外审核环境文件。先核对种子库的迁移账本与已核验产物。
   如果候选仍有待执行的迁移，暂停切换并核对迁移范围。
3. 安装独立单元，执行 `systemd-analyze verify`、`systemctl daemon-reload`
   及 `systemctl start feetforceplate-integration-review.service`。
   先在回环地址用专用联调机构验证新会话的同一清单回执、原始分段摘要、
   无效状态和正式分析未派发，再切换代理。现有 8743 服务保持运行。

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

用专用联调机构验证有效、无效和中途停止三条路径。记录同一会话 ID、清单和分段
摘要，并在终端比对原始 `255`。有效会话使用本地派生数据出报告，无效或中途停止
仍按原上传流程归档并取得回执。确认原始分段摘要在重传前后一致，并核对 443
代理文件摘要和健康状态。7443 仅接收新上传，不读取历史采集。

以上通过后，等待用户确认切换现场客户端，再继续 RAY-969 真机取证。
