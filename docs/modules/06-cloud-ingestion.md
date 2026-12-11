# 模块 06：云端数据接收与存储

## 1. 目标

安全、幂等地接收来自大量机构终端的原始数据分段，验证完整性，保存原始数据和关系元数据，并在会话完整后触发算法任务。

## 2. 职责边界

### 负责

- 终端身份、租户上下文和请求权限校验；
- 会话、分段和最终清单 API；
- 分段摘要、大小、顺序和模式版本验证；
- 原始分段写入对象存储；
- 会话元数据和接收状态写入 PostgreSQL；
- 完整会话事件和隔离队列。

### 不负责

- 算法特征、AI 推理、报告排版；
- 修改客户端原始数据；
- 向算法运行时暴露直接身份字段。

## 3. 底层架构

```mermaid
flowchart LR
    GW["API Gateway / Device Auth"] --> SESSION["Session API"]
    SESSION --> DB["PostgreSQL"]
    GW --> SEG["Segment Upload API"]
    SEG --> VERIFY["Schema / Hash / Quota Validator"]
    VERIFY --> OBJ["S3 Compatible Object Storage"]
    VERIFY --> DB
    SESSION --> COMPLETE["Manifest Validator"]
    COMPLETE --> EVENT["SessionIngested Event"]
    EVENT --> ANALYSIS["Analysis Orchestrator"]
    VERIFY --> QUAR["Quarantine"]
```

首版可在同一 FastAPI 应用中实现模块边界，但对象存储、数据库和异步任务独立。规模增长后再按接收吞吐拆服务。

## 4. 数据模型

```text
IngestSession(session_id, tenant_id, terminal_id, subject_uuid,
              schema_version, status, expected_segments?, manifest_hash?, timestamps)
IngestSegment(session_id, segment_index, object_key, sha256,
              size_bytes, frame_count, status, received_at)
IngestManifest(session_id, segment_count, total_frames, total_bytes,
               manifest_json, verified_at)
IngestProblem(id, session_id, type, evidence_json, status)
```

对象路径只使用不可猜测内部 ID，例如：

```text
tenant/{tenant_uuid}/sessions/{session_uuid}/segments/{index}-{sha256_prefix}.ffps
```

不得包含姓名、机构档案号、病历号或联系方式。

## 5. 完整性确认

完整会话必须同时满足：

- 最终清单模式版本受支持；
- 声明的分段数量与已接收集合一致；
- 每段索引、摘要、字节数和帧数匹配；
- 会话总帧数和总字节数可重算；
- 受试者、机构和授权引用有效；
- 数据未超过配置的硬件能力和结构约束。

验证通过后原子更新为 `INGESTED` 并发布一次幂等事件。事件发布失败采用事务外盒模式或等价机制重试。

RAY-1041 / RAY-1042 的 integration 待判定足压路径将原始帧回执和质量
判定分别记录。接收原始帧后显示「待处理」。有权限的人员在检测结束确认页
提交同一会话的人工判定。数据端把原始计数 `255` 当作待修复坏点，在派生矩阵
中取同帧 3×3 邻域内正常原始点的中位数。邻点排除 `255`、已知坏点和
基线不稳定点。一处缺少正常邻点、后续压力换算失败或人工判定无效时，原始
帧持续保存，报告保持不可用。同一会话已入库、人工判定有效且数据端插值
和后续处理成功后才可生成报告。稳定的普通采集沿用现有入库路径。

自 RAY-1041 R7 起，终端基础报告不再做饱和或坏线拒绝；饱和检测属于线上报告生成环节，
由本项目另按 RAY-1115 实现，实现前线上不做该检查。

持久化 integration 使用 `python -m cloud.api.integration_review_seed`。此入口需要
支持 `0024_ffp_pending_review` 的 Foundation 版本和已经配置的接收方密钥句柄。设置
`FFP_PENDING_REVIEW_ENVIRONMENT=integration`、允许联调的机构 ID 列表
`FFP_PENDING_REVIEW_TENANTS` 和服务端密钥提供方工厂
`FFP_PENDING_REVIEW_KEY_PROVIDER`（`module:factory`）。工厂以服务身份返回密钥 ID、
公钥和解封操作。客户端通过现有受信任的 integration TLS 入口取得公钥。
人工判定同时核验采集终端和平台 OWNER 身份，并将操作者、时间、会话和清单摘要落库。
报告与原始清单关联，仍受同意记录和会话暂停限制。

