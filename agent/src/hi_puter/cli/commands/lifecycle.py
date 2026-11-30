import typer

from hi_puter.core.config import load_config
from hi_puter.core.errors import LifecycleError
from hi_puter.core.paths import get_paths
from hi_puter.runtime.lifecycle import is_running, start, stop


def start_command(
    foreground: bool = typer.Option(False, "--foreground", help="Run in the current terminal."),
) -> None:
    """Start Hi-Puter in the background."""
    paths = get_paths()
    paths.ensure()
    try:
        config = load_config(paths.config_file)
    except Exception as exc:
        typer.echo(f"Cannot start: {exc}", err=True)
        raise typer.Exit(1) from exc
    if not foreground:
        typer.echo("Starting Hi-Puter...")
    try:
        started = start(paths, foreground, on_progress=lambda step: typer.echo(f"  {step}..."))
    except LifecycleError as exc:
        typer.echo(f"Hi-Puter couldn't start: {exc}", err=True)
        raise typer.Exit(1) from exc
    if foreground:
        return
    if started.ready:
        typer.echo(f"Hi-Puter is listening. Say “{config.wake.name.title()}”.")
    else:
        typer.echo("Hi-Puter is still starting in the background; check with: hi-puter status")


def stop_command() -> None:
    """Stop Hi-Puter."""
    try:
        stop(get_paths())
    except LifecycleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo("Hi-Puter stopped.")


def status_command() -> None:
    """Show whether Hi-Puter is running."""
    paths = get_paths()
    if is_running(paths):
        typer.echo(f"running (pid {paths.pid_file.read_text().strip()})")
    else:
        typer.echo("stopped")
