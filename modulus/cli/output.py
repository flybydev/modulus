# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the commands print the same way."""
from typing import Any, TextIO

from colorama import Fore, Style


def print_error(message: Any, file: TextIO | None = None) -> None:
    """Say in red why a command can't do what was asked. `file` is stderr when stdout is for a script to read."""
    print(f"{Fore.RED}{message}{Style.RESET_ALL}", file=file)
