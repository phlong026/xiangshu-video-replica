# 账号诊断 V2 R10 独立调用契约

适用于 AD-09 与 AD-10 配对。行动规则沿用已复验的 e2146。当前准备分支基于已合的 M2，正式入口由事项 105 的共享组装线配对。

## 输入

- 消费端传递当前授权的 `reportId`、`snapshotVersion`、任务、规范账号与实际发起者。版本是 M1 的报告快照号，和 `schemaVersion` 独立。共享钱包主体单独参与范围核验。
- 行动端接收同任务的已提交采集快照、同版报告、`R10SnapshotSource`、采集授权证据和 R07 阶段。快照需重算原评分，标题和发布时间须与独立留存原值相等。参考从本报告 R07 阶段与实时授权复查取得，核对规范账号/作品、原件与来源观测、已核帧及许可版本。消费端获得公开引用，进入创作前重新验证发起者、报告版本和许可。

## 输出

- `actionId` 是稳定问题键，可作为 AD-10 `actionIds`；唯一完整身份为 `(reportId, snapshotVersion, actionId)`。`priority` 是 `P0/P1/P2`；数组顺序是执行顺序，按优先级、规则确定的严重度/影响/置信/成本、最后按稳定键裁决。
- 沿用 V2 的 `problem`（R10 使用 `observed`，带本账号 `evidenceRefs`）、`possibleCause`（`inferred`，带观察依据）、`steps`、`before`、`after`、`acceptance`、`referenceEvidenceRefs`。事实依赖可复查证据。归因是待验证解释。
- 同版增量字段为 `selfChecks`、`exampleKind`（`demonstration`）、`testWindowDays`、`acceptanceMetric`（`metric/operator/target/unit/minSamples/basis/baseline`）、`creationIntent`、`referenceCoverage`（`target/actual/missingReasons`）。标题卡从触发相似度或实验的最近 5–12 条取题材标签。互动卡从 R05 同组成员取题材标签。稳定题材须有同卡过半作品支持，标签证据由 `creationIntent.topicEvidenceRefs` 给出，模板标识与版本来自 AD-08。缺少可核题材时 `topic/templateId/templateVersion` 为 `null`，`topicMissingReason` 为 `R10_TRIGGER_TOPIC_UNVERIFIED`，用通用演示。复用模板时仍需检查其适用条件和素材。
- `references` 与 `referenceEvidenceRefs` 同序。每条给出 `evidenceRef/platform/canonicalAccountId/canonicalVideoId/use/basisEvidenceRefs`，主帧用于定位，全组帧用于证实观察。各 P0 以 3 条为目标，最多取 4 条。缺少题材、相关作品不足或许可与版本复核失败分别使用 `R10_REFERENCE_TOPIC_UNVERIFIED`、`R10_RELATED_REFERENCES_INSUFFICIENT`、`R10_REFERENCE_AUTHORIZATION_UNVERIFIED`。不同问题可分别使用同一作品的不同观察。读回逐条核对平台、规范作者、作品及全组帧归属，同一次已授权快照的读帧结果按证据编号复用。
- `ruleVersion` 为 `r10-actions-v2`。模型只能从同一问题的预先核实的演示选项中选择，事实、原分、优先级、指标、引用和缺项由规则独立计算。失败、超时、空输出或有冲突时使用本地规则。可选调用方应通过既有调用网关实施时限和预算。
- `interactionAssessment.status` 为 `triggered`、`checked` 或 `unassessed`。已评估结果包含实测基线，即使比例达标而未生成卡片。缺可比组、缺已核原值、发布时间无法绑定和赞合计为零分别返回 `R10_INTERACTION_NO_COMPARABLE_GROUP`、`R10_INTERACTION_EVIDENCE_UNVERIFIED`、`R10_INTERACTION_SOURCE_UNVERIFIED`、`R10_INTERACTION_ZERO_LIKES`，并标记行动模块部分覆盖。有足量标题时仍可执行标题实验。
- 1–4 条可核标题时保留 `collect-baseline`，即使同时有节奏行动。该卡 `creationIntent.sampleHints` 的每条仅绑定一条同版本人作品证据，字段为 `platform/canonicalAccountId/canonicalVideoId/evidenceRef/topic/confidence`。按规范作品最多一条提示，若同条标题有多个可靠标签，按稳定题材键取一个，置信固定为 `low`。AD-10 可据此做有依据的少量选题。`sampleCoverage.target=5` 是可核题材作品的目标，`actual` 是已核不同作品数，固定缺项为 `R10_OWN_SAMPLE_INSUFFICIENT`，实际为零时另报 `R10_SAMPLE_TOPIC_EVIDENCE_UNAVAILABLE`。该计数供选题端判断适用范围，AD-10 独立记录 12 项目标与实数。缺少题材证据时提示为空，统计短板仍需足够可比样本。

