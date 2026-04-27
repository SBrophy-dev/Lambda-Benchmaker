"""Rich terminal output: results table and recommendation block."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich import box

from .invoker import TierResult

console = Console()


@dataclass
class RuntimeReport:
    runtime: str
    tiers: list[TierResult]
    deploy_error: Optional[str] = None


@dataclass
class CompareReport:
    v1_label: str
    v2_label: str
    v1_reports: list[RuntimeReport]
    v2_reports: list[RuntimeReport]


def _fmt_ms(val: Optional[float]) -> str:
    if val is None:
        return "[dim]—[/dim]"
    return f"{val:.1f} ms"


def _fmt_skip(tier: TierResult) -> str:
    if tier.skipped:
        return f"[yellow]Yes[/yellow]"
    return "[green]No[/green]"


def print_results(
    reports: list[RuntimeReport],
    analysis_warnings: list[str],
    excluded_runtimes: dict[str, str],
    label: Optional[str] = None,
) -> None:
    title = "Lambda Cold Start Benchmark Results"
    if label:
        title = f"{title} — {label}"

    console.rule(f"[bold cyan]{title}[/bold cyan]")

    for warning in analysis_warnings:
        console.print(f"[yellow]⚠  {warning}[/yellow]")

    if excluded_runtimes:
        console.print()
        console.print("[bold]Runtimes excluded from testing:[/bold]")
        for runtime, reason in excluded_runtimes.items():
            console.print(f"  [dim]{runtime}[/dim] — {reason}")

    console.print()

    table = Table(
        box=box.ROUNDED,
        show_header=True,
        header_style="bold magenta",
        title="Results by Runtime & Memory",
    )
    table.add_column("Runtime", style="cyan", no_wrap=True)
    table.add_column("Memory (MB)", justify="right")
    table.add_column("Avg Cold Start", justify="right")
    table.add_column("p95 Cold Start", justify="right")
    table.add_column("Avg Duration", justify="right")
    table.add_column("Max Mem Used (MB)", justify="right")
    table.add_column("Skipped", justify="center")

    for report in reports:
        if report.deploy_error:
            table.add_row(
                report.runtime,
                "[red]DEPLOY FAILED[/red]",
                "[red]" + report.deploy_error[:40] + "[/red]",
                "", "", "", "",
            )
            continue

        for i, tier in enumerate(report.tiers):
            rt_cell = report.runtime if i == 0 else ""
            if tier.skipped:
                table.add_row(
                    rt_cell,
                    str(tier.memory_mb),
                    "[dim]skipped[/dim]",
                    "[dim]skipped[/dim]",
                    "[dim]skipped[/dim]",
                    "[dim]—[/dim]",
                    _fmt_skip(tier),
                )
                continue

            avg_mem = None
            mem_vals = [i.max_memory_used_mb for i in tier.successful if i.max_memory_used_mb]
            if mem_vals:
                avg_mem = sum(mem_vals) / len(mem_vals)

            table.add_row(
                rt_cell,
                str(tier.memory_mb),
                _fmt_ms(tier.avg_cold_start_ms),
                _fmt_ms(tier.p95_cold_start_ms),
                _fmt_ms(tier.avg_duration_ms),
                f"{avg_mem:.0f}" if avg_mem else "—",
                _fmt_skip(tier),
            )

    console.print(table)

    _print_recommendation(reports)


def print_comparison(report: CompareReport) -> None:
    console.rule("[bold cyan]Lambda Cold Start Comparison[/bold cyan]")

    table = Table(
        box=box.ROUNDED,
        show_header=True,
        header_style="bold magenta",
        title=f"[bold]{report.v1_label}[/bold] vs [bold]{report.v2_label}[/bold]",
    )
    table.add_column("Runtime", style="cyan", no_wrap=True)
    table.add_column("Memory (MB)", justify="right")
    table.add_column(f"{report.v1_label} Cold Start", justify="right")
    table.add_column(f"{report.v2_label} Cold Start", justify="right")
    table.add_column("Delta", justify="right")
    table.add_column("Winner", justify="center")

    v1_map = _build_tier_map(report.v1_reports)
    v2_map = _build_tier_map(report.v2_reports)

    all_keys = sorted(set(v1_map) | set(v2_map))

    for runtime, memory_mb in all_keys:
        t1 = v1_map.get((runtime, memory_mb))
        t2 = v2_map.get((runtime, memory_mb))

        cs1 = t1.avg_cold_start_ms if t1 and not t1.skipped else None
        cs2 = t2.avg_cold_start_ms if t2 and not t2.skipped else None

        if cs1 is not None and cs2 is not None:
            delta = cs2 - cs1
            if delta > 0:
                delta_str = f"[red]+{delta:.1f} ms[/red]"
                winner = f"[green]{report.v1_label}[/green]"
            elif delta < 0:
                delta_str = f"[green]{delta:.1f} ms[/green]"
                winner = f"[green]{report.v2_label}[/green]"
            else:
                delta_str = "0.0 ms"
                winner = "[dim]tie[/dim]"
        else:
            delta_str = "[dim]—[/dim]"
            winner = "[dim]—[/dim]"

        table.add_row(
            runtime,
            str(memory_mb),
            _fmt_ms(cs1),
            _fmt_ms(cs2),
            delta_str,
            winner,
        )

    console.print(table)

    # Print individual recommendations for each file
    console.print()
    console.print(Panel(
        f"[bold]{report.v1_label}[/bold]",
        style="blue",
        expand=False,
    ))
    _print_recommendation(report.v1_reports)

    console.print()
    console.print(Panel(
        f"[bold]{report.v2_label}[/bold]",
        style="blue",
        expand=False,
    ))
    _print_recommendation(report.v2_reports)


def _build_tier_map(
    reports: list[RuntimeReport],
) -> dict[tuple[str, int], TierResult]:
    result: dict[tuple[str, int], TierResult] = {}
    for report in reports:
        for tier in report.tiers:
            result[(report.runtime, tier.memory_mb)] = tier
    return result


def _print_recommendation(reports: list[RuntimeReport]) -> None:
    best_cold: Optional[tuple[str, int, float]] = None  # runtime, memory, avg_cold
    best_value: Optional[tuple[str, int, float]] = None  # runtime, memory, cold_per_mb
    failed: list[tuple[str, str]] = []

    for report in reports:
        if report.deploy_error:
            failed.append((report.runtime, report.deploy_error))
            continue

        prev_cold: Optional[float] = None
        prev_mem: Optional[int] = None

        for tier in report.tiers:
            if tier.skipped:
                continue
            cs = tier.avg_cold_start_ms
            if cs is None:
                continue

            # Track best absolute cold start
            if best_cold is None or cs < best_cold[2]:
                best_cold = (report.runtime, tier.memory_mb, cs)

            # Track best value: biggest improvement per MB added
            if prev_cold is not None and prev_mem is not None:
                improvement = prev_cold - cs
                mem_added = tier.memory_mb - prev_mem
                if mem_added > 0:
                    efficiency = improvement / mem_added
                    if best_value is None or efficiency > best_value[2]:
                        best_value = (report.runtime, tier.memory_mb, efficiency)

            prev_cold = cs
            prev_mem = tier.memory_mb

    lines: list[str] = []

    if best_cold:
        runtime, memory, cs = best_cold
        lines.append(
            f"[bold green]Best cold start:[/bold green] "
            f"[cyan]{runtime}[/cyan] @ [cyan]{memory} MB[/cyan] → [bold]{cs:.1f} ms[/bold]"
        )
    else:
        lines.append("[red]No successful results to recommend.[/red]")

    if best_value:
        runtime, memory, eff = best_value
        lines.append(
            f"[bold green]Best value:[/bold green] "
            f"[cyan]{runtime}[/cyan] @ [cyan]{memory} MB[/cyan] "
            f"([dim]{eff:.3f} ms improvement/MB[/dim])"
        )

    for runtime, err in failed:
        lines.append(
            f"[red]Failed:[/red] [cyan]{runtime}[/cyan] — {err[:80]}"
        )

    console.print(
        Panel(
            "\n".join(lines),
            title="[bold]Recommendation[/bold]",
            border_style="green",
            padding=(1, 2),
        )
    )
