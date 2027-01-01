# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Git work done for agents and flows: worktrees of their own, and bringing what they did back. Start with `flow_worktree.py`,
then `merging.py` and `merge_queue.py` (merges that wait for each other across sessions). `run.py` is how the rest of Modulus runs git;
`hunks.py` and `text_merge.py` work on the text of a change alone.
"""
