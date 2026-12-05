"""CLI entry point for pgopt (Typer + Rich)."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

from pgopt import __version__
from pgopt.dataset.seed import PRESETS, ScalePreset, seed_database

app = typer.Typer(
    name="pgopt",
    help="PostgreSQL execution plan analyzer and deterministic SQL query optimizer.",
    no_args_is_help=True,
)
console = Console()


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"pgopt {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        help="Show pgopt version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """Deterministic PostgreSQL query optimizer and execution plan analyzer."""


@app.command()
def seed(
    scale: str = typer.Option(
        "medium",
        "--scale",
        "-s",
        help="Dataset scale preset: small (~62k), medium (~1.03M), or large (~3.1M).",
    ),
    dsn: str | None = typer.Option(
        None,
        "--dsn",
        help="PostgreSQL connection DSN (defaults to PGOPT_DSN or local Docker DB).",
    ),
) -> None:
    """Initialize the 3NF/BCNF automotive benchmark schema and load sample data."""
    normalized_scale = scale.strip().lower()
    if normalized_scale not in PRESETS:
        console.print(
            f"[red]Invalid scale '{scale}'. Choose from: {', '.join(PRESETS)}.[/red]"
        )
        raise typer.Exit(code=2)

    preset_name: ScalePreset = normalized_scale  # type: ignore[assignment]
    with console.status(f"Seeding PostgreSQL automotive dataset (scale={preset_name})..."):
        stats = seed_database(scale=preset_name, dsn=dsn)

    table = Table(title=f"Automotive Benchmark Seed ({stats.scale})")
    table.add_column("Table", style="cyan")
    table.add_column("Rows", justify="right", style="green")

    for name, count in stats.row_counts.items():
        table.add_row(name, f"{count:,}")
    table.add_section()
    table.add_row("Total", f"{stats.total_rows:,}", style="bold")

    console.print(table)
    console.print(f"Completed in [bold]{stats.elapsed_seconds:.2f}s[/bold] (VACUUM ANALYZE done).")
