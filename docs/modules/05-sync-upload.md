# 模块 05：渐进上传与同步

## 1. 目标

在不影响采集和本地基础报告的前提下，把所有已关闭原始数据分段、会话清单、必要档案和内部日志可靠上传到云端，并在断网、慢网、重复请求和进程重启后最终达到一致状态。

## 2. 职责边界

### 负责

- 持久化上传队列、优先级和重试时间；
- 网络可达性与服务器健康检查；
- 会话创建、分段上传、缺段查询和最终清单提交；
- 终端鉴权、请求签名/证书、摘要和幂等键；
- 离线时长、待传次数和字节数统计；
- 服务端确认后的本地状态更新。

### 不负责

- 修改原始分段、计算算法特征或删除未确认数据；
- 把网络错误转换为测试失败；
- 直接决定客户报告内容。

## 3. 底层架构

```mermaid
flowchart LR
    DB["SQLite UploadTask"] --> SCHED["Persistent Scheduler"]
    SCHED --> AUTH["Device Auth"]
    AUTH --> API["Upload API Client"]
    API --> RETRY["Retry / Backoff / Jitter"]
    API --> ACK["Server Acknowledgement"]
    ACK --> DB
    HEALTH["Connectivity Monitor"] --> SCHED
    LIMIT["Offline/Capacity Policy"] --> SCHED
```

上传在独立后台任务中运行，读取不可变分段。采集线程不等待 HTTP，也不共享可变文件句柄。
常规正式 `VALID` 会话在同一 SQLite 事务中提升原始分段、加密
`FormalUploadEnvelope` 并创建 `READY_FOR_NETWORK` handoff。密封分段本身不是
“立即入队上传”的承诺；无效或未完成的联调采集留存不等于正式有效会话或云端确认，
已有受阻 handoff 的回退处置见下文。

## 4. 同步协议

建议 API：

```text
POST /v1/sessions                         创建/确认会话
PUT  /v1/sessions/{id}/segments/{index}  幂等上传分段
GET  /v1/sessions/{id}/segments          查询已接收索引和摘要
POST /v1/sessions/{id}/complete          提交最终清单
GET  /v1/sessions/{id}/status            查询接收/分析/报告状态
POST /v1/telemetry/batches                批量上传日志和设备指标
```

当前 seed 写请求由 `feetforceplate-tenant` audience 的 tenant access token 推导
`tenant_id/account_id/license_id/client installation`，载荷不能自选租户；创建会话请求
必须显式携带 `client_installation_id`，服务端与认证主体及 legacy `terminal_id` 交叉校验。
`terminal_id` 仅保留 legacy terminal compatibility 审计字段。每个写请求还含
`session_id`、幂等键、模式版本和内容摘要。相同索引与摘要幂等成功，不同摘要
明确冲突，禁止静默覆盖。

## 5. 上传顺序

一次持久 handoff 的恢复严格按以下顺序执行：

1. 先查询会话 `status`；已 `INGESTED` 且仍为 `VALID` 时直接本地确认，不重建对象；
2. 幂等上传受试者元数据；
3. 幂等上传授权记录；
4. 幂等创建/确认会话（含显式 `client_installation_id`）；
5. 查询已收分段，仅上传本地清单中缺失的不可变分段；
6. 提交最终清单；
7. 再查询 `status`，仅在服务端为 `INGESTED` 且 `VALID` 后标记 `CLOUD_CONFIRMED`。

会话的 subject/consent 引用若发生身份冲突，队列必须先完成 RAY-99 受控核对：服务端匹配回执与持久 case/registration 映射必须对应原 session 和原 envelope 摘要，且注册请求必须携带针对云端 subject 的新必要 consent。成功注册后，队列使用映射后的 subject 和 consent 上传；原 envelope、原 consent 与原始分段保持不可变。缺少服务端映射、回执过期/拒绝或新 consent 不匹配时，队列保持阻断并保留本地材料。

