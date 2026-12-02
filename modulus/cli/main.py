# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import Optional

import typer

from modulus.cli import commands

app = typer.Typer()

@app.command()
def init(directory: str = ".") -> None:
    """Create a project: a researcher -> analyst -> verifier loop, served with a chat page."""
    commands.init(directory)

@app.command()
def verify(online: bool = typer.Option(False, help="Also check that Ollama servers are reachable and models are pulled")) -> None:
    """Check every agent, flow and deployment in the project."""
    if not commands.verify(online):
        raise typer.Exit(1)

@app.command()
def plan() -> None:
    commands.plan()

@app.command()
def apply(deployment: Optional[str] = typer.Argument(None, help="Only this deployment")) -> None:
    """Update running deployments from the files on disk, without restarting them (pulling any new models).
    With none running, pull the Ollama models the agents use."""
    if not commands.apply(deployment):
        raise typer.Exit(1)


@app.command()
def run(
    deployment: Optional[str] = typer.Argument(None, help="Run only this deployment (default: all of them)"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the deployment's chat pages in a browser"),
    pull: bool = typer.Option(True, "--pull/--no-pull", help="Pull missing Ollama models first"),
) -> None:
    """Run the project's deployments: serve their API endpoints and the chat page, and run their text inputs."""
    if not commands.run(deployment, open_browser, pull):
        raise typer.Exit(1)


@app.command()
def show() -> None:
    """List the project's agents, flows and deployments."""
    commands.show()

@app.command()
def config(
    port: int = typer.Option(4815, help="Port to serve the editor on (the next free one is used if it's taken)"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the editor in a browser"),
    host: str = typer.Option("127.0.0.1", help="Address to listen on. 0.0.0.0 makes the editor reachable from "
                                               "other machines (by IP address), and lets them edit the project"),
    allow_host: list[str] = typer.Option([], "--allow-host", help="Extra hostname to accept, e.g. drone.local "
                                                                  "(repeatable)"),
) -> None:
    """Edit the project's agents, flows and deployments as node graphs in the browser."""
    commands.config(port, open_browser, host, allow_host)

@app.command()
def destroy() -> None:
    commands.destroy()
