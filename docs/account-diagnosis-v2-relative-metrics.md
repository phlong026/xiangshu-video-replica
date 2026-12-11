# 账号诊断 V2 相对表现与选样接口（AD-05）

`server/app/account_diagnosis_relative_metrics.py` 提供同步纯函数。`as_of` 是带时区的快照采集时间，时间统一为 UTC。用快照和 `RULE_VERSION` 标识重放口径。本次修订的规则版本为 `relative-performance-v2`。

## 调用入口

```python
select_own_works(
    works: Iterable[RelativeWork], *,
    platform: str, canonical_account_id: str, as_of: datetime,
) -> OwnComparison

compare_peer_works(
    works: Iterable[RelativeWork], *,
    as_of: datetime, window_days: Literal[30, 90] = 30,
) -> PeerComparison
```

| 调用方 | 调用时机 | 消费方式 |
| --- | --- | --- |
| AD-06 自身内容分析 | V2 `own_analysis` 阶段，AD-03 输出表达形式后、拉取视频或帧之前 | 使用 `high`、`low` 的 `WorkPerformance.work.id` 查询已授权素材。用 `baseline.basis`、`baseline.work_count`、`window_days` 和 `limitation` 记录 R05 选样依据，用 `recent_work_ids` 保留近期作品的清单。 |
| AD-04 对标 | V2 `benchmark` 阶段，真实候选通过业务及权限粗筛，具备规范 ID、字段覆盖和表达形式后 | 源候选池作为可比样本池。在同一 `cohort` 内用 `works` 和 `baseline` 给 R07 参考作品排序和呈现可信度。伙伴档与成长档的账号规模比、真实发现及行业匹配由 AD-04 处理。 |

V2 采集适配层负责传入同一次快照的规范平台、账号和视频 ID，使用证据支持的表达形式和真实字段覆盖。`RelativeWork` 的互动字段依次为 `digg_count`、`comment_count`、`collect_count`、`share_count`。已知零用 `0`，缺失或不适用用 `None`。V1 采集可能补零，V2 应在补零前保留原始字段的可用性。未知形式用 `None`，`is_paid` 和 `is_pinned` 未确认时也用 `None`。

适配层在校验来源、权限、快照和作品 ID 后，以一条 `RelativeWork` 传入同一次可追溯观测的 `play_count`、`play_definition` 和 `play_evidence_ref`。`play_definition` 是稳定的分母定义键，例如 `valid_plays_v1`。`play_evidence_ref` 是调用方用于解引用的观测证据 ID，与计数和分母定义来自同一行。只有两项值在该行齐备时才可按该分母计算。内部计算允许引用为空，报告展示实测播放指标或其派生结论前仍须解引用并验证相关观测、公开互动字段及比较组基准的证据。

## 口径、取样和状态

- 公开指标是赞、评、藏、转之和。播放指标是同一组完整互动除以同定义的正播放量，单位为小数。两种口径各自形成比较组。缺少任一互动字段会取消该作品的两种测量。播放量缺失、为零或分母定义未知时仍可参加公开指标比较。
- 去重键为平台和规范视频 ID。互补的普通字段可合并，播放值、分母定义及证据一律来自同一行，优先选择完整的播放观测。完全一致的播放值和定义可保留一条有据观测，多个等价引用取字典序最低者；已知值、分母定义或作者冲突使作品退出比较。确认投放或置顶的标志优先于其他观测，未知投放和置顶仍可参加比较。无发布时间、未来发布时间、采集时发布未满 72 小时、超出窗口、确认投放或置顶、缺表达形式的作品均有对应 `issues`。`recent_work_ids` 另保留采集前 30 天内已知发布时间的作品 ID，包括未达成熟度等排序条件的作品。
- 自身比较从同平台、同账号、同表达形式和同指标口径取样。优先选择至少 5 条同定义播放观测、正中位数且有指标区分度的组，先查近 30 天，再在近 90 天内查找，扩展组的发布时间跨度至多 30 天。近 30 天已有可靠的 5 条播放样本时，直接取高低各 2 条。缺少可靠播放组时，统一回退到公开互动，优先能取得更多高低对数的组，对数相同时优先近 30 天。同等级候选依次按对数、基准可靠性、样本数、发布时间及组键裁决。`window_days` 记录最终采用的窗口。
- 高低各取 `min(3, 有效作品数 // 2)`。2–4 条可在指标准确且有区分度时按同一原始指标降级取样，此时 `relative_index` 为 `None`。中位数非正或组内所有指标相等时，返回空的高低样本并给出 `limitation`。5 条有效且有区分度时可取高低各两条，6 条及以上可各取三条。高组降序、低组升序，指标同值时两组均优先发布时间较新者，再按规范 ID 升序，高组先使用这些 ID。`limitation` 为 `None` 表示达到高低各三条目标。
- 同行按平台、粉丝规模、表达形式、发布年龄和完整指标口径分桶。30 天窗口包含 `[72 小时, 30 天]`；90 天窗口额外包含 `(30, 60 天]` 和 `(60, 90 天]` 两档。粉丝规模沿用 V1 的通用规模边界 C/B/A/S（0/1 万/10 万/100 万），已知零粉丝可进 C 桶，未知粉丝独立记录 `unknown_follower_count`。每个账号先取自己的组内中位数，再取各账号中位数的中位数，每个账号权重相等。
- `ComparableMedian` 带指标口径、平台、形式、候选组的发布起止时间、作品数、账号数和观察中位数。指数为 `metric_value / median`，要求至少 5 条有效作品和正中位数，同行分桶还要求至少 2 个账号。`unavailable_reason` 为 `None` 表示基准达到这些条件。否则将状态、原因及样本数传给报告，指数留空；中位数是小样本观察值。同行有有效基准时按指标降序，基准不足时按发布时间从新到旧输出清单，同值按规范 ID 升序。

