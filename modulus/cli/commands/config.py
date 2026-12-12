# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import errno
import signal
import sys
import webbrowser
from pathlib import Path

from colorama import Fore, Style
from colorama import init as colorama_init

from modulus.cli.pick import choose_deployment
from modulus.core.project import PROJECT_FILE, load_project
from modulus.editor.server import serve

colorama_init()


def config(port: int = 4815, open_browser: bool = True, host: str = "127.0.0.1", allow_hosts=(),
           deployment: str = None, everything: bool = False):
    """
    Serve the editor. It works on one deployment (one the user picks, unless it's named): the
    sidebar shows it, its flows and their agents, and the rest of the project is folded away.
    With `everything`, or a project without deployments, the sidebar shows every file.
    """
    if not Path(PROJECT_FILE).exists():
        print(f"No {PROJECT_FILE} in this directory. Run `modulus example <folder>` to create a project.")
        return
    focus = None
    project = load_project(".")
    if deployment is not None and deployment not in project.deployments and \
            f"deployments/{deployment}.toml" not in project.errors:
        # A new application: offer to start it, rather than only saying it doesn't exist
        from modulus.cli.commands.new import new_deployment
        if not sys.stdin.isatty():
            print(f"There's no deployment called {deployment}. Create it with: modulus new {deployment}")
            return
        try:
            answer = input(f"There's no deployment called {deployment}. Create it? [Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if answer not in ("", "y", "yes") or not new_deployment(deployment):
            return
        project = load_project(".")
    if not everything and (project.deployments or deployment):
        focus = choose_deployment(project, deployment, "config")
        if focus is None:
            return

    # Fall forward to the next free port if the default is taken
    for candidate in range(port, port + 20):
        try:
            server = serve(Path("."), candidate, host, allow_hosts, focus=focus)
            break
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
    else:
        print(f"{Fore.RED}No free port between {port} and {port + 19}{Style.RESET_ALL}")
        return

    port = server.server_address[1]
    url = f"http://localhost:{port}" + (f"/#deployment/{focus}" if focus else "")
    print(f"Editing {f'deployment {focus} in ' if focus else 'the project in '}{Path('.').resolve()}")
    print(f"{Fore.GREEN}Node editor running at {url}{Style.RESET_ALL}  (Ctrl+C to stop)")
    if host not in ("127.0.0.1", "localhost", "::1"):
        for address in _network_addresses():
            print(f"  from other machines: http://{address}:{port}")
        print(f"{Fore.YELLOW}  Anyone who can reach this machine can edit the project's files.{Style.RESET_ALL}")

    # Treat `kill` like Ctrl+C so the cleanup below still runs
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)

    if open_browser:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()


def _network_addresses():
    """This machine's IPv4 addresses (best effort), to show where the editor can be reached."""
    import socket
    addresses = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.add(info[4][0])
    except OSError:
        pass
    try:
        # The address used for outbound traffic; no packets are sent
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            addresses.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(a for a in addresses if not a.startswith("127."))