没有预签发 grant 的历史 `VALID` 会话只可通过 RAY-513 单会话人工许可恢复。许可绑定最终 `SessionCreateRequest` 摘要、最终 manifest 摘要、final consent canonical 摘要和受控身份 reconciliation reference；身份冲突场景必须引用 RAY-99 已持久化的 reconciliation case，不能用操作员自由文本代替。该许可不证明会话采集时间，且不绕过 `allow_upload=false`。许可缺失或任一绑定不一致时不创建云端会话。R5 起许可请求的 `reason` 只接受固定代码 `LEGACY_VALID_SESSION_REVIEWED`，`evidence_reference` 只接受不透明的 `evidence/...` 相对引用；自由文本理由、受试者信息和原始证据不进入请求、授权表或审计（接口契约见 `docs/通信接口设计文档.md` §7.1.1）。

RAY-99 的 `register_recovery` 是首次云 session 创建入口之一，必须应用与普通 session 注册相同的 RAY-513 authorization。已持久的 MATCHED case/receipt 完成身份核对，但暂停后的无 grant legacy `VALID` 仍需 owner permit；grant/permit 消费与 consent、session、registration 的首次写入同一事务。active principal 保留现行恢复路径，不强制 legacy permit。所有路径继续受 `allow_upload` 约束。

基础报告快照及内部质量/运行日志是独立的低优先级业务，不改变原始会话的确认条件。
RAY-99 的 `LOCAL_BASIC_COPY` 在本地基础报告生成后进入独立的持久待传队列；仅当
会话最终确认 `INGESTED` / `VALID`，且身份核对与新必要同意完成后，才通过
`POST /v1/sessions/{id}/basic-report-copy` 上传原始 JSON 和本地渲染 PDF。
断网或响应丢失时重用同一报告 ID、版本、摘要和幂等键；服务器回执确认前保留
本地报告。云端副本的列表、详情与 PDF 导出分别使用 `/v1/reports`、
`/v1/reports/{report_id}/versions/1` 和其 `/pdf` 子路径，均受当前冻结状态约束。

服务器可在分段到达时预解码和预处理，但最终清单确认前不得发布完整报告。

## 6. 重试和断点续传

- 连接超时、429、5xx 和可恢复网络错误使用持久化退避。权威语义是 foundation `RetryPolicy`：
  第 `n` 次间隔为 `min(cap, base × 2^(n-1))`，本项目取 `base = 5 s`、`cap = 900 s`，**不叠加 jitter**，
  服务端 `Retry-After` **无条件优先**；
  `client/sync/persistent_upload.py` 已使用该公开 API，重试次数与截止时间继续持久化在应用 SQLite 中。
  依赖锁定 foundation `0.9.2`（不低于 `0.2.0`），以保留长时间断网后的上限保证（`0.1.1` 在第 45 次重试会发生时长溢出）。
- 鉴权失败由 foundation `AuthorizedTransport` 刷新一次设备凭据并以同一 correlation ID 重放，
  仍失败则进入需要支持的阻断状态；
- 4xx 业务错误不无限重试，进入隔离队列并上报告警；
- 客户端重启后从 SQLite 恢复任务，不依赖内存状态；
- 会话完成前后均可查询服务端缺段，只补传缺失或摘要不一致项；
- 大分段可进一步使用对象存储分片上传，但业务分段边界保持不变。

### 6.1 7443 联调回退：受阻记录的本地核查

**回退前**：联调运维先确认计划回退的目标、服务版本和客户端上传契约是否兼容，尤其是
接收 `INVALID`（无效）和 `INCOMPLETE`（未完成）记录的契约。通过获准的检查与既有诊断
确认影响范围，保留待传与受阻记录的基线、本地原始分段和清单。不能确认兼容时，先升级给联调运维，
不要继续切换。本节只说明本地核查；试点仅登记、不启动，不授权真实切换或上传。

**回退后**：RAY-1139 的本地判定只针对正式会话上传队列中状态为 `BLOCKED` 的
`INVALID` / `INCOMPLETE` 记录，不改变 `VALID`、普通重试、冲突或已确认记录的既有处理方式。
`BLOCKED` 不是上传成功；错误码或时间碰巧吻合也不能证明由回退引起。