## 稳定问题键

| `actionId` | 触发与执行对象 | 可使用的同行依据 |
| --- | --- | --- |
| `interact-hook` | R05 同组至少 5 条可比作品的公开评论合计占点赞比例低于 4%，只试验开场第一句 | 同题材 R07 开场视觉钩子，用已有画面选择可回答的问题 |
| `topic-pool` | 近 30 天取最近 5–12 条有效标题，二字片段相似度达到 40% 时只试验标题 | 同题材 R07 分段结构，用段落核对标题承诺的内容，要能核对不同位置的原帧 |
| `cadence` | 本次采样中最新可核作品距采集超过 7 天，安排发布日期和素材 | 不适用 |
| `profile` | 同次主页快照未取得可用简介，核对公开主页与信息清单 | 不适用 |
| `baseline-experiment` | 有足够标题样本且标题相似度低于 40%，按同口径执行标题实验 | 不适用 |
| `collect-baseline` | 有一些可核标题但不足以判定趋势，补充后续诊断基线 | 不适用 |

排序依优先级、严重度、影响、证据置信和执行成本，最后取问题键升序。所有排序键均来自本地规则。缺少自身数据或存在冲突时，阶段状态如实反映有效行动与缺项。

## 原值留存和历史重算

- M2 的 `snapshot` 阶段已在基础报告发布事务内私有保存原始快照。R10 从已完成且属于当前租约的检查点读取该原值，以 `capture_r10_source` 生成待发布版本的 `R10SnapshotSource`。基础证据编号须唯一绑定同次规范作品。终态事务同时保存报告投影、行动阶段及其私有原值关联。
- 服务端私有记录定义位于 `account_diagnosis_r10_source.py`。根字段为 `sourceVersion=1`、`reportId/snapshotVersion/taskId/actorId/walletOwnerId/platform/canonicalAccountId/capturedAt/works`。每条作品保存 `canonicalVideoId/evidenceRef/title/publishedAt`。标题保留所见原字符串，发布时间保留空值，时间以带时区 ISO 8601 UTC 保存至微秒。上游提供整数秒的记录维持整数秒精度。R10 保留最多 100 条绑定原始作品，比较采用原值、同采集时点和稳定排序。
- 历史标题和节奏事实的最小输入为同版私有原值、报告身份及原证据。互动另需同版 R05 `ownPerformanceProvenance`（成员、同组形式、口径、窗口）及其原始公共赞评观测；每个成员发布时间与 R10 采集原值逐条相等。两类基线都可把授权原证据与 `works` 交给 `derive_issues` 重算。基础旧评分仍使用原快照与既有评分函数核对。
- 标题基线记录 `capturedAt/metric/unit/value/sampleSize/windowDays/maturityHours/evidenceRefs`。试验登记一次，首条使用下一个常规发布档。保留原发布安排与标题以外的内容，逐条记录规范作品 ID、原标题、实际发布标题及发布时间。第 N 条试验作品发布时首次复核，此后使用每次采集的时点滚动回看近 30 天，计入起止时刻。排除超窗作品和同项目中未按试验规则发布的作品，按规范作品 ID 去重，取同一批最近 N 条已发布的试验标题。标题发布即可入样，样本齐全时使用同 N 条、同口径的二字片段平均相似度验收，并与历史基线比较百分点。测量对象为标题表达。
- 近窗不足 N 条时，验收结果和历史百分点差值留空。后续符合条件的作品按原排期和同一试验标题规则发布并加入原批，每次发布后复核。原排期持续无法凑齐时保留缺项。以 4 / 8 / 11 天循环、N 为 5 的排期为例，第 41 天的近窗只有第 18、22、30、41 天四条，第 45 天新作加入后才使用第 18、22、30、41、45 天五条。
- 标题卡的 `testWindowDays` 是从登记起到检查进度的预计天数。若同卡样本至少有 5 个不同的发布时间，且距最新发布的时长未超过样本最长相邻间隔，就用最长间隔为首条等待和后续 N−1 条各预留一次，并计入适用成熟时间，向上取整到天。标题的成熟时间为 0 小时。发布节奏待核时，登记满 30 天只检查进度。预计期末样本不足时沿用原排期，继续采集同一批。历史基线的 `windowDays=30` 仍是取样范围。
- 互动保留相同的基线字段，加 `contentForm` 和按微秒记录的 `sampleAgesUs`，在原 R05 的 30 或 90 天窗口结束时一次留存同 N 条同形式新作的公开赞评，作品满 72 小时。阈值验收使用合计比百分比，前后差值需另核对整小时作品年龄分布、同口径及完整样本。样本不齐或年龄不可比时保留已核原值，差值留空。
- 缺少旧版原值时返回 `R10_SNAPSHOT_SOURCE_UNAVAILABLE`，错配时返回 `R10_SNAPSHOT_SOURCE_CONFLICT`，少数原值未能匹配授权锚点时返回 `R10_SNAPSHOT_SOURCE_INCOMPLETE`。旧版原有报告可读，R10 增量消费保留可独立核对的简介动作并标记原值缺项。

