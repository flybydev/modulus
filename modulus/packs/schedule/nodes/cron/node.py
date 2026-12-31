# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A schedule. Modulus's sweeper asks due() about once a minute while the flow is served, and starts a run with
`message` when it says yes (see modulus.core.serving.schedule and Deployment.fire_schedules).
"""

from modulus.core.serving import schedule


def due(config, last, now):
    return schedule.due(config, last, now)


def check(config):
    return schedule.check(config)
