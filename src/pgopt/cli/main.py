"""Point d'entree CLI de pgopt (Typer + Rich)."""

import typer
from rich.console import Console

from pgopt import __version__

app = typer.Typer(
    name="pgopt",
    help="Analyseur de plans d'execution et optimiseur de requetes SQL PostgreSQL.",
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
        help="Affiche la version de pgopt et quitte.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """Outil deterministe d'optimisation de requetes SQL PostgreSQL."""
