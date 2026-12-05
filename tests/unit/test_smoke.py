"""Smoke tests for pgopt package and CLI entry point."""

from typer.testing import CliRunner

from pgopt import __version__
from pgopt.cli.main import app


def test_version_constant() -> None:
    assert __version__ == "0.1.0"


def test_cli_help() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "pgopt" in result.output


def test_cli_version_flag() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output
