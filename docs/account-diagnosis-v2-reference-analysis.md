# 账号诊断 V2 同行作品拆解契约

`server/app/account_diagnosis_content.py` 提供 AD-07 单作品和成组入口。输入是当前任务的 AD-04 `BenchmarkDiscovery` 和 AD-06 授权原件。标准作品身份由平台、作者账号、作品 ID 组成。候选必须能在同一采集快照找到 `primary_ref`。禁用外搜时只有授权库的实际候选进入筛选。库中只有昵称的作品保留来源缺口。

```python
result = analyze_reference_works(
    discovery,
    scope=evidence_scope,
    actor_id=lease.actor_id,
    storage=storage,
    media_by_work=authorized_references,
    formats=verified_peer_formats,
    model=media_model,
    transcribe=asr,
    authorize_media=authorize_current_asset,
    authorize_call=authorize_current_call,
    validate_source_receipt=verify_current_source_receipt,
    analysis_attempt_limit=approved_attempt_limit,
)
```

`scope.owner_id` 对应 M1 账务主体。`actor_id` 对应 AD-04 实际发起者。调用方从已鉴权租约取两者。`ReferenceMedia.analysis_allowed` 默认为 `False`，明确禁止时直接跳过媒体分析。`ReferenceMedia.authorization_id` 由采集端传入私有授权记录标识。生产按实际发起者查询当次授权并通过 `authorize_media(AuthorizedMedia) -> bool` 回查。旧本地调用可直接传当次已授权映射。私有库作品仅执行获准的本地媒体取证，模型与 ASR 跳过。授权素材不可读、来源错绑或冲突无法消解时，保留已核实的来源、媒体记录与缺项。

成组入口按候选顺序补位到六条。`analysis_attempt_limit` 默认六，较高额度由任务授权提供并受候选上限约束。未获取授权的候选占零次。已经执行的媒体分析、模型、复核及 ASR 回调按实际次数记录在 `result.spend`，失败尝试也消耗已批额度。各次供应商计费及金额仍由共享 Worker 与调用网关按真实收据记账。达到预算或候选用尽时，`phase` 报有效作品实数，`provenance_checkpoint` 保留逐候选拒绝与消耗。健康候补填足目标时，未采用候选的失败留在检查点。

`authorize_media(AuthorizedMedia) -> bool` 从实际发起者的当前许可回查。`authorize_call(ReferenceCallInput) -> bool` 仅在同次原件及所用输入完成核验后于回调前执行。`operation` 为 `asr`、`visual` 或 `review`，含 `actor_id`、原件及其版本、授权 ID/版本。视觉和每次复核另外传 `evidence`、实际 `frame_proofs`、独立封面及其版本和许可。ASR 传实际音轨摘要及秒数；旧媒体回调未提供片段 PTS，只能由权威许可确认整件原片可用于 ASR，片段限定许可应拒绝。当前发起者或具体输入失效时不给后续模型或 ASR 回调发送素材。此前已调用的尝试计数保留，共享网关以实际物理调用收据计费。

交付前再次查验入选和已采作品的当次许可、原件、已用帧、封面以及已输出的来源收据，先撤掉失效作品及所有语义、媒体、可信清单和行动引用，再按剩余批准额度补位。`provenance_checkpoint().deliveryRejections` 保留按观测 ID 记录的缺项，失效作品及其原始指标不再进入交付证据。组基准在相同收敛过程中重算。阶段内部不重放已调用的候选；恢复由共享 Worker 用新查证据、剩余额度与既有调用收据决定，权限恢复前不得补发旧请求。无剩余额度时保留实际覆盖及已发生消耗。

## R07 与行动卡装配

