# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Prints what reaches it, for watching a flow's results in the terminal `modulus run` runs in."""


def send(reply_to, message, config, ctx):
    ctx.log(message)
