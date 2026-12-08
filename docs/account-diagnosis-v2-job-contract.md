# 账号诊断 V2 任务与报告持久化

任务受理和轮询由 `app.account_diagnosis_job` 提供，路由传入已认证的
`actor_id` 和服务端确定的 `config_version`。`quote_task(conn, *, actor_id)`
返回开关、首单资格、套餐资格及现行计价。用户确认的 `max_credits` 是单次受理上限。
`submit_task(conn, *, actor_id, input_text, platform, idempotency_key, config_version,
max_credits, request_options=None)` 返回 `TaskSubmission`，包含任务和
`created`、`in_flight`、`idempotent` 或 `cached` 之一。相同键和不同内容冲突，
同一授权域的有效完整缓存可返回原任务，部分报告不作为完整缓存。

`get_task` 与 `cancel_task` 接收连接、`actor_id` 和 `task_id`。
近期受理或执行分别是 QUEUED 和 RUNNING，终态为 SUCCEEDED、PARTIAL、FAILED 和 CANCELED。
阶段依次为 snapshot、own_analysis、benchmark、reference_analysis、synthesis、
action_plan。阶段记录状态、实际处理数、已知目标数、开始及结束时间、机器错误码和可重试性。
报告标识在新任务受理时分配，第一版数据库提交后方可读。任务读取和取消沿用当前子账号功能
授权，要求原提交者和付款主体都匹配。关闭 V2 只停止新受理，已受理任务可以查询和取消。

路由调用 `get_task_report(conn, *, actor_id, report_id)` 获取已提交报告 JSON 与快照元数据。
AD-02 负责报告 DTO、证据解析及授权清单、路由、OpenAPI 和客户端。
Worker 调用 `publish_basic_report(conn, *, lease, report)` 保存基础版，调用
`finish_task(conn, *, lease, status, report=None, error_code=None, retryable=False)`
收尾。两个入口的 report 参数为内部 ReportPayload，由锁定任务提供公开报告 ID、任务 ID、
原钱包、规范账号及配置版本，再由生产器以可信采集结果校验和序列化。调用方持有外层 PostgreSQL 事务。终态先保存经验证的报告并更新公开指针，再结算或释放
财务预留，最后写入终态。任何一步失败均回滚，先前已提交报告继续可读。收费只适用于核心
阶段达标的完整交付，实际积分依受理时的计价快照和原付款账户。异形链接在上游解析后命中
缓存时，任务保留已公开 reportId，并引用同一原始不可变快照。报告接口使用当前 URL 的
reportId，证据验证使用源快照的 snapshot_id、source_task_id 和 version。

Alembic `20261208T1100_account_diagnosis_jobs` 接续
`20261205T1000_character_left_45_face_view`。该迁移增加独立的任务、阶段、请求键、
外呼收据和 JSON 快照存储。应用回退应先关闭受理、完成或取消在途任务，再回退应用版本，
保留迁移与历史财务事实。
