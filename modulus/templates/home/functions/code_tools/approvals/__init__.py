# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Whether an action may go ahead, and who decides. Start with `permissions.py`: `permit` takes every action down the same
steps. The other modules are what those steps use: the saved rules, the classifier and what it's told, and the log.
"""
