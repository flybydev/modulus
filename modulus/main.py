# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import sys

import click

from modulus.cli import app
from modulus.core.crash import install_crash_handlers, record_crash


def main():
    install_crash_handlers()
    try:
        app()
    except (KeyboardInterrupt, SystemExit, click.exceptions.Exit):
        raise
    except Exception as exc:
        path = record_crash(type(exc), exc, exc.__traceback__)
        if path is not None:
            print(f"[modulus] crash log saved to {path}", file=sys.stderr)
        raise


if __name__ == "__main__":
    main()