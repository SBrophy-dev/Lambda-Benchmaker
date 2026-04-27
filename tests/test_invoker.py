"""Tests for log parsing and early stopping logic."""

import base64
import pytest

from benchmarker.invoker import _parse_report, TierResult, InvocationResult, _last_non_skipped


def _make_report_line(
    duration: float = 5.0,
    billed: float = 6.0,
    memory_size: int = 256,
    max_memory_used: int = 45,
    init_duration: float | None = 120.5,
) -> str:
    init_part = (
        f"\tInit Duration: {init_duration:.2f} ms" if init_duration is not None else ""
    )
    return (
        f"REPORT RequestId: abc-123\t"
        f"Duration: {duration:.2f} ms\t"
        f"Billed Duration: {billed:.0f} ms\t"
        f"Memory Size: {memory_size} MB\t"
        f"Max Memory Used: {max_memory_used} MB"
        f"{init_part}"
    )


class TestParseReport:
    def test_parses_cold_start(self):
        log = _make_report_line(duration=5.0, init_duration=120.5)
        result = _parse_report(log)
        assert result.duration_ms == pytest.approx(5.0)
        assert result.init_duration_ms == pytest.approx(120.5)
        assert result.max_memory_used_mb == 45

    def test_parses_warm_start(self):
        log = _make_report_line(duration=3.0, init_duration=None)
        result = _parse_report(log)
        assert result.duration_ms == pytest.approx(3.0)
        assert result.init_duration_ms is None

    def test_passes_through_error(self):
        log = _make_report_line()
        result = _parse_report(log, error="timeout")
        assert result.error == "timeout"

    def test_no_report_line(self):
        result = _parse_report("START RequestId: abc\nEND RequestId: abc")
        assert result.error == "No REPORT line found in logs"

    def test_multiline_log(self):
        lines = [
            "START RequestId: abc",
            "some user log line",
            _make_report_line(duration=7.5, init_duration=200.0),
            "END RequestId: abc",
        ]
        result = _parse_report("\n".join(lines))
        assert result.init_duration_ms == pytest.approx(200.0)
        assert result.duration_ms == pytest.approx(7.5)


class TestTierResult:
    def _make_tier(self, cold_starts: list[float | None], errors: list[str | None] = []) -> TierResult:
        invocations = []
        for i, cs in enumerate(cold_starts):
            err = errors[i] if i < len(errors) else None
            invocations.append(InvocationResult(
                duration_ms=10.0,
                init_duration_ms=cs,
                max_memory_used_mb=64,
                error=err,
            ))
        return TierResult(memory_mb=256, invocations=invocations)

    def test_avg_cold_start(self):
        tier = self._make_tier([100.0, 200.0, 300.0])
        assert tier.avg_cold_start_ms == pytest.approx(200.0)

    def test_p95_cold_start(self):
        tier = self._make_tier([float(i) for i in range(1, 21)])
        # 20 values → p95 index = int(20*0.95) - 1 = 18 → 19.0
        assert tier.p95_cold_start_ms == pytest.approx(19.0)

    def test_excludes_errors_from_avg(self):
        tier = self._make_tier([100.0, 200.0], errors=[None, "oops"])
        # Only first invocation is successful
        assert tier.avg_cold_start_ms == pytest.approx(100.0)

    def test_none_when_no_cold_starts(self):
        tier = self._make_tier([None, None])
        assert tier.avg_cold_start_ms is None


class TestLastNonSkipped:
    def test_returns_last_non_skipped(self):
        tiers = [
            TierResult(memory_mb=128, invocations=[]),
            TierResult(memory_mb=256, invocations=[], skipped=True, skip_reason="x"),
        ]
        result = _last_non_skipped(tiers)
        assert result is not None
        assert result.memory_mb == 128

    def test_all_skipped_returns_none(self):
        tiers = [
            TierResult(memory_mb=128, invocations=[], skipped=True, skip_reason="x"),
        ]
        assert _last_non_skipped(tiers) is None

    def test_empty_list_returns_none(self):
        assert _last_non_skipped([]) is None
