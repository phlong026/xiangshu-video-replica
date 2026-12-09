# 账号诊断 V2 媒体分析调用约定

AD-06 提供服务端调用入口，临时核对的 AD-02 契约为 `f91f8c8577a7cc5ee06a55a4ce065af447280f55`。阶段结果供正式联调时组装，任务终态和账务由 M1 决定。

## 入口与输入

`EvidenceScope` 取任务已有的报告、任务、付费主体与已解析的目标账号。授权采集层先按实际权限取得源文件，将其存入私有存储，再构造 `AuthorizedMedia`，包含完整 `WorkId`、存储 URI、原文件 SHA-256、带时区的采集时间及媒体类型。封面使用独立的同作品授权记录，可选的 `public_title` 来自公开采集快照。标题和封面均独立关联来源。

`analyze_own_works` 从相同规范账号近期最多 100 个唯一作品中调用 AD-05 默认高 3 / 低 3 选样。`selection` 保留同口径基准、时间窗、近期作品、候选缺项与分组，`results` 按高低顺序保留实际指标、相对表现和每条媒体分析的缺项。`metrics_source` 表示本次输入的指标快照来源，来源口径须一致。授权素材缺失的入选作品仍保留在选样结果中，覆盖数按可读媒体理解计数。

```python
from app.account_diagnosis_media_analysis import (
    analyze_own_works, analyze_work, gemini_media_model, inline_media_asr,
)

model = gemini_media_model(configured_analysis_provider)
transcribe = inline_media_asr(configured_asr_provider)
own = analyze_own_works(
    relative_works, scope=scope, as_of=collected_at, storage=storage,
    media_by_work=authorized_media, profiles=ad03_profiles, covers=authorized_covers,
    model=model, transcribe=transcribe,
)

# AD-04 有预算的视觉精筛
candidate = analyze_work(
    candidate_id, scope=scope, media=authorized_candidate, storage=storage,
    profile=candidate_profile, model=model, visual_only=True,
)

# AD-07 参考拆解，取该作品的开/中/结及分段证据
reference = analyze_work(
    reference_id, scope=scope, media=authorized_reference, storage=storage,
    cover=authorized_reference_cover, profile=reference_profile,
    model=model, transcribe=transcribe,
)
```

`WorkAnalysis` 提供 `route`、AD-03 `formats` 和 `topics`、`duration_ms`、`confidence`、`reviewed`、`evidence`、`findings` 和 `missing_reasons`。详情字段 `Finding.aspect` 支持四类钩子、叙事结构、节奏、互动、标题、封面、OCR 和建议。引用来自同作品采集清单。调用方按 `usable` 和缺项决定是否交付语义结果，以原始 `evidence` 找实际帧及片段。打开媒体资产时按任务与报告归属重新鉴权。

## 临时报告形状

以下为仅交付一条作品时的受控示例。其他阶段字段由正式报告组装层合入，报告完整度由 M1 计算。

```json
{
  "analysisStage": "own_analysis",
  "coverage": {"ownTarget": 6, "ownAnalyzed": 1},
  "missingReasons": ["OWN_MEDIA_UNAVAILABLE", "OWN_SAMPLE_INSUFFICIENT"],
  "ownComparison": {
    "status": "partial",
    "missingReasons": ["OWN_MEDIA_UNAVAILABLE", "OWN_SAMPLE_INSUFFICIENT"],
    "data": {
      "high": [{
        "canonicalAccountId": "example-account",
        "canonicalVideoId": "example-video",
        "evidenceRefs": ["media:example"],
        "findings": [{
          "text": "开场出现户型图。",
          "kind": "observed",
          "confidence": "medium",
          "evidenceRefs": ["media:example"]
        }]
      }],
      "low": []
    }
  },
  "evidence": [{
    "evidenceId": "media:example",
    "platform": "douyin",
    "canonicalAccountId": "example-account",
    "canonicalVideoId": "example-video",
    "source": "media",
    "capturedAt": "2026-12-08T08:00:00Z",
    "timeMs": 0,
    "coveredFields": ["frame", "opening"],
    "status": "available"
  }]
}
```

`own.report_fragment()` 还返回 `ownComparison.data` 和 `evidence`。例如经过实际分析则 `own.phase == ("succeeded", 5, 6)`。选样为空时进度为 `("skipped", 0, 6)` 且本阶段没有推进报告的 `analysisStage`。已尝试但没有有效分析时返回 `("failed", 0, 6)`。

组装端从 `own.trusted_evidence` 调用每条记录的 `contract_record()`，独立构造 M1 的 `DiagnosisEvidenceGrant`。将这批授权与已校验报告交给 `prepare_report_snapshot`。原文件哈希、帧/音轨哈希、内部存储键、原文件 URI、字幕与口播正文保留在服务端采集层。帧时间使用经 FFmpeg 解码的实际 PTS，转写引用其实际音轨片段，字幕引用内嵌字幕的时间区间。独立图片和封面没有视频时间戳，图片结果按当前视觉证据提供部分报告。

支持单文件 MP4/MOV、WebM 及 JPEG/PNG/WebP 图片。单个源文件上限 50 MiB，视频上限 180 秒，ASR 默认 45 秒分段，可下调至已授权直传阈值。每条作品最多处理 12 个音轨片段，达到上限时记录缺项。低置信或复核仍有冲突时保留来源证据，语义观察为空。精筛可以传 `visual_only=True` 省去 ASR 和额外场景扫描。
