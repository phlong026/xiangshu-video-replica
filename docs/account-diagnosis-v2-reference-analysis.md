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
)
```

`scope.owner_id` 对应 M1 账务主体。`actor_id` 对应 AD-04 实际发起者。调用方从已鉴权租约取两者。`ReferenceMedia.analysis_allowed` 默认为 `False`，送分析前须授权原件、封面及参与分析的素材。私有库作品仅执行本地媒体取证，模型与 ASR 跳过。授权素材不可读、来源错绑或冲突无法消解时，保留已核实的来源、媒体记录与缺项。

## R07 与行动卡装配

1. 将 `result.phase` 交给既有 `record_phase`，用 `result.provenance_checkpoint()` 保存每条作品缺项、源类别、帧与封面引用、原计数及组基准回链。检查点留在任务授权域。最多深拆六条，报告实数按有可复核的带时间观察统计。
2. `result.report_fragment()` 返回当前 V2 DTO 可接收的阶段、覆盖、缺项、R07 模块及证据。原作品链接和推荐依据位于 `findings`，四类钩子通过显式标签输出，独立封面由其观察引用。帧证据的 `coveredFields` 含 `frame` 与 `opening`、`middle` 或 `closing`。结果受 AD-06 输入授权、原片哈希、实际 PTS、去重和 AD-08 断言核对约束。
3. 将问题规则明确匹配的 `WorkId` 按相关度交给 `result.action_reference_refs()`。返回每个可借鉴作品实际引用的一张截图，最多四条。同一作品去重，缺样保留实际数量。
4. 将 `result.grants()` 与其它阶段的采集授权合并，调用 M1 `prepare_report_snapshot` 和既有发布事务。`read_reference_image` 供已经通过报告访问校验的服务读取内部可信记录，查询须绑定该快照且重新核对哈希。内部原件 URI、存储键、ASR 原文和私有库标题保留在授权采集侧。正式 DTO 与截图字节路由由共同线装配。

## 指标口径

每条原始赞、评、藏、转、播放及定义都从 AD-04 同一条观测提取，`0` 和缺项分别保留。播放仅接受 AD-04 已定义的公开平台播放口径。对标组使用 AD-05 的平台、形式、粉丝量级和发布窗口。`formats` 将 AD-04 `BenchmarkFormatEvidence` 与同一授权范围的 AD-06 独立媒体证据成对传入。缺少相应证据时，报告仍能展示该条可核实的原指标。

派生指标使用独立证据编号。`ReferenceMetric.basis` 标识指标口径，`baseline` 保留真实组基准。`input_refs` 包含实际参与计算的原指标观测和形式证据，包含未被选作参考但参与基准的作品。保持 `source_observations` 的原始值，用检查点持久化。跨作品组成员引用属于派生溯源，作品本身的原指标与截图维持作品级别的归属。
