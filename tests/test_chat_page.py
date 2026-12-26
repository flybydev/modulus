# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The web chat page's script (runtime/static/chat.js), its functions run in Node on progress events."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import modulus

CHAT_JS = Path(modulus.__file__).parent / "core/resources/runtime/static/chat.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node")

# Elements as [tag, class, ...children], which is all these functions make
DOM = """
class Node {
  constructor(tag) { this.tag = tag; this.className = ""; this.children = []; }
  setAttribute() {}
  append(...items) { this.children.push(...items); }
  toJSON() { return [this.tag, this.className, ...this.children]; }
}
const document = { createElement: tag => new Node(tag) };
"""


def page(script: str):
    """What `script` returns, run with the page's functions for progress."""
    source = CHAT_JS.read_text(encoding="utf-8")
    parts = [re.search(rf"^function {name}\(.*?^\}}", source, re.MULTILINE | re.DOTALL)
             for name in ("h", "timeline", "timelineItem", "trackProgress", "doing")]
    shown = re.search(r"^const TIMELINE_SHOWN = .*$", source, re.MULTILINE)
    assert all(parts) and shown
    code = "\n".join([DOM, shown.group(), *(p.group() for p in parts if p),
                      f"console.log(JSON.stringify((() => {{ {script} }})()));"])
    ran = subprocess.run([str(NODE), "-"], input=code, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


def test_the_script_parses():
    ran = subprocess.run([str(NODE), "--check", str(CHAT_JS)], capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr


def test_the_page_keeps_following_the_lead_while_a_background_helper_runs():
    lead = {"flow": "f", "step": "lead"}
    behind = {"flow": "f", "step": "explore", "agent": "explorer", "depth": 1, "helper": "h1", "background": True}
    ahead = {"flow": "f", "step": "explore", "agent": "explorer", "depth": 1, "helper": "h2"}
    inner = {**behind, "in_background": True}
    events = [{"event": "step", "agent": "code", **lead}, {"event": "step", **behind},
              {"event": "turn", "turn": 2, "max": 9, **lead},
              {"event": "tool", "name": "look", "arguments": "{}", **inner}, {"event": "step", **ahead},
              {"event": "step_done", **behind}, {"event": "step_done", **ahead}]
    followed, done, tools = page(f"""
        const progress = {{ steps: [], current: null }}, followed = [];
        for (const e of {json.dumps(events)}) {{
          trackProgress(progress, e);
          followed.push([progress.current?.step, progress.current?.helper || "", progress.current?.turn || 0]);
        }}
        return [followed, progress.steps.map(s => !!s.done), progress.steps.flatMap(s => s.tools)];""")
    assert followed == [["lead", "", 0], ["lead", "", 0], ["lead", "", 2], ["lead", "", 2], ["explore", "h2", 0],
                        ["explore", "h2", 0], ["lead", "", 2]]
    assert tools == []      # the lead didn't make the background helper's calls
    assert done == [False, True, True]


def test_a_tool_call_shows_with_and_without_a_purpose():
    where = {"flow": "f", "step": "lead"}
    events = [{"event": "step", "agent": "code", **where}]
    for purpose in ({"purpose": "Find the parser"}, {}):
        events += [{"event": "tool", "name": "look", "arguments": '{"path": "a.py"}', **purpose, **where},
                   {"event": "tool_done", "name": "look", "result": "found", **where}]
    # Waiting for a background helper: a tool and a summary, and no arguments
    events.append({"event": "tool", "tool": "delegate", "summary": "waiting for helper h1", **where})
    doing, items = page(f"""
        const progress = {{ steps: [], current: null }}, said = [];
        for (const e of {json.dumps(events)}) {{ trackProgress(progress, e); said.push(doing(progress.current)); }}
        return [said, timeline(progress.current).children];""")
    assert doing == ["is thinking…", "Find the parser…", "is thinking…", "is calling look…", "is thinking…",
                     "waiting for helper h1…"]
    assert [item[2:4] for item in items] == [
        [["span", "tl-purpose", "Find the parser"], ["span", "tl-args", 'look {"path": "a.py"}']],
        [["b", "", "look"], ["span", "tl-args", '{"path": "a.py"}']],
        [["span", "tl-purpose", "waiting for helper h1"], ["span", "tl-args", "delegate "]]]
    assert "undefined" not in json.dumps(items)
