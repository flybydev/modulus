# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Work shared between sessions. Start with `escalate.py`, which decides who handles a message, and `job.py`, what a
coordinator keeps of its job. `rex.py` opens the panes its workers run in, and `sessions.py` sends them messages.
"""