## R05 和 R07 的缺项

| 报告 | 投影规则 |
| --- | --- |
| R05 自身内容比较 | 用 `baseline.basis` 显示所选口径，用 `baseline.work_count` 显示该组实际可比作品数，用 `len(high)` 和 `len(low)` 显示实际入选数。可靠播放组 5 条、入选 2+2 时，用 `limitation=insufficient_comparable_works` 标记样本不足，播放指数仍可用。公开互动回退时说明缺少可靠播放组；有关作品的 `issues` 可补充区分播放次数缺失、零播放、定义未确认或互动字段不完整。空高低组用 `limitation` 解释。 |
| R07 参考作品 | 同一 `cohort` 的组口径、样本数和 `baseline.unavailable_reason` 随指数交付。分桶样本或账号不足、中位数为零时，指数为 `null`，已获授权的作品证据仍可引用。只有公开互动证据可用时，公开指标可以实测展示，播放率及对应的播放口径指数标为未知并给出原因。 |

两处都以 `WorkId` 关联原始资料，以选中行的 `play_evidence_ref` 关联播放观测。实测零保留数值 `0`。缺值、缺证据或不可比时留空并说明原因，字段在平台口径中确实不适用时标为不适用。这里约定的是阶段之间传递的信息，正式报告 DTO 的具体字段由 M1 契约配对确定。

## 最小调用示例

```python
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from app.account_diagnosis_relative_metrics import (
    RelativeWork, WorkId, compare_peer_works, select_own_works,
)

as_of = datetime(2026, 12, 8, tzinfo=UTC)

def sample(account: str, n: int) -> RelativeWork:
    return RelativeWork(
        id=WorkId("douyin", account, f"{account}-work-{n}"),
        published_at=as_of - timedelta(days=7), content_form="talking",
        follower_count=10_000, digg_count=n, comment_count=0, collect_count=0, share_count=0,
    )

plays = [
    replace(sample("own", n), play_count=10 * n * n, play_definition="valid_plays_v1",
            play_evidence_ref=f"synthetic-play-{n}")
    for n in range(1, 6)
]
own = select_own_works([*plays, sample("own", 6)], platform="douyin",
                      canonical_account_id="own", as_of=as_of)
assert own.baseline is not None and own.baseline.work_count == 5
assert len(own.high) == len(own.low) == 2
assert own.limitation == "insufficient_comparable_works"
assert own.high[0].work.play_evidence_ref == "synthetic-play-1"

peer = compare_peer_works(
    [sample("peer-a", n) for n in range(1, 5)] + [sample("peer-b", 9)], as_of=as_of,
)
assert peer.cohorts[0].baseline.median == 5.75
```

AC-06 的确定性断言覆盖窗口、成熟度、重复、缺项、零分母、并列和少样本。AC-09 的本模块断言覆盖分平台、分口径、分形式、分年龄、粉丝规模及账号权重。AC-03 的 V1 主路径继续调用 `account_diagnosis_scoring.diagnose`，已有历史由 V1 路由读取；此模块从 V1 复用分档、成熟度和可靠样本数量定义。报告投影、授权证据和 AD-04/06 阶段编排按终审确认的正式报告契约联调。

## M1/M2 配对入口

PostgreSQL 常驻 Worker 的普通生成轮次向 `run_pg_worker_once` 注入 M2 配对执行器，独立采集轮次继续使用自己的入口。执行器从当次主页作品收据读取有明确作者归属的互动原值，从实际发起者可读的既有视频缓存取原件。真实模型配置可用时，以实际帧确认自身作品形式，再运行 M2 自身观察；缺证作品保持未知。公开 HTTP 请求没有这些采集输入字段。

常驻任务按物理外呼请求计预算。逻辑收据为第一次请求留额，重试和同一次粗筛中的额外请求在出网前逐次占额，并关联原收据。粗筛同时遵守自身的物理搜索上限。换租可复用成功收据，结果未知时沿原路径收口。

发起者权限、素材可见性及当前原件版本与观察、检查点、报告的写入在同一事务确认。撤权或下架先提交时，保留已授权的基础或部分报告；已提交的历史报告沿用既有读取规则。缺配置或预算耗尽时按实际完成情况交付，并按原部分报告规则释放预留。V2 受理默认关闭，关闭期间继续处理已受理任务。

片段标识在同一作品内唯一，采集范围和画像观察使用同一个非空、首尾无空白的标识。采集记录携带无效标识时，保留基础报告，以 `ACCOUNT_DIAGNOSIS_SEGMENT_KEY_INVALID` 收束任务并释放预留。

AD-06 根据原始观测确认 R05 高低组、每项指标及基准引用。AD-04 接收带有候选主观测关联的 `BenchmarkFormatEvidence`，用 AD-05 比较同行作品；R07 只包含经实际媒体阶段产生可引用结论的作品，其模块证据关联参与基准的同行观测。报告使用同一 M1 租约发布，核心阶段缺项时保留真实已完成内容并释放预留。完整收费报告仍按 M1 的完整交付规则结算。
