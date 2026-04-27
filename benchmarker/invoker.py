"""Invoke Lambda functions, force cold starts, and parse REPORT log lines."""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Optional

import boto3
from botocore.exceptions import ClientError

from .deployer import Deployer, DeployedFunction


_REPORT_RE = re.compile(
    r"REPORT RequestId:\s+\S+"
    r"\s+Duration:\s+(?P<duration>[\d.]+)\s+ms"
    r"(?:\s+Billed Duration:\s+[\d.]+\s+ms)?"
    r"\s+Memory Size:\s+(?P<memory_size>\d+)\s+MB"
    r"\s+Max Memory Used:\s+(?P<max_memory_used>\d+)\s+MB"
    r"(?:\s+Init Duration:\s+(?P<init_duration>[\d.]+)\s+ms)?",
)


@dataclass
class InvocationResult:
    duration_ms: float
    init_duration_ms: Optional[float]  # None if warm start
    max_memory_used_mb: int
    error: Optional[str] = None


@dataclass
class TierResult:
    memory_mb: int
    invocations: list[InvocationResult]
    skipped: bool = False
    skip_reason: str = ""

    @property
    def successful(self) -> list[InvocationResult]:
        return [i for i in self.invocations if i.error is None]

    @property
    def avg_cold_start_ms(self) -> Optional[float]:
        cold = [i.init_duration_ms for i in self.successful if i.init_duration_ms is not None]
        return sum(cold) / len(cold) if cold else None

    @property
    def p95_cold_start_ms(self) -> Optional[float]:
        cold = sorted(
            i.init_duration_ms for i in self.successful if i.init_duration_ms is not None
        )
        if not cold:
            return None
        idx = max(0, int(len(cold) * 0.95) - 1)
        return cold[idx]

    @property
    def avg_duration_ms(self) -> Optional[float]:
        durations = [i.duration_ms for i in self.successful]
        return sum(durations) / len(durations) if durations else None


class Invoker:
    def __init__(self, region: Optional[str] = None):
        session = boto3.session.Session(region_name=region)
        self._lambda = session.client("lambda")

    def benchmark_function(
        self,
        deployed: DeployedFunction,
        deployer: Deployer,
        memory_tiers: list[int],
        iterations: int,
        min_improvement_pct: float,
    ) -> list[TierResult]:
        results: list[TierResult] = []
        bust_counter = 0

        for i, memory_mb in enumerate(memory_tiers):
            # Update memory before benchmarking this tier
            try:
                deployer.update_memory(deployed.function_name, memory_mb)
            except Exception as exc:
                results.append(TierResult(
                    memory_mb=memory_mb,
                    invocations=[],
                    skipped=True,
                    skip_reason=f"Failed to update memory: {exc}",
                ))
                continue

            # Early stopping: check improvement vs previous tier
            if i > 0 and results:
                prev = _last_non_skipped(results)
                if prev is not None and prev.avg_cold_start_ms is not None:
                    # We need at least one invocation at current tier to compare,
                    # but early stopping is applied AFTER completing the tier per the spec.
                    pass  # evaluated after the tier below

            tier_invocations: list[InvocationResult] = []

            for iteration in range(iterations):
                bust_counter += 1
                try:
                    deployer.bust_execution_environment(deployed.function_name, bust_counter)
                except Exception as exc:
                    tier_invocations.append(InvocationResult(
                        duration_ms=0,
                        init_duration_ms=None,
                        max_memory_used_mb=0,
                        error=f"bust_env failed: {exc}",
                    ))
                    continue

                # Brief pause to allow the env-var update to take effect
                time.sleep(0.5)

                result = self._invoke_once(deployed.function_name)
                tier_invocations.append(result)

            tier = TierResult(memory_mb=memory_mb, invocations=tier_invocations)
            results.append(tier)

            # Apply early stopping after tier i>=1
            if i > 0:
                prev = _last_non_skipped(results[:-1])
                if (
                    prev is not None
                    and prev.avg_cold_start_ms is not None
                    and tier.avg_cold_start_ms is not None
                ):
                    improvement = (
                        (prev.avg_cold_start_ms - tier.avg_cold_start_ms)
                        / prev.avg_cold_start_ms
                        * 100
                    )
                    if improvement < min_improvement_pct:
                        # Mark remaining tiers as skipped
                        for remaining_mb in memory_tiers[i + 1 :]:
                            results.append(TierResult(
                                memory_mb=remaining_mb,
                                invocations=[],
                                skipped=True,
                                skip_reason=(
                                    f"Early stop: {improvement:.1f}% improvement "
                                    f"({prev.memory_mb}MB→{memory_mb}MB) "
                                    f"< {min_improvement_pct}% threshold"
                                ),
                            ))
                        break

        return results

    def _invoke_once(self, function_name: str) -> InvocationResult:
        try:
            resp = self._lambda.invoke(
                FunctionName=function_name,
                InvocationType="RequestResponse",
                LogType="Tail",
                Payload=json.dumps({"benchmark": True}).encode(),
            )
        except ClientError as exc:
            return InvocationResult(
                duration_ms=0,
                init_duration_ms=None,
                max_memory_used_mb=0,
                error=str(exc),
            )

        log_b64 = resp.get("LogResult", "")
        log_text = base64.b64decode(log_b64).decode("utf-8", errors="replace")

        function_error = resp.get("FunctionError")
        error_msg: Optional[str] = None
        if function_error:
            try:
                payload = json.loads(resp["Payload"].read())
                error_msg = payload.get("errorMessage", function_error)
            except Exception:
                error_msg = function_error

        return _parse_report(log_text, error=error_msg)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_report(log_text: str, error: Optional[str] = None) -> InvocationResult:
    for line in log_text.splitlines():
        if not line.startswith("REPORT"):
            continue
        m = _REPORT_RE.search(line)
        if m:
            init_raw = m.group("init_duration")
            return InvocationResult(
                duration_ms=float(m.group("duration")),
                init_duration_ms=float(init_raw) if init_raw else None,
                max_memory_used_mb=int(m.group("max_memory_used")),
                error=error,
            )
    return InvocationResult(
        duration_ms=0,
        init_duration_ms=None,
        max_memory_used_mb=0,
        error=error or "No REPORT line found in logs",
    )


def _last_non_skipped(results: list[TierResult]) -> Optional[TierResult]:
    for r in reversed(results):
        if not r.skipped:
            return r
    return None
