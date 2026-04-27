"""CLI entry point for lambda-benchmarker."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from .analyser import analyse
from .deployer import Deployer
from .invoker import Invoker
from .reporter import RuntimeReport, CompareReport, print_results, print_comparison, console

app = typer.Typer(
    name="benchmarker",
    help="Benchmark AWS Lambda cold starts across runtime and memory configurations.",
    add_completion=False,
)
run_app = typer.Typer(help="Run benchmarks.")
app.add_typer(run_app, name="run")

MEMORY_TIERS = [128, 256, 512, 1024, 1769, 3008]


# ---------------------------------------------------------------------------
# benchmarker run <file>
# ---------------------------------------------------------------------------

@run_app.callback(invoke_without_command=True)
def run_single(
    ctx: typer.Context,
    source_file: Optional[Path] = typer.Argument(None, help="Lambda source file to benchmark."),
    min_improvement: float = typer.Option(10.0, help="Min % improvement to continue to next memory tier."),
    region: Optional[str] = typer.Option(None, help="AWS region (defaults to env/config)."),
    role_arn: Optional[str] = typer.Option(None, help="IAM role ARN to use. Auto-created if omitted."),
    iterations: int = typer.Option(10, help="Number of invocations per configuration."),
    keep: bool = typer.Option(False, "--keep", help="Skip cleanup after run (for debugging)."),
) -> None:
    # If a subcommand was invoked (e.g. 'compare'), don't run this callback body.
    if ctx.invoked_subcommand is not None:
        return
    if source_file is None:
        console.print("[red]Error:[/red] Please provide a source file, e.g.:\n  benchmarker run myLambda.py")
        raise typer.Exit(1)

    _run_benchmark(
        source_files=[source_file],
        labels=None,
        compare=False,
        min_improvement=min_improvement,
        region=region,
        role_arn=role_arn,
        iterations=iterations,
        keep=keep,
    )


# ---------------------------------------------------------------------------
# benchmarker run compare <v1> <v2>
# ---------------------------------------------------------------------------

@run_app.command("compare")
def run_compare(
    v1_file: Path = typer.Argument(..., help="First Lambda source file."),
    v2_file: Path = typer.Argument(..., help="Second Lambda source file."),
    min_improvement: float = typer.Option(10.0, help="Min % improvement to continue to next memory tier."),
    region: Optional[str] = typer.Option(None, help="AWS region (defaults to env/config)."),
    role_arn: Optional[str] = typer.Option(None, help="IAM role ARN to use. Auto-created if omitted."),
    iterations: int = typer.Option(10, help="Number of invocations per configuration."),
    keep: bool = typer.Option(False, "--keep", help="Skip cleanup after run (for debugging)."),
) -> None:
    _run_benchmark(
        source_files=[v1_file, v2_file],
        labels=[v1_file.name, v2_file.name],
        compare=True,
        min_improvement=min_improvement,
        region=region,
        role_arn=role_arn,
        iterations=iterations,
        keep=keep,
    )


# ---------------------------------------------------------------------------
# Core orchestration
# ---------------------------------------------------------------------------

def _run_benchmark(
    source_files: list[Path],
    labels: Optional[list[str]],
    compare: bool,
    min_improvement: float,
    region: Optional[str],
    role_arn: Optional[str],
    iterations: int,
    keep: bool,
) -> None:
    for f in source_files:
        if not f.exists():
            console.print(f"[red]File not found:[/red] {f}")
            raise typer.Exit(1)

    run_id = uuid.uuid4().hex[:8]
    deployer = Deployer(region=region, role_arn=role_arn)
    invoker = Invoker(region=region)

    all_file_reports: list[list[RuntimeReport]] = []

    try:
        for idx, source_file in enumerate(source_files):
            label = labels[idx] if labels else source_file.name
            console.rule(f"[bold]Analysing [cyan]{label}[/cyan][/bold]")

            try:
                analysis = analyse(source_file)
            except ValueError as exc:
                console.print(f"[red]Analysis failed:[/red] {exc}")
                raise typer.Exit(1) from exc

            if not analysis.handler_found:
                console.print("[yellow]Warning: no handler function detected.[/yellow]")

            if not analysis.compatible_runtimes:
                console.print("[red]No compatible runtimes found. Cannot benchmark.[/red]")
                raise typer.Exit(1)

            console.print(
                f"Compatible runtimes: [cyan]{', '.join(analysis.compatible_runtimes)}[/cyan]"
            )
            for warning in analysis.warnings:
                console.print(f"[yellow]⚠  {warning}[/yellow]")

            handler_module = source_file.stem
            zip_bytes = deployer.package(source_file)
            file_reports: list[RuntimeReport] = []

            for runtime in analysis.compatible_runtimes:
                console.rule(f"  [dim]{runtime}[/dim]")

                try:
                    deployed = deployer.deploy(runtime, zip_bytes, handler_module, run_id)
                except RuntimeError as exc:
                    console.print(f"[red]Deploy failed ({runtime}):[/red] {exc}")
                    file_reports.append(RuntimeReport(
                        runtime=runtime,
                        tiers=[],
                        deploy_error=str(exc),
                    ))
                    continue

                console.print(f"  Deployed: [dim]{deployed.function_name}[/dim]")
                console.print(f"  Benchmarking {len(MEMORY_TIERS)} memory tiers × {iterations} iterations…")

                try:
                    tiers = invoker.benchmark_function(
                        deployed=deployed,
                        deployer=deployer,
                        memory_tiers=MEMORY_TIERS,
                        iterations=iterations,
                        min_improvement_pct=min_improvement,
                    )
                except Exception as exc:
                    console.print(f"[red]Benchmark failed ({runtime}):[/red] {exc}")
                    file_reports.append(RuntimeReport(
                        runtime=runtime,
                        tiers=[],
                        deploy_error=f"Benchmark error: {exc}",
                    ))
                    continue

                file_reports.append(RuntimeReport(runtime=runtime, tiers=tiers))

                # Progress summary
                for tier in tiers:
                    if tier.skipped:
                        console.print(
                            f"    [dim]{tier.memory_mb:>5} MB — skipped ({tier.skip_reason})[/dim]"
                        )
                    else:
                        cs = tier.avg_cold_start_ms
                        console.print(
                            f"    [green]{tier.memory_mb:>5} MB[/green] — "
                            f"avg cold start: [bold]{cs:.1f} ms[/bold]"
                            if cs is not None
                            else f"    [yellow]{tier.memory_mb:>5} MB[/yellow] — no cold start data"
                        )

            all_file_reports.append(file_reports)

    finally:
        if not keep:
            console.print()
            console.print("[dim]Cleaning up temporary Lambda functions…[/dim]")
            deployer.cleanup_all()
            console.print("[dim]Done.[/dim]")
        else:
            console.print("[yellow]--keep specified: Lambda functions left deployed.[/yellow]")

    console.print()

    if compare and len(all_file_reports) == 2:
        v1_label = labels[0] if labels else source_files[0].name
        v2_label = labels[1] if labels else source_files[1].name

        # Print individual tables then the comparison
        for idx, (file_reports, src) in enumerate(zip(all_file_reports, source_files)):
            lbl = labels[idx] if labels else src.name
            analysis = analyse(src)
            print_results(
                file_reports,
                analysis_warnings=analysis.warnings,
                excluded_runtimes=analysis.excluded_runtimes,
                label=lbl,
            )
            console.print()

        print_comparison(CompareReport(
            v1_label=v1_label,
            v2_label=v2_label,
            v1_reports=all_file_reports[0],
            v2_reports=all_file_reports[1],
        ))
    else:
        analysis = analyse(source_files[0])
        print_results(
            all_file_reports[0],
            analysis_warnings=analysis.warnings,
            excluded_runtimes=analysis.excluded_runtimes,
        )
