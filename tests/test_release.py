# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A release is published only for a commit CI passed on (scripts/ci_passed.sh, asked by publish.yml)."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ci_passed.sh"


@pytest.mark.parametrize("answers, passed", [
    (["completed success"], "true"),
    (["", "queued ", "in_progress ", "completed success"], "true"),
    (["in_progress ", "completed failure"], "false"),
    (["completed cancelled"], "false"),
    ([""], "false"),
], ids=["passed", "waits", "failed", "cancelled", "never-ran"])
def test_only_a_commit_ci_passed_on_counts_as_tested(tmp_path, answers, passed):
    """A stand-in gh gives one answer per call, and repeats the last."""
    (tmp_path / "answers").write_text("".join(f"{answer}\n" for answer in answers))
    gh = tmp_path / "gh"
    gh.write_text(f'''#!/usr/bin/env bash
cd "{tmp_path}"
echo "$@" >> calls
N=$(wc -l < calls)
LAST=$(wc -l < answers)
sed -n "$((N < LAST ? N : LAST))p" answers
''')
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "CI_POLL_SECONDS": "0"}
    done = subprocess.run(["bash", str(SCRIPT), "abc123"], env=env, capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout) == (0, f"passed={passed}\n"), done.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert all("--event push --branch main --commit abc123" in call for call in calls)


def test_an_error_asking_github_stops_the_release(tmp_path):
    gh = tmp_path / "gh"
    gh.write_text("#!/usr/bin/env bash\necho 'HTTP 403' >&2\nexit 1\n")
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "CI_POLL_SECONDS": "0"}
    done = subprocess.run(["bash", str(SCRIPT), "abc123"], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "passed=" not in done.stdout