## 配对入口

1. M2 的部分交付可在正常综合或已经核验的恢复发布处用 `account_diagnosis_r10_worker.finish_r10_partial(conn, lease=..., publication=..., error_code=..., retryable=...)` 替代该次 `finish_task`。它通过 `load_r10_capture` 在短事务锁定租约，核对已提交基础报告与采集检查点，再对现有发布材料运行 `prepare_r10`。上游未开始的阶段记为 `skipped`，已开始且未交付的阶段记为 `failed`，均沿用本次任务错误码与重试标志。已收口阶段保留原状态、已交付数量、错误码和重试标志。M2 基础快照为 1，终态快照为 2。无原值时保存显式行动缺项，继续提供已有基础及分析内容。M2 的公开同行观察尚无已准入的同行原帧授权，行动参考保持缺项。
2. 正式 R07 组合可独立调用 `load_r10_capture` 与 `prepare_r10`。后者接收实际发起者、`R10ReportVersion`、`EvidenceScope`、可信采集快照及 `own_source`。可选 `R10PeerInputs(scope, actor_id, version, frame_sources, verify_frame)` 由共享组装者从本报告的 R07 阶段构造。映射只登记已准入的同行原帧 ID 到同版来源观测 ID。回调接收原帧和来源观测公有记录，返回布尔值，须独立核验该次主体、原件/来源/许可版本及时间定位。默认不提供，封面、基准帧及未核定授权的观察均不可登记。
3. 正式发布锁需验证当前 R07 阶段、来源和授权仍匹配，登记 `delivery.action_reference_refs` 这一主帧并集，并复核所有参考的支撑帧。把 `record_r10_delivery(conn, lease=..., delivery=..., own_source=...)` 放在相同终态事务的上游阶段收口后、`finish_task(..., report=delivery.publication)` 前。行动有数据时按实数完成阶段。无数据时阶段跳过，写入本次任务的 `error_code` 和 `retryable`，并保留已准备的行动模块缺项。两个参数均可省略，默认分别为 `ACCOUNT_DIAGNOSIS_PARTIAL` 和 `False`。私有记录位于 `action_plan.checkpoint.r10`，包含存储结构版本、任务、发起者、钱包、规范账号、`plan` 和可空 `ownSource`。报告的行动字段继续使用现有公开投影。原值、检查点和私有媒体数据由服务端保留。
4. 在已鉴权的报告 GET 或 AD-10 入口，用 `read_published_r10(conn, actor_id=..., requested=..., read_reference=...)` 读回持久化计划。函数以当前任务/报告、预期版本、最终快照 ID 和公开行动投影复核私有记录。无增量、不同报告 ID 的缓存别名、跨用户及换版返回空；旧版报告仍按已有接口读取。可选 `read_reference(conn, actor_id, snapshot, evidence)` 由当前授权提供方绑定最终快照、当前发起者、原件/来源/许可版本及各支撑帧。省略回调则参考降级。撤权时返回当前可用数及缺项，历史原值和快照按原样留存。若正式 DTO 同时显示公开行动投影与 R10 增量，展示时从同一这次读回的有效行动投影取参考，以免显示历史已撤权引用。

标题验收修订沿用 R10 v2 字段、行动键和同版读回方式。AD-10 展示标题卡的 `testWindowDays` 时按预计进度检查周期解释，同时使用同版的步骤和 `acceptance`。已保存同版计划读回原有周期和验收措辞。

独立适配通过受控调用进入实际 M2 Worker、PostgreSQL 及既有 HTTP 报告和证据读回。默认常驻接线、共享报告 DTO、生成类型和 R07 正式授权由事项 105 写入。受控回归使用仓库既有的合成媒体和专用测试库。真实作品授权、可导入范围和正式配对留待验收。
