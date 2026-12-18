# 7443 回退证据的只读查询

RAY-1161 的调用入口是
`build_packaged_upload_runtime(...).blocked_upload_disposition(session_id)`。
由诊断调用方在工作线程按需读取，结果只供当前显示。展示层不应缓存结论或据此排队。
此入口不启动调度器，不刷新登录态，不读取采集帧。界面接入归 RAY-1140。

## 事实来源

1. 本地 SQLite 的 `sync_handoffs` 关联持久操作及原会话。只查询已受阻的
   INVALID、INCOMPLETE 正式上传。使用原操作 ID、租用时递增的尝试次数和
   `expected_cloud_manifest_sha256`。最后一项是原云端完成请求的规范化清单摘要，
   不可用本地文件清单摘要替换。
2. 对上述质量类型，原有 7443 完成请求携带 `X-Upload-Operation-ID`、
   `X-Upload-Attempt-Count`，保留 `X-Content-SHA256`、幂等键和原请求正文。
   这些标识只用于关联。拒绝原因必须由服务端在实际处理该请求时核实。
3. 复用当前机构会话、终端及受信 HTTPS 通道，对同一 7443 目标调用
   `GET /v1/sessions/{session_id}/rollback-evidence`，查询参数为
   `operation_id`、`attempt_count`、`manifest_sha256`。RAY-1162 上游负责核对
   事件、当前兼容性、同一拒绝记录及当前主体对该记录的授权。
4. 客户端核验目标、操作、尝试、会话和摘要，要求身份、授权、因果核验均通过，
   UTC 服务时间与本机相差不超过一分钟，证明有效期不超过一分钟且仍有效。
   返回时重新核对本地快照及登录态。仅当前已恢复且核验完整时，
   RAY-1139 的原判定才可提示现场操作员确认补传。

## 缺证与验证

旧服务未记录逐次拒绝、旧客户端未携带关联头、接口不可用、身份变化、
无权限、时间过期或响应不一致均保留无法确认。不得从通用错误码、在线状态或
时间重合倒推原因。读取不改变队列、原始帧、会话、授权或云端状态。

离线回归见 `client/tests/test_p3_persistent_upload.py` 的
`test_original_completion_carries_only_the_leased_attempt` 以及
`client/tests/test_blocked_upload_disposition.py` 的
`test_packaged_evidence_reads_are_bound_and_side_effect_free`。
前者核对原请求与落盘关联，后者对真实本地队列和模拟服务应答重复读取。
这些测试不代表 7443 已部署证据服务。
