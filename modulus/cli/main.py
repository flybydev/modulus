# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
from pathlib import Path

import typer

from modulus.cli import commands
from modulus.core.project import PROJECT_FILE, find_root, home

app = typer.Typer()


def _print_version(value: bool) -> None:
    # Eager, so it answers before the callback looks for a project or creates the home one
    if not value:
        return
    from modulus.core.updates import installed
    version, checkout = installed()
    typer.echo(f"modulus {version or 'unknown'}" + (f" (editable, {checkout})" if checkout else ""))
    raise typer.Exit()


def _an_amount(value: float | None) -> float | None:
    # nan is more than nothing and less than nothing, so a limit of it would never be reached
    if value is not None and not value > 0:
        raise typer.BadParameter(f"{value:g} isn't a limit: give an amount in dollars that is more than 0")
    return value


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context,
         project: str | None = typer.Option(None, "--project", help="The project folder to use (default: the "
                                               "current folder if it has a modulus.toml, else $MODULUS_HOME or ~/.modulus)"),
         setup: bool = typer.Option(False, "--setup", help="Ask the setup questions again: providers, keys and models"),
         open_browser: bool = typer.Option(False, "--open/--no-open", help="Also open the chat page in a browser"),
         carry_on: bool = typer.Option(False, "--continue", "-c", help="Carry on the last conversation in this folder"),
         resume: str | None = typer.Option(None, "--resume", "-r", help="Resume a conversation by session id (or 'pick' to choose)"),
         prompt: str | None = typer.Option(None, "--print", "-p", help="Run one request without a chat and print "
                                           "the answer (text piped in is added to it)"),
         output_format: str = typer.Option("text", "--output-format", help="With --print: text or json"),
         max_cost: float | None = typer.Option(None, "--max-cost", callback=_an_amount, help="With --print: the most the "
                                               "request may cost, in dollars"),
         profile: str | None = typer.Option(None, "--profile", help="Use a [profile.<name>] from modulus.toml"),
         image: list[str] | None = typer.Option(None, "--image", help="With --print: attach an image file "
                                                "(repeatable)"),
         message: str | None = typer.Option(None, "--message", "-m", help="Start the chat with this message, as if "
                                            "typed"),
         reports_to: str | None = typer.Option(None, "--reports-to", help="The live session (id or prefix) this chat "
                                               "is a worker of"),
         name: str | None = typer.Option(None, "--name", help="What other sessions and commands may call this chat in place "
                                         "of its id, like worker-b"),
         approvals: str | None = typer.Option(None, "--approvals", help="How actions are approved in this session, as "
                                              "/approvals sets it in the chat: ask, auto or allow"),
         headless: bool = typer.Option(False, "--headless", hidden=True, help="Run the chat without a terminal, "
                                       "driven over the session bus (what `modulus start` runs)"),
         version: bool = typer.Option(False, "--version", "-V", callback=_print_version, is_eager=True,
                                      help="Print the installed version and exit")) -> None:
    """Agents and flows, defined in TOML files. Run `modulus` with no command to chat about the repository you're in."""
    if approvals is not None and ctx.invoked_subcommand is not None:
        # Not passed over: the session would start in a mode the person didn't choose
        raise typer.BadParameter("it goes after the command: modulus run <flow> --approvals <mode>",
                                 param_hint="--approvals")
    if ctx.invoked_subcommand in ("init", "example"):
        return
    # The folder the command was started in, before moving to the project: tools like code's
    # work on it ("the repository you ran `modulus` in")
    os.environ["MODULUS_CWD"] = os.getcwd()
    if ctx.invoked_subcommand in ("skill", "update", "pr"):
        ctx.obj = project
        return
    if ctx.invoked_subcommand in ("code", "attach", "events", "answer", "send", "guide", "start", "stop", "mcp"):
        return
    from modulus.core.process import skip_apples_git_stub
    skip_apples_git_stub()
    if ctx.invoked_subcommand is None:
        # `modulus` with no subcommand is an alias for `modulus run modulus` in the home project
        root = Path(project).resolve() if project else home()
        root.mkdir(parents=True, exist_ok=True)
        os.chdir(root)
        if not commands.code(setup, open_browser, carry_on, prompt, output_format, max_cost, resume, profile=profile,
                         images=image or [], message=message, headless=headless, reports_to=reports_to, approvals=approvals,
                         chat_name=name):
            raise typer.Exit(1)
        return
    if ctx.invoked_subcommand == "flow":
        # Flow lives in the home project (created if it isn't there yet), wherever it's started from
        root = Path(project).resolve() if project else home()
        root.mkdir(parents=True, exist_ok=True)
        os.chdir(root)
        return
    # Paths in the project's files are relative to it, so every command runs from there
    root = find_root(project)
    if not (root / PROJECT_FILE).is_file():
        if root != home():
            typer.echo(f"No Modulus project at {root}. Run `modulus example <folder>` to create one.")
            raise typer.Exit(1)
        # The home project is created the first time a command needs it
        root.mkdir(parents=True, exist_ok=True)
        commands.init_home(root, quiet=True)
    os.chdir(root)