## 6. 隔离与错误

- 未知模式版本：保留原始数据，进入 `SCHEMA_UNSUPPORTED`；
- 摘要冲突：拒绝覆盖，进入 `CONTENT_CONFLICT`；
- 授权引用缺失：进入隔离区，不启动算法；
- 跨租户引用：拒绝并触发安全告警；
- 对象存储成功但数据库提交失败：通过补偿扫描恢复引用；
- 数据库成功但对象缺失：会话不能完成，后台一致性任务告警。

## 7. 设计原理

- **原始数据不可变**：算法升级只生成新结果，不回写原始分段。
- **对象与元数据分离**：大数据进入对象存储，查询状态进入关系库。
- **完整后触发**：流式到达可预处理，正式算法必须基于完整清单。
- **租户上下文不可由载荷自证**：机构身份来自认证上下文，并与载荷交叉校验。

## 8. 测试与验收

- 同一分段重复上传返回相同结果；
- 摘要冲突、缺段、乱序和未知模式均进入预期状态；
- 对象存储与数据库部分失败可以恢复；
- 租户越权和伪造终端被拒绝并审计；
- `SessionIngested` 对一个会话只产生一个业务效果；
- 容量和并发测试覆盖目标机构峰值的至少两倍。

## Seed MVP access model

数据面认证来自 `feetforceplate-tenant` audience 的 tenant access token；Platform
运营使用独立 `feetforceplate-platform` audience，二者不能互换。会话中的
`terminal_id` 是 **legacy terminal compatibility** 审计身份，License 权威来自
tenant account + `license/2` + hardware binding + client installation。

种子环境使用 **private filesystem object store**：租户前缀、摘要/大小校验、
staging + fsync + atomic rename 和不可变键；接口保持可替换，规模增长后迁往
分布式对象存储。License 状态只阻止新会话；既有会话的
**upload and report access continue**。IP:7443 不是正式商业入口，后者需要
**domain + public CA + 443**。

## 新采集原始数据归档（RAY-1041、RAY-1042）

客户端上传磁盘上的原始加密分段。上传清单记录同一会话的有效性以及分段摘要，
归档和回执不改变原始计数。integration 启用原始数据归档后，标为 `INVALID` 或
`INCOMPLETE` 的足压会话可取得入库回执。此类会话不进入正式分析与报告流程。
本地诊断仍可读取保留的原始分段。此通道只接收新上传。

## 本机可控联调

RAY-969 后，通用服务端、共享契约和本机联调工具由固定的 `techflex-cloud-foundation==0.9.5` 发布源码维护。先以 `./dev setup` 缓存已校验的公开 sdist，再以 `UV_OFFLINE=1 ./dev run python scripts/foundation_release_source.py --offline --print-root` 离线取得源码根目录。下述 `scripts/` 和 `tests/` 路径均相对于该发布源码根；按其中手册及环境调用，不再运行本仓库已删除的副本。当前文档只描述联调方法，不代表远端部署、父级桌面激活或真实上传验收；这些仍需用户授权和独立证据。

RAY-428 的 Windows 本机联调使用独立 PostgreSQL、私有文件对象根和回环 TLS。
测试 tenant、账号、License、硬件绑定、证书和故障控制令牌均不进入仓库、OneDrive
或共享证据。控制面只在 `127.0.0.1` 接受有限期规则，用于验证临时 503、延迟/限速、
服务重启、完成响应丢失后重试以及确认乱序；远端 integration endpoint 不提供此能力。
验收记录仅保留队列结果、最终 `INGESTED`/`VALID` 状态、幂等事件计数和脱敏审计摘要。
操作入口为发布源码中的 `scripts/local_controlled_integration_lab.py`：在同一私有运行树上依次运行
`bootstrap`、单独进程的 `serve` 和 `exercise`。`exercise` 对一次完成请求实施
“服务端执行后丢响应”，以相同幂等键重试，并以一个延迟请求和一个后发请求验证确认
响应顺序反转；它还请求本地监督器重启并核验重启后的持久状态。私有运行树中的证书、
令牌、测试身份和密钥不得复制到证据；只复制其脱敏验收摘要与故障审计摘要。
