import errno
import signal
import webbrowser
from pathlib import Path

from colorama import Fore, Style, init as colorama_init

from modulus.editor.server import serve

colorama_init()

CONFIG_FILE = "modulus.toml"


def config(port: int = 4815, open_browser: bool = True):
    config_path = Path(CONFIG_FILE)
    if not config_path.exists():
        print(f"No {CONFIG_FILE} in this directory. Run `modulus init` first.")
        return

    # Fall forward to the next free port if the default is taken
    for candidate in range(port, port + 20):
        try:
            server = serve(config_path, candidate)
            break
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
    else:
        print(f"{Fore.RED}No free port between {port} and {port + 19}{Style.RESET_ALL}")
        return

    url = f"http://localhost:{server.server_address[1]}"
    print(f"Editing {config_path.resolve()}")
    print(f"{Fore.GREEN}Node editor running at {url}{Style.RESET_ALL}  (Ctrl+C to stop)")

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