1. 将 `result.phase` 交给既有 `record_phase`。`result.provenance_checkpoint()` 保存每条作品缺项、源类别、帧与封面引用、`rawObservations` 的同次原始计数和 `derivedMetrics` 的实际名称、数值、口径、基准及全依赖。`comparisonRejections` 按原始观测 ID 记录基准失效原因。报告实数按可复核的带时间观察统计。
2. `result.report_fragment()` 返回当前 V2 DTO 可接收的阶段、覆盖、缺项、R07 模块及证据。原作品链接和推荐依据位于 `findings`，四类钩子通过显式标签输出，独立封面由其观察引用。帧证据的 `coveredFields` 含 `frame` 与 `opening`、`middle` 或 `closing`。结果受 AD-06 输入授权、原片哈希、实际 PTS、去重和 AD-08 断言核对约束。
3. 将问题规则明确匹配的 `WorkId` 按相关度交给 `result.action_reference_refs()`。返回每个可借鉴作品实际引用的一张截图，最多四条。同一作品去重，缺样保留实际数量。
4. `result.private_frame_bindings()` 返回按证据 ID 索引的服务端绑定。`role` 为 `frame` 或仅作基准的 `group_format`。每条包括平台、规范作者和作品、原始观测 ID、许可 ID/版本、原件版本、原件和 PNG 的内部定位、摘要、长度、采集时间及实际 PTS 和时基。对封面使用独立图片证据和独立许可，时间为空。基准和行动卡引用均不能使用封面。用 `result.private_source_bindings()` 取得来源说明证据 ID 对应的 `ReferenceSourceReceipt`，按锁内私有模型序列化。
5. 合并同报告 `result.grants()` 后调用 M1 发布事务。共同线和 AD-02 锁内绑定实际发起者、任务、报告、钱包和快照版本。任何报告完整度，含 `PARTIAL`，行动卡只接受同版的有效同行原帧。`read_verified_reference_frame(proof, *, scope, storage, authorize_media)` 供已通过同版报告校验的读回服务，重新查授权、原件和 PNG。`verify_reference_frame(original, frame, *, scope, storage, source_observation_id, authorize_media=None, authorization_id=None)` 可用于同一来源的验收。生产读回、锁内生成正式 DTO 和迁移由共享线与 AD-02 接入。原件 URI、存储键、ASR 原文和私有库标题只留服务端私域。

## 指标口径

每条原始赞、评、藏、转、播放及定义都从 AD-04 同一条观测提取，`0` 和缺项分别保留。播放仅接受 AD-04 已定义的公开平台播放口径。对标组使用 AD-05 的平台、形式、粉丝量级和发布窗口。`formats` 将 AD-04 `BenchmarkFormatEvidence` 与同一授权范围的 AD-06 独立媒体记录成对传入。组装用 `media_by_work` 提供当前获得授权的所有原件（含可能未入选的第七条），入组前读取实际原件和存储 PNG、复算原图与时间。FFprobe 读取原视频流整数 PTS 和时基，毫秒只用于唯一定位；同毫秒有歧义时剔除。比较检查在深拆写入新帧之前运行，深拆后再次核对既有证明的原件、PNG 和授权。失效成员退出基准与派生，仍保留真实原指标与缺项。

派生指标使用独立证据编号。`ReferenceMetric.basis` 标识指标口径，`baseline` 保留真实组基准。`input_refs` 包含实际参与计算的原指标观测和形式证据，包含未被选作参考但参与基准的作品。保持 `source_observations` 的原始值，用检查点持久化。跨作品组成员引用属于派生溯源，作品本身的原指标与截图维持作品级别的归属。

## 观察与来源性质

R07 用受限的可观察句式及媒体类型约束模型文本。结构和画面变化需可定位的多个帧，开头文案、口播与对应开场来源对齐。自然颜色转换句式只在开头和中段实帧的受控像素采样同时支持颜色与顺序时保留。标注的专业断言走 AD-08 `assess_claim`，R07 的帧和音频不构成独立专业证明。未标注的入住、交付、真实竣工、现场摄录及梁体判断也不能成为观察或行动依据。

`ReferenceSourceReceipt` 包含 `receipt_id`、绑定 `scope` 和规范作品作者的 `original`（含原件定位及 SHA）、`source_version`（原件版本）、`authorization_id`、`authorization_version`、`kind`。`kind` 为 `ai`、`render`、`real`、`mixed` 或 `unknown`。覆盖以明确的 `whole_asset` 或 `[start_pts,end_pts)` 与 `time_base` 表达，区间使用原生整数 PTS。`ReferenceMedia.source_receipts` 由当次可信采集提供，`validate_source_receipt(ReferenceSourceReceipt) -> bool` 由共享 Worker 按锁定租约的实际发起者回查。旧画像和作品级标签只用于路由。换片、版本失配、跨段、冲突或混合来源的说明保持待核。有据的 AI／渲染说明链接同原件收据及实际原帧；仅有这类说明的作品不进入行动引用。锁内持久化、恢复和同版 PNG 读取继续施行当前授权，原件定位及版本凭证只留私有域。
