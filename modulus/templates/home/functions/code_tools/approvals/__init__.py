# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Whether an action may go ahead, and who decides. Start with `permissions.py`: `permit` takes every action down the same
steps. The other modules are what those steps use:

- what's asked about (`actions.py`): paths and settings files (`paths.py`), files that may hold secrets, connections;
- the person's rules (`saved_rules.py`): which of them are too broad, what a delete needs, and /permissions' own part
  (`rule_commands.py`);
- the model that decides in the person's place (`classifier.py`), what it's told, and what its `avoid` leads to;
- the log of decisions.
"""