| 本地提示 | 谁处理、下一步是什么 |
| --- | --- |
| 仍不兼容 | 联调运维核验目标并按获准流程恢复兼容；现场保留本地材料，不重试。 |
| 无法确认兼容性或本次受阻原因 | 交技术支持核查脱敏诊断与证据；保留本地记录，不重试。 |
| 兼容已恢复，且本次受阻原因已核实 | 核对同一事故、队列操作、会话和尝试次数的证据。对同一记录快照和当前操作人员执行既有身份与授权检查；两项都通过才提示现场操作员确认是否需要补传。缺失、失配或未通过时，交技术支持核查，不重试。 |

确认提示不执行补传，也不改变授权或标记成功。若没有获准的处置入口，保持受阻并交技术支持；
不要绕过鉴权、直接修改数据库或把任何回退提示当作重放入口。已有的普通断点续传不解除此次阻断。

技术支持可在开发工作区离线查看已有的脱敏诊断快照：
`UV_OFFLINE=1 ./dev run python -m client.sync.blocked_upload_guidance SNAPSHOT.json`
（Windows：先临时设置 `$env:UV_OFFLINE="1"`，用 `pwsh -File dev.ps1 run python -m client.sync.blocked_upload_guidance SNAPSHOT.json`，之后恢复变量）。
快照的 `record` 包含 `operation_id`、`kind`、`session_id`、`state`、`attempt_count` 和 `validity`；
`incident` 包含 `incident_id` 和 `compatibility`（`unknown`、`incompatible`、`restored`）。
只在独立核实后附加 `evidence`（`incident_id`、`operation_id`、`session_id` 和 `attempt_count`），
只使用现有检查的结果填入 `checks`（对应的完整 `record`、布尔型 `identity_matches` 和 `authorized`）；
缺少事实就省略可选字段，不要自行假定通过。不要放入原始采集、个人资料或凭据。
此诊断不采集证据，也不接触运行数据库、网络或队列；无关记录不输出提示。

## 7. 离线与容量策略

已确认默认值（针对尚未 `CLOUD_CONFIRMED` 的 handoff，而非仅当前正在上传的任务）：

- 最近成功联网不超过 24 小时；
- 非确认 handoff 会话不超过 50 次；
- 非确认 handoff 分段数据不超过 2 GiB。

任一门槛达到后禁止开始新测试，但允许：当前测试安全结束、查看既有报告、继续上传、下载已完成报告和导出诊断包。
`CLOUD_CONFIRMED` 只改变确认状态，不自动删除本地原始分段；删除仍须由操作员显式发起。

## 8. 安全

- 出站请求经由 foundation `SecureTransport` 建立 TLS 通道（默认强制校验证书、`trust_env=False` 忽略环境代理与环境 CA、每请求带 `X-Correlation-ID`），终端使用独立设备身份；
- 不在日志中记录 token、身份明文和原始载荷；
- 上传前验证本地密文摘要，服务端验证接收摘要；
- 客户端不接受服务器要求上传任意本地路径；
- 服务器时间只用于云端状态，采集时间轴保留主机单调时钟。

## 9. 设计原理

- **Store-and-forward**：上传是已持久化数据的复制，不是数据的唯一去向。
- **幂等优先**：网络请求是否收到响应不能决定数据是否已写入服务端。
- **分层状态**：测试有效、上传完成、算法完成和报告完成是不同事实。
- **自动而可控**：不要求用户手动集中上传，但离线门槛保证数据最终回收。

## 10. 测试与验收

- 随机断网、超时、重复响应、乱序和 5xx 下最终分段集合一致；
- 客户端在任意上传点重启不重复生成业务对象；
- 相同索引不同摘要被明确拒绝并告警；
- 慢网下串口采集和本地报告性能不下降；
- 三个离线门槛分别触发正确限制；
- 服务端确认前本地数据不被清理。

## Seed MVP access model

15-minute tenant access token 过期前通过 30-day idle / 180-day absolute 刷新
会话轮换。License 暂停、过期或撤销后禁止创建新会话，但
**upload and report access continue**，保证既有数据收尾。24-hour offline grace、
50 次和 2 GB 门槛只阻止新测试。公网 IP:7443 为联调环境；正式同步入口要求
**domain + public CA + 443**。
