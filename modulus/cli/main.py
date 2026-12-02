import typer

from modulus.cli import commands

app = typer.Typer()

@app.command()
def init(directory: str = ".") -> None:
    commands.init(directory)

@app.command()
def verify(online: bool = typer.Option(False, help="Also check that Ollama servers are reachable and models are pulled")) -> None:
    commands.verify(online)

@app.command()
def plan() -> None:
    commands.plan()

@app.command()
def apply() -> None:
    """Pull the Ollama models the config uses that aren't downloaded yet."""
    if not commands.apply():
        raise typer.Exit(1)


@app.command()
def run() -> None:
    commands.run()


@app.command()
def show() -> None:
    commands.show()

@app.command()
def config(
    port: int = typer.Option(4815, help="Port to serve the editor on (the next free one is used if it's taken)"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the editor in a browser"),
    host: str = typer.Option("127.0.0.1", help="Address to listen on. 0.0.0.0 makes the editor reachable from "
                                               "other machines (by IP address), and lets them edit the config"),
    allow_host: list[str] = typer.Option([], "--allow-host", help="Extra hostname to accept, e.g. drone.local "
                                                                  "(repeatable)"),
) -> None:
    """Edit modulus.toml as a node graph in the browser."""
    commands.config(port, open_browser, host, allow_host)

@app.command()
def destroy() -> None:
    commands.destroy()
