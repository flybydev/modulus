import errno
import signal
import webbrowser
from pathlib import Path

from colorama import Fore, Style, init as colorama_init

from modulus.editor.server import serve

colorama_init()

CONFIG_FILE = "modulus.toml"


def config(port: int = 4815, open_browser: bool = True, host: str = "127.0.0.1", allow_hosts=()):
    config_path = Path(CONFIG_FILE)
    if not config_path.exists():
        print(f"No {CONFIG_FILE} in this directory. Run `modulus init` first.")
        return

    # Fall forward to the next free port if the default is taken
    for candidate in range(port, port + 20):
        try:
            server = serve(config_path, candidate, host, allow_hosts)
            break
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
    else:
        print(f"{Fore.RED}No free port between {port} and {port + 19}{Style.RESET_ALL}")
        return

    port = server.server_address[1]
    url = f"http://localhost:{port}"
    print(f"Editing {config_path.resolve()}")
    print(f"{Fore.GREEN}Node editor running at {url}{Style.RESET_ALL}  (Ctrl+C to stop)")
    if host not in ("127.0.0.1", "localhost", "::1"):
        for address in _network_addresses():
            print(f"  from other machines: http://{address}:{port}")
        print(f"{Fore.YELLOW}  Anyone who can reach this machine can edit {CONFIG_FILE} and start or stop "
              f"the deployment.{Style.RESET_ALL}")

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
        # Don't leave a `modulus run` started from the editor running in the background
        server.runner.stop()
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
