# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus runs` and `modulus resume`: runs that were paused, failed, or cut off (see modulus.core.runs)."""
import time
from pathlib import Path
from typing import Optional

from colorama import Fore, Style

from modulus.cli.pick import choose_deployment
from modulus.core.project import load_project
from modulus.core.runs import RunStore


def runs(deployment: Optional[str] = None) -> bool:
    project = load_project(".")
    names = [deployment] if deployment else sorted(project.deployments)
    found = False
    for name in names:
        records = RunStore(Path("."), name).resumable()
        if not records:
            continue
        found = True
        print(f"{Fore.CYAN}{name}{Style.RESET_ALL}")
        for n, record in enumerate(records, 1):
            info = record.describe()
            when = time.strftime("%b %d %H:%M", time.localtime(info["started"] or 0))
            step = f" at {info['step']}" if info.get("step") else ""
            print(f"  {n}. {record.id[:8]}  {info['status']}{step}  {when}  {Style.DIM}{info['text'][:70]}{Style.RESET_ALL}")
    if not found:
        print("No unfinished runs" + (f" in {deployment}" if deployment else ""))
    else:
        print("modulus resume <deployment> [number or id] carries one on from where it stopped")
    return True


def resume(deployment: Optional[str] = None, run_id: Optional[str] = None) -> bool:
    """Carry on with a run from the step it was on, showing its progress like the terminal chat."""
    from modulus.core.live import LiveDeployment, ReloadError
    from modulus.core.resources.runtime.terminal import TerminalChat

    project = load_project(".")
    name = choose_deployment(project, deployment, "resume")
    if name is None:
        return False
    record = RunStore(Path("."), name).find(run_id)
    if record is None:
        print(f"{Fore.RED}No unfinished run {run_id or ''} in {name}: `modulus runs {name}` lists them{Style.RESET_ALL}")
        return False
    live = LiveDeployment(name, Path("."))
    try:
        live.start()
    except (ReloadError, ValueError) as e:
        print(f"{Fore.RED}Deployment {name} can't start: {e}{Style.RESET_ALL}")
        return False
    chat = TerminalChat(live, record.data["node"])
    event = chat.resume(record.id)
    return event is not None and event.error is None
