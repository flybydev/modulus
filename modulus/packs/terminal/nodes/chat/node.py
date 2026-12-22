# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The terminal chat. Modulus runs it itself (`modulus run <flow>` chats in the terminal while the
flow's other triggers are served), so this module only says that the node takes over the terminal.
"""


def run(config, ctx):
    raise RuntimeError("the terminal chat is run by `modulus run`, not started on its own")