@app.command()
def budget() -> None:
    """Show this month's spend, budget cap, and runs waiting on the budget."""
    if not commands.budget():
        raise typer.Exit(1)


@app.command()
def attach(session: str | None = typer.Argument(None, help="Session id or prefix (default: list live sessions and pick)"),
           read_only: bool = typer.Option(False, "--read-only", help="Only watch: no typing, no answering")) -> None:
    """Watch and drive a live chat session from another terminal (run it on the machine hosting the session)."""
    if not commands.attach(session, read_only=read_only):
        raise typer.Exit(1)


@app.command()
def guide(install_claude: bool = typer.Option(False, "--install-claude",
                                            help="Install a Claude Code skill that reads this guide (~/.claude/skills/modulus)"),
          remove_claude: bool = typer.Option(False, "--remove-claude", help="Remove that skill")) -> None:
    """Print the guide for agents that use Modulus: running, supervising and answering sessions."""
    if not commands.guide(install_claude=install_claude, remove_claude=remove_claude):
        raise typer.Exit(1)


@app.command()
def insights(since: float | None = typer.Option(None, "--since", help="Only sessions active in the last this many days"),
             until: float | None = typer.Option(None, "--until", help="Only sessions last active at least this many days ago (--since 14 --until 7: the week before last)"),
             session: str | None = typer.Option(None, "--session", "-s", help="One session (id or prefix)"),
             as_json: bool = typer.Option(False, "--json", help="Print the counts as JSON")) -> None:
    """Count what the agents did in this project's saved sessions, and the workarounds to tune away."""
    code = commands.insights(since=since, session=session, as_json=as_json, until=until)
    if code:
        raise typer.Exit(code)


@app.command()
def events(session: str | None = typer.Argument(None, help="Session id or prefix (default: the only live session, or the only one started in this folder)"),
           output: str | None = typer.Option(None, "--output", "-o", help="Append the lines to this file instead of printing them"),
           transcripts: bool = typer.Option(False, "--transcripts", help="Keep the ANSI transcripts in the first line"),
           list_only: bool = typer.Option(False, "--list", help="Print the live sessions as JSON lines and exit")) -> None:
    """Print a live chat session's events as JSON lines, for programs that supervise it."""
    code = commands.events(session, output=output, transcripts=transcripts, list_only=list_only)
    if code:
        raise typer.Exit(code)


@app.command()
def send(session: str = typer.Argument(..., help="Session id or prefix"),
         text: str | None = typer.Argument(None, help="The message, or a command like '/budget off'"),
         task: int | None = typer.Option(None, "--task", "-t", help="The task's number (default: the one on screen)"),
         message_id: str | None = typer.Option(None, "--id", help="The message's id (default: a new one): with the same id it runs once, however often it's sent"),
         status: str | None = typer.Option(None, "--status", help="Print how the message with this id stands, instead of sending one"),
         priority: str | None = typer.Option(None, "--priority", help="next (or now): before other messages that wait, after the person's; idle: once nothing else waits"),
         withdraw: str | None = typer.Option(None, "--withdraw", help="Take back the message with this id, if it still waits")) -> None:
    """Send a live chat session a message or a command, as if typed there; it never answers an open question."""
    if sum(given is not None for given in (text, status, withdraw)) != 1:
        raise typer.BadParameter("give the message to send, or --status or --withdraw with the id of one")
    if text is None:
        code = commands.message_status(session, status or withdraw or "", withdraw=withdraw is not None)
    else:
        code = commands.send(session, text, task=task, message_id=message_id, priority=priority)
    if code:
        raise typer.Exit(code)


