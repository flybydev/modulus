# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A request's change, from its first edit to its merge. `change_since.py` says what changed, `rewind.py` takes it back,
`commit_step.py` writes the commit message, `merge_step.py` decides what becomes of the change and commits it (start with that
one), and `land.py` merges it.
"""
