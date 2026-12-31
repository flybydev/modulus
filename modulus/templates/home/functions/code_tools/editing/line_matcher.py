# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Which lines a regular expression matches, with a time limit. Some patterns take years on one line ((a+)+$), and nothing
in this process can stop Python's `re` once it has started. So a line is only matched here when the pattern can't take
long on one of its length, and otherwise in a process that ends itself: this file run as a program, which is why it
imports nothing but the standard library.
"""
import json
import re
import resource
import signal
import subprocess
import sys
import time

# How long the lines given at once may take
SLOW_SECONDS = 10
# How many steps a line may take in this process (about a tenth of a second)
QUICK_STEPS = 10_000_000


class TooSlow(Exception):
    pass


def matches(regex: re.Pattern, line: str) -> bool:
    """Whether a line matches without its Windows ending, or with it when the pattern asks for that."""
    return bool(regex.search(line.removesuffix("\r")) or (r"\r" in regex.pattern and regex.search(line)))


def quick_length(regex: re.Pattern) -> int:
    """
    The longest line the pattern surely takes few steps on. At worst each repeat, and the place the match starts at, is
    tried at every length, and each choice doubles that. A repeated group can take any number of steps.
    """
    backreferences = len(re.findall(r"\\[1-9]|\(\?P=", regex.pattern))
    plain = re.sub(r"\\.", "a", regex.pattern, flags=re.DOTALL)
    if re.search(r"\)[*+{]|\(\?#", plain) or regex.flags & re.VERBOSE:
        return 0
    plain = plain.replace("(?", "(")
    choices = plain.count("?") + plain.count("|")
    repeats = plain.count("*") + plain.count("+") + plain.count("{") + backreferences
    return int((QUICK_STEPS / 2 ** min(choices, 100)) ** (1 / (repeats + 1)))


class LineMatcher:
    """Use as a context manager, which ends the process it may have started."""

    def __init__(self, regex: re.Pattern):
        self.regex = regex
        self.quick = quick_length(regex)
        self._process: subprocess.Popen[str] | None = None

    def __enter__(self) -> "LineMatcher":
        return self

    def __exit__(self, *_: object) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.communicate()

    def matching(self, lines: list[str]) -> list[int]:
        """The indexes of the lines that match. Raises TooSlow when that takes over SLOW_SECONDS."""
        end = time.monotonic() + SLOW_SECONDS
        found, long = [], []
        for n, line in enumerate(lines):
            if len(line) > self.quick:
                long.append(n)
            elif matches(self.regex, line):
                found.append(n)
            if n % 100 == 0 and time.monotonic() > end:
                raise TooSlow
        if long:
            found = sorted(found + [long[n] for n in self._elsewhere([lines[n] for n in long])])
        return found

    def _elsewhere(self, lines: list[str]) -> list[int]:
        if self._process is None:
            self._process = subprocess.Popen([sys.executable, "-I", "-S", __file__], stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8")
        process = self._process
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(json.dumps([self.regex.pattern, self.regex.flags, SLOW_SECONDS, lines]) + "\n")
            process.stdin.flush()
            answer = process.stdout.readline()
        except BrokenPipeError:
            answer = ""
        if answer:
            return json.loads(answer)
        if process.wait() in (-signal.SIGALRM, -signal.SIGXCPU):
            raise TooSlow
        raise RuntimeError(f"the process that matches long lines ended with exit code {process.returncode}")


def _limit_cpu(seconds: float) -> None:
    """End this process once it has used that much more of the CPU, should the timer not have ended it."""
    signal.signal(signal.SIGXCPU, signal.SIG_DFL)
    used = resource.getrusage(resource.RUSAGE_SELF)
    limit, most = int(used.ru_utime + used.ru_stime + seconds) + 2, resource.getrlimit(resource.RLIMIT_CPU)[1]
    resource.setrlimit(resource.RLIMIT_CPU, (limit if most == resource.RLIM_INFINITY else min(limit, most), most))


def main() -> None:
    # Ends the process even in the middle of a match, also when the one that asked is gone
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGALRM])
    for request in sys.stdin:
        pattern, flags, seconds, lines = json.loads(request)
        _limit_cpu(seconds)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        regex = re.compile(pattern, flags)
        found = [n for n, line in enumerate(lines) if matches(regex, line)]
        signal.setitimer(signal.ITIMER_REAL, 0)
        print(json.dumps(found), flush=True)


if __name__ == "__main__":
    main()
