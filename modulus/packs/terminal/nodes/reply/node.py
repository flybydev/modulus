# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The terminal chat's answer: what reaches this node is the reply the person chatting sees."""


def send(reply_to, message, config, ctx):
    ctx.answer(message)
