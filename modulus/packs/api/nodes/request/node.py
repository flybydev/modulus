# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A JSON endpoint. Modulus serves it itself (POST <path> on its port, the body as the run's input),
so it has no routes of its own here.
"""


def routes(config, ctx):
    return []
