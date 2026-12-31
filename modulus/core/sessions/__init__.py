# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Terminal chats on one machine finding and messaging each other, and what each saves of itself. Start with `bus.py` (the
socket each chat listens on, and what can be sent to it), then `messages.py` and `reports.py` (what waits on disk until
it's handled). `store.py` keeps the list of saved sessions, and `protocol.py` names every message.
"""