@app.command()
def start(text: str | None = typer.Argument(None, help="The first message: the task to start on"),
          folder: str | None = typer.Option(None, "--folder", "-C", help="The repository to work in (default: this folder)"),
          profile: str | None = typer.Option(None, "--profile", help="Use a [profile.<name>] from modulus.toml")) -> None:
    """Start the code agent's chat in the background, without a terminal, and print its session as JSON. Supervise it
    with events, answer and send; attach to watch it; end it with stop."""
    code = commands.start(text, folder=folder, profile=profile)
    if code:
        raise typer.Exit(code)


@app.command()
def mcp() -> None:
    """Serve the session commands (start, events, answer, send, stop) as an MCP server over stdio, for agents
    like Claude Code: claude mcp add modulus -- modulus mcp"""
    import importlib
    importlib.import_module("modulus.cli.commands.mcp_server").serve()


@app.command()
def stop(session: str | None = typer.Argument(None, help="Session id or prefix (default: the only live session, "
                                              "or the only one started in this folder)")) -> None:
    """End a live chat session the way /quit does: running requests are paused, so --resume carries them on."""
    code = commands.stop(session)
    if code:
        raise typer.Exit(code)


@app.command()
def answer(session: str = typer.Argument(..., help="Session id or prefix"),
           question: str | None = typer.Argument(None, help="The question's id (from `modulus events`); "
                                                 "leave out to list the pending questions"),
           text: str | None = typer.Argument(None, help="The answer: a choice's number, a choice, or your own words")) -> None:
    """Answer a live chat session's question or approval by its id."""
    code = commands.answer_question(session, question, text)
    if code:
        raise typer.Exit(code)


