"""解析统计口径：空壳必须与「格式无效」分开计数（2026-11-20 F82C66E9）。

背景：空壳是「HTTP 200 + 合法 JSON + 内容为空」，靠「只修格式」的重问救不回来；
把它并进 invalid_format 会让「再次换回只约束信封的 schema」这类回归在监控里
完全看不见。本文件锁定聚合口径与请求参数。
"""

from __future__ import annotations

from typing import Any

from app.admin_analysis_parse_stats_routes import summarize_parse_stats


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self) -> None:
        self.queries: list[tuple[str, Any]] = []

    def execute(self, sql: str, params: Any = None) -> _Result:
        self.queries.append((sql, params))
        if "GROUP BY model, outcome" in sql:
            return _Result(
                [
                    ("gemini-3.8-flash", "SUCCEEDED", 10),
                    ("gemini-3.8-flash", "PROVIDER_ERROR", 2),
                ]
            )
        if "FROM analysis_task_attempts" in sql:
            return _Result([(20, 3, 4)])
        raise AssertionError(f"unexpected query: {sql}")


def test_empty_results_are_counted_separately_from_invalid_format() -> None:
    conn = _FakeConn()

    stats = summarize_parse_stats(conn)

    assert stats["invalid_format_attempts"] == 3
    assert stats["empty_result_attempts"] == 4
    assert stats["total_attempts"] == 20
    assert stats["empty_result_rate"] == 0.2
    upstream = stats["upstream_calls"]
    assert isinstance(upstream, dict)
    assert upstream["total"] == 12
    assert upstream["succeeded"] == 10


def test_attempt_counts_share_one_query_and_cover_both_empty_reasons() -> None:
    conn = _FakeConn()

    summarize_parse_stats(conn)

    assert len(conn.queries) == 2
    [(sql, params)] = [query for query in conn.queries if "FROM analysis_task_attempts" in query[0]]
    assert params == ("拆解结果格式无效%", ["empty_analysis", "empty_analysis_after_repair"])
    assert "FILTER (WHERE error_message_redacted LIKE %s)" in sql
    assert "FILTER (WHERE upstream_diagnostic_json->>'reason' = ANY(%s))" in sql


def test_parse_stats_use_same_strict_window() -> None:
    conn = _FakeConn()

    summarize_parse_stats(conn)

    for sql, _ in conn.queries:
        assert "created_at > to_char(now() - interval '30 days', 'YYYY-MM-DD HH24:MI:SS')" in sql


def test_zero_attempts_does_not_divide_by_zero() -> None:
    class _EmptyConn(_FakeConn):
        def execute(self, sql: str, params: Any = None) -> _Result:
            self.queries.append((sql, params))
            if "GROUP BY model, outcome" in sql:
                return _Result([])
            return _Result([(0, 0, 0)])

    stats = summarize_parse_stats(_EmptyConn())

    assert stats == {
        "lookback_days": 30,
        "upstream_calls": {"total": 0, "succeeded": 0, "rows": []},
        "invalid_format_attempts": 0,
        "empty_result_attempts": 0,
        "empty_result_rate": 0.0,
        "total_attempts": 0,
    }
