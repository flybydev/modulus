# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Which runs still need a flow's worktree or branch: tidying up asks before it removes one."""

import json
import os
from collections.abc import Callable, Iterable
from typing import Any


class Runs:
    """
    The runs that name a worktree or a branch as theirs. Their files are read once, when first asked about, as the
    `record` they're made into (RunRecord, which this module can't import: runs.py removes worktrees itself).
    """

    def __init__(self, stores: Iterable[Any], record: Callable[[str, dict, Any], Any]):
        self._record = record
        self._stores = {str(getattr(store, "root", id(store))): store for store in stores if store is not None}
        # What each names, its status, and whether it says which commit is the snapshot
        self._found: list[tuple[set[str], str, bool]] | None = None
        self._unreadable = False

    def _read(self) -> list[tuple[set[str], str, bool]]:
        found: list[tuple[set[str], str, bool]] = []
        for store in self._stores.values():
            try:
                names = [name for name in store.list("runs/") if name.endswith(".json")]
            except OSError:
                self._unreadable = True
                continue
            for name in names:
                try:
                    entry = store.get(name)
                    data = json.loads(entry.data) if entry is not None else None
                except OSError:
                    self._unreadable = True
                    continue
                except ValueError:      # nothing can resume it either
                    continue
                if not isinstance(data, dict):
                    continue
                for left in (data.get("worktree"), data.get("kept_branch")):
                    if isinstance(left, dict):
                        named = {str(left["branch"])} if left.get("branch") else set()
                        named |= {os.path.realpath(left["path"])} if left.get("path") else set()
                        found.append((named, self._record(name, data, store).status, bool(left.get("base"))))
        return found

    def _any(self, wanted: tuple[str, ...], uses: Callable[[str, bool], bool]) -> bool:
        if self._found is None:
            self._found = self._read()
        return self._unreadable or any(named & set(wanted) and uses(status, based) for named, status, based in self._found)

    def at_work_on(self, *wanted: str) -> bool:
        """Whether a run that hasn't ended names one of `wanted`. Yes when a run can't be read."""
        return self._any(wanted, lambda status, _: status in ("running", "waiting"))

    def can_go_on_from(self, snapshot_only: str) -> bool:
        """
        Whether a run can still use this branch, which has only its snapshot. One that isn't done can be resumed on it,
        for as long as its record is kept (KEEP_DAYS and KEEP_RUNS in runs.py). A done one's next request carries on
        only from work beyond the snapshot (has_work), unless the record doesn't say which commit that is.
        """
        return self._any((snapshot_only,), lambda status, based: status != "done" or not based)