@app.command(hidden=True, context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def init() -> None:
    """Removed: see `modulus update`."""
    typer.echo("`modulus init` is gone: the home project is created the first time you use Modulus. "
               "Run `modulus update` to bring it up to date, or `modulus example <folder>` for an example project.")
    raise typer.Exit(1)


@app.command()
def update(ctx: typer.Context,
           ollama: str | None = typer.Option(None, help="The Ollama server Modulus Flow uses, e.g. http://192.168.1.10:11434"),
           home_only: bool = typer.Option(False, "--home-only", help="Only update the home project's files, not Modulus itself"),
           reset_home: bool = typer.Option(False, "--reset-home", help="Replace the home project's files with this version's, losing your edits to them")) -> None:
    """Upgrade Modulus, then bring the home project (~/.modulus) up to date, keeping your edits and modulus.toml."""
    if not commands.update(Path(ctx.obj).resolve() if ctx.obj else None, ollama_url=ollama,
                           reset_home=reset_home, home_only=home_only):
        raise typer.Exit(1)


@app.command()
def example(directory: str = typer.Argument(..., help="Where to create it")) -> None:
    """Create a project in a folder with a working example: a researcher, analyst and verifier in a loop."""
    commands.create_example(directory)


@app.command()
def new(name: str = typer.Argument(..., help="The new flow's name"),
        description: str = typer.Option("", help="One line: what it's for")) -> None:
    """Create an empty flow, then build it with `modulus config <name>` (or `modulus flow`)."""
    if not commands.new_flow(name, description):
        raise typer.Exit(1)
    typer.echo(f"  modulus config {name}   to build it as node graphs")


@app.command()
def verify(flow: str | None = typer.Argument(None, help="Check only the files this flow uses (default: the whole project)"),
           online: bool = typer.Option(False, help="Also check that Ollama servers are reachable and models are pulled")) -> None:
    """Check every agent and flow in the project, or one flow and what it uses."""
    if not commands.verify(online, flow):
        raise typer.Exit(1)


@app.command()
def install(pack: str | None = typer.Argument(None, help="Pack name, optionally with @version (default: install all from modulus.lock)")) -> None:
    """Install a pack into packs/<name>/, or restore all packs pinned in modulus.lock."""
    if not commands.install(pack):
        raise typer.Exit(1)


@app.command()
def remove(name: str = typer.Argument(..., help="Pack name to remove")) -> None:
    """Remove an installed pack from packs/<name>/, modulus.toml and modulus.lock."""
    if not commands.remove(name):
        raise typer.Exit(1)


pack_app = typer.Typer(help="Manage and configure installed packs.")
app.add_typer(pack_app, name="pack")


@pack_app.command("setup")
def pack_setup_cmd(name: str = typer.Argument(..., help="Installed pack name")) -> None:
    """Run an installed pack's setup hook (packs/<name>/setup.py)."""
    if not commands.pack_setup(name):
        raise typer.Exit(1)

@app.command()
def flow(setup: bool = typer.Option(False, "--setup", help="Ask the setup questions again: providers, keys and models"),
         open_browser: bool = typer.Option(False, "--open/--no-open", help="Also open the chat page in a browser"),
         carry_on: bool = typer.Option(False, "--continue", "-c", help="Carry on the last conversation in this folder"),
         resume: str | None = typer.Option(None, "--resume", "-r", help="Resume a conversation by session id (or 'pick' to choose)"),
         prompt: str | None = typer.Option(None, "--print", "-p", help="Run one request without a chat and print "
                                              "the answer (text piped in is added to it)"),
         output_format: str = typer.Option("text", "--output-format", help="With -p: text or json"),
         max_cost: float | None = typer.Option(None, "--max-cost", callback=_an_amount, help="With -p: the most the request may cost, "
                                                  "in dollars")) -> None:
    """Open Modulus Flow to design, build and optimize Modulus applications. The first time, it asks which providers and models to use."""
    if not commands.flow(setup, open_browser, carry_on, prompt, output_format, max_cost, resume):
        raise typer.Exit(1)


@app.command(name="eval")
def eval_(file: str = typer.Argument(..., help="The eval file (TOML), relative to the folder you're in, or the name "
                                              "of one in its evals/ folder"),
          case: list[str] = typer.Option([], "--case", help="Only this case (repeatable)"),
          runs: int = typer.Option(1, "--runs", help="Run each case this many times"),
          max_cost: float | None = typer.Option(None, "--max-cost", help="The most each case may cost, in dollars "
                                                   "(default: the eval's max_cost, else $2)"),
          max_total_cost: float | None = typer.Option(None, "--max-total-cost", help="Total budget cap for the whole "
                                                      "eval run, in dollars (required with --auto)"),
          compare_last: bool = typer.Option(True, "--compare/--no-compare", help="Compare with the last saved run"),
          baseline: str | None = typer.Option(None, "--baseline", help="Compare with this saved results file instead"),
          output_format: str = typer.Option("text", "--output-format", help="text or json"),
          profile: str | None = typer.Option(None, "--profile", help="Use a [profile.<name>] from modulus.toml"),
          scoreboard: bool = typer.Option(False, "--scoreboard", help="Print each profile's newest results as a "
                                          "table instead of running"),
          draft: bool = typer.Option(False, "--draft", help="Draft eval cases into FILE from failed runs/crashes "
                                     "(writes draft = true; never runs automatically)"),
          source: str = typer.Option("all", "--source", help="With --draft: all, runs, or crashes"),
          limit: int = typer.Option(10, "--limit", help="With --draft: max number of cases to draft"),
          flow: str | None = typer.Option(None, "--flow", help="With --draft: target flow name"),
          auto: bool = typer.Option(False, "--auto", help="Opt-in automatic eval run (requires --max-total-cost)")) -> None:
    """Run an eval's cases through its flow, check the answers, and compare with the last run."""
    if scoreboard:
        if not commands.eval_scoreboard(file):
            raise typer.Exit(1)
        return
    if draft:
        if not commands.eval_draft_command(file, source=source, limit=limit, flow=flow, max_cost=max_cost,
                                           max_total_cost=max_total_cost, auto=auto, output_format=output_format,
                                           profile=profile):
            raise typer.Exit(1)
        return
    if not commands.eval_command(file, case, runs, max_cost, compare_last, baseline, output_format,
                                 profile=profile, max_total_cost=max_total_cost, auto=auto):
        raise typer.Exit(1)


@app.command(name="pr")
def pr_cmd(ctx: typer.Context,
           pr: str | None = typer.Argument(None, help="PR number or URL (default: current branch's PR)"),
           repo: str | None = typer.Option(None, "--repo", "-R", help="GitHub repository (OWNER/REPO)"),
           fix: bool = typer.Option(False, "--fix", help="Run the code agent to fix failing CI checks locally"),
           push: bool = typer.Option(False, "--push", help="With --fix: prompt for explicit confirmation before pushing "
                                     "(never merges)"),
           max_cost: float | None = typer.Option(None, "--max-cost", help="With --fix: max cost in dollars"),
           profile: str | None = typer.Option(None, "--profile", help="With --fix: use a [profile.<name>] from modulus.toml"),
           log_lines: int = typer.Option(200, "--log-lines", help="Max tail lines per failing CI check log"),
           output_format: str = typer.Option("text", "--output-format", help="text or json")) -> None:
    """Inspect a GitHub pull request's failing checks, optionally fix locally, and push only with explicit confirmation (never merges)."""
    if not commands.pr_command(pr, repo=repo, fix=fix, push=push, max_cost=max_cost, profile=profile,
                               log_lines=log_lines, output_format=output_format, project=ctx.obj):
        raise typer.Exit(1)


@app.command()
def apply(deployment: str | None = typer.Argument(None, help="Only this flow")) -> None:
    """Update running flows from the files on disk, without restarting them (pulling any new models).
    With none running, pull the Ollama models the agents use."""
    if not commands.apply(deployment):
        raise typer.Exit(1)


@app.command()
def run(
    deployment: str | None = typer.Argument(None, help="The flow to run (default: choose from those with triggers)"),
    all_: bool = typer.Option(False, "--all", help="Run every flow with triggers"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the flow's chat pages in a browser"),
    pull: bool = typer.Option(True, "--pull/--no-pull", help="Pull missing Ollama models first"),
    prompt: str | None = typer.Option(None, "--print", "-p", help="Send one request, print the answer and exit "
                                         "(text piped in is added to it)"),
    output_format: str = typer.Option("text", "--output-format", help="With -p: text or json"),
    max_cost: float | None = typer.Option(None, "--max-cost", callback=_an_amount,
                                          help="With -p: the most the request may cost, in dollars"),
    carry_on: bool = typer.Option(False, "--continue", "-c", help="Carry on the last conversation with this "
                                  "flow in this folder"),
    resume: str | None = typer.Option(None, "--resume", "-r", help="Resume a conversation by session id (or 'pick' to choose)"),
    setup: bool = typer.Option(False, "--setup", help="Ask the project's setup questions ([setup] in modulus.toml) again"),
    profile: str | None = typer.Option(None, "--profile", help="Use a [profile.<name>] from modulus.toml"),
    image: list[str] | None = typer.Option(None, "--image", help="With -p: attach an image file (repeatable)"),
    message: str | None = typer.Option(None, "--message", "-m", help="Start the terminal chat with this message, "
                                       "as if typed"),
    reports_to: str | None = typer.Option(None, "--reports-to", help="The live session (id or prefix) the terminal "
                                          "chat is a worker of"),
    name: str | None = typer.Option(None, "--name", help="What other sessions and commands may call the terminal chat in "
                                    "place of its id, like worker-b"),
    approvals: str | None = typer.Option(None, "--approvals", help="How actions are approved in this session, as "
                                         "/approvals sets it in the flow's chat (the code agent: ask, auto or allow)"),
) -> None:
    """Run a flow: serve its triggers (API endpoints, chat pages, Discord, ...) and chat in the terminal.
    With -p, send it one request and print the answer."""
    if not commands.run(deployment, open_browser, pull, all_, prompt=prompt, output_format=output_format,
                        max_cost=max_cost, carry_on=carry_on, setup=setup, resume_session=resume, profile=profile, images=image or [],
                        message=message, reports_to=reports_to, approvals=approvals, chat_name=name):
        raise typer.Exit(1)


@app.command(name="runs")
def runs_command(deployment: str | None = typer.Argument(None, help="Only this flow's runs (or a run's id, to show it)"),
                 run: str | None = typer.Argument(None, help="Show this run: its id, or its number in the list"),
                 all_: bool = typer.Option(False, "--all", help="Finished runs too"),
                 failed: bool = typer.Option(False, "--failed", help="Only runs that failed"),
                 output_format: str = typer.Option("text", "--output-format", help="With a run: text or json"),
                 delete: bool = typer.Option(False, "--delete", help="Delete the run named, or the flow's listed runs"),
                 export_test: Path | None = typer.Option(None, "--export-test", help="Export a scrubbed run record and replay test stub to this folder")) -> None:
    """List the runs kept: unfinished ones to resume (paused, failed, cut off), or all with --all. With an id, show one."""
    if not commands.runs(deployment, run, all_, failed, output_format, delete, export_test):
        raise typer.Exit(1)


@app.command()
def replay(run: str = typer.Argument(..., help="The run's id (or the start of it), from `modulus runs --all`"),
           deployment: str | None = typer.Option(None, "--flow", help="The flow the run is in")) -> None:
    """Run a kept run's request again with the files as they are now, and show the old and new answers."""
    if not commands.replay(run, deployment):
        raise typer.Exit(1)


@app.command()
def resume(deployment: str | None = typer.Argument(None, help="The flow (default: choose from a list)"),
           run: str | None = typer.Argument(None, help="Which run: its number in `modulus runs`, or its id (default: the latest)"),
           max_cost: float | None = typer.Option(None, "--max-cost", callback=_an_amount, help="The most the whole run may cost, in dollars, with "
                                                 "what it spent before (default: the limit it had)")) -> None:
    """Carry on with a paused, failed or cut-off run from the step it was on."""
    if not commands.resume(deployment, run, max_cost):
        raise typer.Exit(1)


@app.command()
def show() -> None:
    """List the project's agents and flows."""
    commands.show()

@app.command()
def config(
    deployment: str | None = typer.Argument(None, help="The flow to work on (default: choose from a list)"),
    all_: bool = typer.Option(False, "--all", help="Show every agent and flow in the sidebar"),
    port: int = typer.Option(4815, help="Port to serve the editor on (the next free one is used if it's taken)"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the editor in a browser"),
    host: str = typer.Option("127.0.0.1", help="Address to listen on. 0.0.0.0 makes the editor reachable from "
                                               "other machines (by IP address), and lets them edit the project"),
    allow_host: list[str] = typer.Option([], "--allow-host", help="Extra hostname to accept, e.g. drone.local "
                                                                  "(repeatable)"),
) -> None:
    """Edit a flow, the flows it runs and their agents as node graphs in the browser."""
    commands.config(port, open_browser, host, allow_host, deployment, all_)

skill_app = typer.Typer(help="Install, list, update and remove skills.")
app.add_typer(skill_app, name="skill")


@skill_app.command("add")
def skill_add_cmd(
    ctx: typer.Context,
    source: str = typer.Argument(..., help="GitHub shorthand (owner/repo[/path]), git URL, or local folder"),
    skill: str | None = typer.Option(None, "--skill", "-s", help="Which skill to install when the source has several"),
    project: bool = typer.Option(False, "--project", help="Install into this project's skills/ (or .modulus/skills/) instead of ~/.modulus/skills/"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Install without asking for confirmation"),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite an existing skill of the same name"),
    allow_risky: bool = typer.Option(False, "--allow-risky", help="Allow installing a skill even when high-severity security findings are detected"),
) -> None:
    """Fetch a skill, audit it for prompt injection and malicious patterns, and install it."""
    project_opt = ctx.parent.obj if ctx.parent else None
    if not commands.skill_add(
        source, skill_name=skill, use_project=project, yes=yes, force=force, allow_risky=allow_risky, project_opt=project_opt,
    ):
        raise typer.Exit(1)


@skill_app.command("list")
def skill_list_cmd(ctx: typer.Context) -> None:
    """List installed skills and where they came from."""
    project_opt = ctx.parent.obj if ctx.parent else None
    if not commands.skill_list(project_opt=project_opt):
        raise typer.Exit(1)


@skill_app.command("remove")
def skill_remove_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="The skill's name"),
    project: bool = typer.Option(False, "--project", help="Remove from this project's skills/ (or .modulus/skills/) instead of ~/.modulus/skills/"),
) -> None:
    """Remove an installed skill."""
    project_opt = ctx.parent.obj if ctx.parent else None
    if not commands.skill_remove(name, use_project=project, project_opt=project_opt):
        raise typer.Exit(1)


@skill_app.command("update")
def skill_update_cmd(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Only this skill (default: every tracked skill)"),
    project: bool = typer.Option(False, "--project", help="Update skills in this project's skills/ (or .modulus/skills/) instead of ~/.modulus/skills/"),
    allow_risky: bool = typer.Option(False, "--allow-risky", help="Allow updating a skill even when high-severity security findings are detected"),
) -> None:
    """Re-fetch and update installed skills from their recorded source."""
    project_opt = ctx.parent.obj if ctx.parent else None
    if not commands.skill_update(name, use_project=project, allow_risky=allow_risky, project_opt=project_opt):
        raise typer.Exit(1)


@skill_app.command("verify")
def skill_verify_cmd(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Only this skill (default: every installed skill)"),
    project: bool = typer.Option(False, "--project", help="Check a skill in this project's skills/ (or .modulus/skills/) instead of ~/.modulus/skills/"),
) -> None:
    """Audit installed skills for prompt injection, hidden text, and malicious patterns."""
    project_opt = ctx.parent.obj if ctx.parent else None
    if not commands.skill_verify(name, use_project=project, project_opt=project_opt):
        raise typer.Exit(1)
