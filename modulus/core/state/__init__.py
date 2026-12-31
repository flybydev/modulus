# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What's kept between requests and shared between processes. Start with `store.py` (values with compare-and-swap), then
`leases.py`, which `locks.py` (flow steps) and `machine_lock.py` (every session on the machine) are built on.
`files.py` has what everything that shares plain files uses.
"""
