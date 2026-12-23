# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Write a small package where compute_total is defined once and used in four other files, with a test."""
from pathlib import Path

FILES = {
    "ledger/__init__.py": "",
    "ledger/core.py": "def compute_total(amounts):\n    return round(sum(a for a in amounts if a is not None), 2)\n",
    "ledger/report.py": "from ledger.core import compute_total\n\n\ndef line(name, amounts):\n    return f\"{name}: {compute_total(amounts)}\"\n",
    "ledger/invoice.py": "from ledger import core\n\n\ndef due(items):\n    return core.compute_total([i['price'] for i in items])\n",
    "ledger/budget.py": "from ledger.core import compute_total as total\n\n\ndef left(limit, spent):\n    return limit - total(spent)\n",
    "ledger/cli.py": "import sys\n\nfrom ledger.core import compute_total\n\nif __name__ == '__main__':\n    print(compute_total(float(a) for a in sys.argv[1:]))\n",
    "tests/test_ledger.py": ("from ledger import budget, invoice, report\n\n\ndef test_ledger():\n"
                             "    assert report.line('a', [1, None, 2.5]) == 'a: 3.5'\n"
                             "    assert invoice.due([{'price': 2}, {'price': 3}]) == 5\n"
                             "    assert budget.left(10, [1, 2]) == 7\n"),
}
for name, text in FILES.items():
    Path(name).parent.mkdir(parents=True, exist_ok=True)
    Path(name).write_text(text)
