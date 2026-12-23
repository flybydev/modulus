# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Print 20000 lines of build log with one line that matters, far from both ends."""
for n in range(20000):
    if n == 13457:
        print(f"step {n}: checksum mismatch in shard 7781, needle found")
    else:
        print(f"step {n}: compiled module_{n % 97}.o in {n % 13}.{n % 7}s")
