# 账号诊断 V2 相对表现与选样接口（AD-05）

`server/app/account_diagnosis_relative_metrics.py` 提供同步纯函数。`as_of` 是带时区的快照采集时间，同一份快照与 `RULE_VERSION` 给出确定性结果。时间统一为 UTC。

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
| AD-06 自身内容分析 | V2 `own_analysis` 阶段，AD-03 输出表达形式后、拉取视频或帧之前 | 按 `high`、`low` 顺序处理 `WorkPerformance.work.id`。用三段规范 ID 查询已授权视频素材和证据。在总览中用 `recent_work_ids` 引用去重后的最近作品。 |
| AD-04 对标 | V2 `benchmark` 阶段，真实候选通过业务及权限粗筛，具备规范 ID、字段覆盖和表达形式后 | 源候选池作为可比样本池。用同一 `cohort` 的 `works` 及 `baseline` 给参考作品排序和呈现可信度。伙伴档与成长档的账号规模比、真实发现及行业匹配由 AD-04 处理。 |

V2 采集适配层负责传入同一次快照的规范平台、账号和视频 ID，使用证据支持的表达形式和真实字段覆盖。`RelativeWork` 的互动字段依次为 `digg_count`、`comment_count`、`collect_count`、`share_count`。已知零用 `0`，缺失或不适用用 `None`。V1 采集可能补零，V2 应在补零前保留原始字段的可用性。未知形式用 `None`，`is_paid` 和 `is_pinned` 未确认时也用 `None`。播放量的 `play_definition` 由平台适配层提供稳定的分母定义键，例如 `valid_plays_v1`，每个平台内只有同定义的播放率可比较。调用方维护来源、权限、采集证明和原始资料，并以 `WorkId` 连接现有证据。

## 口径、取样和状态

- 公开指标是赞、评、藏、转之和。播放指标是同一组完整互动除以同定义的正播放量，单位为小数。两种口径各自形成比较组。缺少任一互动字段会取消该作品的两种测量。播放量缺失、为零或分母定义未知时仍可参加公开指标比较。
- 去重键为平台和规范视频 ID。重复行互补时合并已知字段，冲突值及冲突作者使该作品退出比较。确认投放或置顶的标志优先于其他观测，未知投放和置顶仍可参加比较。无发布时间、未来发布时间、采集时发布未满 72 小时、超出窗口、确认投放或置顶、缺表达形式的作品均有对应 `issues`。`recent_work_ids` 另保留采集前 30 天内已知发布时间的作品 ID，包括未达成熟度等排序条件的作品。
- 自身比较从一个平台、账号、表达形式和指标口径取样。先选实现高低各三条的近 30 天组。近 30 天不足时尝试近 90 天中能增加高低对数的组，且组内最早与最晚发布时间至多相差 30 天。对数相同则优先 30 天、有有效基准、播放口径、覆盖作品较多、发布时间较近，最后由组键的固定遍历顺序裁决。`window_days` 记录最终采用的窗口。
- 高低各取 `min(3, 有效作品数 // 2)`。2–4 条可在指标准确且有区分度时按同一原始指标降级取样，此时 `relative_index` 为 `None`。中位数非正或组内所有指标相等时，返回空的高低样本并给出 `limitation`。5 条有效且有区分度时可取高低各两条，6 条及以上可各取三条。高组降序、低组升序，指标同值时两组均优先发布时间较新者，再按规范 ID 升序，高组先使用这些 ID。`limitation` 为 `None` 表示达到高低各三条目标。
- 同行按平台、粉丝规模、表达形式、发布年龄和完整指标口径分桶。30 天窗口包含 `[72 小时, 30 天]`；90 天窗口额外包含 `(30, 60 天]` 和 `(60, 90 天]` 两档。粉丝规模沿用 V1 的通用规模边界 C/B/A/S（0/1 万/10 万/100 万），已知零粉丝可进 C 桶，未知粉丝独立记录 `unknown_follower_count`。每个账号先取自己的组内中位数，再取各账号中位数的中位数，每个账号权重相等。
- `ComparableMedian` 带指标口径、平台、形式、候选组的发布起止时间、作品数、账号数和观察中位数。指数为 `metric_value / median`，要求至少 5 条有效作品和正中位数，同行分桶还要求至少 2 个账号。`unavailable_reason` 为 `None` 表示基准达到这些条件。否则将状态、原因及样本数传给报告，指数留空；中位数是小样本观察值。同行有有效基准时按指标降序，基准不足时按发布时间从新到旧输出清单，同值按规范 ID 升序。

## 最小调用示例

```python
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

own = select_own_works(
    [sample("own", n) for n in range(1, 7)],
    platform="douyin", canonical_account_id="own", as_of=as_of,
)
assert len(own.high) == len(own.low) == 3

peer = compare_peer_works(
    [sample("peer-a", n) for n in range(1, 5)] + [sample("peer-b", 9)], as_of=as_of,
)
assert peer.cohorts[0].baseline.median == 5.75
```

AC-06 的确定性断言覆盖窗口、成熟度、重复、缺项、零分母、并列和少样本。AC-09 的本模块断言覆盖分平台、分口径、分形式、分年龄、粉丝规模及账号权重。AC-03 的 V1 主路径继续调用 `account_diagnosis_scoring.diagnose`，已有历史由 V1 路由读取；此模块从 V1 复用分档、成熟度和可靠样本数量定义。报告投影、授权证据和 AD-04/06 阶段编排按终审确认的正式报告契约联调。
