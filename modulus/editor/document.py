# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Reads and writes the project's TOML files for the node editor, one block at a time.

The editor works with a list of blocks ([llm.qwen], [node.verifier], [agent], ...). Writing a new
list back is done as a line-level patch of the original file rather than a fresh dump, so
comments, banners, blank lines and key order survive: a block's header is only rewritten when
it is renamed, and a block's body is only re-rendered (through tomlkit, which keeps inline
comments) when one of its values actually changed.

Values cross the wire as JSON. Numbers and dates are sent as {"$toml": "<literal>"} so that
0.2 vs 0.20 or 8080 vs 8_080 come back exactly as written.
"""
import datetime
import re
from dataclasses import dataclass
from typing import Any

import tomlkit
from tomlkit.exceptions import ParseError

# Sections the editor manages in each kind of file, in the order new sections are placed in it
KIND_SECTIONS = {
    "agent": ("agent", "provider", "llm", "embedding", "memory", "tool"),
    "flow": ("flow", "node"),
    "project": ("vars",),
}
# Sections that are a single table ([agent], [flow], [vars]) rather than named blocks ([llm.qwen]).
# Their block's name is the section's own name.
SINGLETONS = {"agent": {"agent"}, "flow": {"flow"}, "project": {"vars"}}

BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass
class Block:
    section: str
    name: str            # the section itself for single-table sections ([agent], [vars])
    lead: int            # first line of the comments directly above the header
    header: int          # header line
    end: int             # one past the last line that belongs to the block's body


def format_key(key: str) -> str:
    return key if BARE_KEY.match(key) else tomlkit.dumps({key: 0}).split("=")[0].strip()


def header_text(path: list[str]) -> str:
    return "[" + ".".join(format_key(k) for k in path) + "]"


def _header_path(line: str) -> list[str] | None:
    """Return the dotted key path of a [table] header line, or None if it isn't one."""
    stripped = line.strip()
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    try:
        node: Any = tomlkit.parse(stripped)
    except ParseError:
        return None
    path = []
    while isinstance(node, dict) and len(node) == 1:
        key = next(iter(node))
        path.append(key)
        node = node[key]
    return path or None


def _scan(lines: list[str]) -> tuple[list[str], dict[int, list[str]]]:
    """
    Classify every line as 'blank', 'comment', 'header' or 'value' (multi-line values such as
    arrays and triple-quoted strings mark all of their lines as 'value'), and return the key
    paths of the header lines.
    """
    kinds = [""] * len(lines)
    headers: dict[int, list[str]] = {}
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            kinds[i] = "blank"
        elif stripped.startswith("#"):
            kinds[i] = "comment"
        elif (path := _header_path(stripped)) is not None:
            kinds[i] = "header"
            headers[i] = path
        else:
            # Grow the snippet until it parses, so continuation lines stay with their key
            j = i
            while j < len(lines):
                try:
                    tomlkit.parse("\n".join(lines[i:j + 1]))
                    break
                except ParseError:
                    j += 1
            j = min(j, len(lines) - 1)
            for k in range(i, j + 1):
                kinds[k] = "value"
            i = j
        i += 1
    return kinds, headers


def _block_key(path: list[str], kind: str) -> tuple[str, str] | None:
    if len(path) == 1 and path[0] in SINGLETONS[kind]:
        return (path[0], path[0])
    if len(path) == 2 and path[0] in KIND_SECTIONS[kind] and path[0] not in SINGLETONS[kind]:
        return (path[0], path[1])
    return None


def _block_path(section: str, name: str, kind: str) -> list[str]:
    return [section] if section in SINGLETONS[kind] else [section, name]


def find_blocks(lines: list[str], kind: str) -> list[Block]:
    kinds, headers = _scan(lines)
    header_lines = sorted(headers)
    blocks: list[Block] = []

    for idx, h in enumerate(header_lines):
        key = _block_key(headers[h], kind)
        if key is None:
            continue

        # The block runs until the next header that isn't one of its own sub-tables ([node.s.x])
        boundary = len(lines)
        for nxt in header_lines[idx + 1:]:
            if headers[nxt][:len(headers[h])] != headers[h]:
                boundary = nxt
                break

        # Trailing comment groups that are separated from the body by a blank line introduce
        # whatever comes next, so they don't belong to this block
        end = boundary
        while end > h + 1:
            if kinds[end - 1] == "blank":
                end -= 1
                continue
            if kinds[end - 1] == "comment":
                group = end
                while group - 1 > h and kinds[group - 1] == "comment":
                    group -= 1
                if kinds[group - 1] == "blank":
                    end = group
                    continue
            break

        lead = h
        while lead > 0 and kinds[lead - 1] == "comment":
            lead -= 1

        blocks.append(Block(section=key[0], name=key[1], lead=lead, header=h, end=end))

    return blocks


# ----------------------------
# JSON <-> TOML values
# ----------------------------

def to_json(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, datetime.date, datetime.time)):
        literal = value.as_string() if hasattr(value, "as_string") else tomlkit.item(value).as_string()
        return {"$toml": literal.strip()}
    if isinstance(value, str):
        return str(value)
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_json(v) for v in value]
    return str(value)


def to_item(value: Any) -> Any:
    """Turn a JSON value from the editor into a tomlkit item (dicts become inline tables)."""
    if isinstance(value, dict) and set(value) == {"$toml"}:
        return tomlkit.parse("v = " + str(value["$toml"]).strip())["v"]
    if isinstance(value, dict):
        # Rendered by hand to match the `{ key = "value" }` spacing used in modulus.toml files
        pairs = ", ".join(f"{format_key(k)} = {to_item(v).as_string()}" for k, v in value.items())
        return tomlkit.parse("v = " + ("{ " + pairs + " }" if pairs else "{}"))["v"]
    if isinstance(value, list):
        array = tomlkit.array()
        for v in value:
            array.append(to_item(v))
        # A list of tables (a step's routes) reads best one per line
        if any(isinstance(v, dict) and set(v) != {"$toml"} for v in value):
            array.multiline(True)
        return array
    if isinstance(value, str) and "\n" in value:
        return tomlkit.string(value, multiline=True)
    return tomlkit.item(value)


def _plain(value: Any) -> Any:
    item = to_item(value)
    return item.unwrap() if hasattr(item, "unwrap") else item


# ----------------------------
# Reading
# ----------------------------

def _block_table(block_text: str, section: str, name: str, kind: str):
    doc = tomlkit.parse(block_text)
    return doc, (doc[section] if section in SINGLETONS[kind] else doc[section][name])


def read_blocks(text: str, kind: str) -> list[dict[str, Any]]:
    """Parse the file into editor blocks. Raises ParseError if the file isn't valid TOML."""
    tomlkit.parse(text)
    lines = text.splitlines()
    result = []
    for block in find_blocks(lines, kind):
        _, table = _block_table("\n".join(lines[block.header:block.end]), block.section, block.name, kind)
        values = {str(k): to_json(v) for k, v in table.items()}
        result.append({"section": block.section, "name": block.name, "values": values})
    return result


# ----------------------------
# Writing
# ----------------------------

def _collapse_blanks(lines: list[str], at: int) -> None:
    """Leave at most one blank line around index `at` after lines were removed there."""
    while 0 < at < len(lines) and not lines[at].strip() and not lines[at - 1].strip():
        del lines[at]
    while lines and not lines[0].strip():
        del lines[0]


def _find(lines: list[str], section: str, name: str, kind: str) -> Block | None:
    return next((b for b in find_blocks(lines, kind) if b.section == section and b.name == name), None)


def _rename(lines: list[str], section: str, old: str, new: str, kind: str) -> None:
    block = _find(lines, section, old, kind)
    if block is None:
        return
    _, headers = _scan(lines[block.header:block.end])
    for offset, path in headers.items():
        i = block.header + offset
        if path[:2] != [section, old]:
            continue
        indent = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
        close = lines[i].rfind("]")
        lines[i] = indent + header_text([section, new] + path[2:]) + lines[i][close + 1:]


def _delete(lines: list[str], block: Block, blocks: list[Block]) -> None:
    # Comments directly above the header describe this block, unless it's the first block of
    # its section, where they're usually the section banner
    previous = [b for b in blocks if b.end <= block.lead]
    start = block.lead if previous and previous[-1].section == block.section else block.header
    del lines[start:block.end]
    _collapse_blanks(lines, start)


def _update(lines: list[str], block: Block, values: dict[str, Any], kind: str) -> None:
    doc, table = _block_table("\n".join(lines[block.header:block.end]), block.section, block.name, kind)
    current = table.unwrap()
    changed = False

    for key in list(current):
        if key not in values:
            del table[key]
            changed = True

    for key, value in values.items():
        if key not in current or current[key] != _plain(value):
            table[key] = to_item(value)
            changed = True

    if changed:
        lines[block.header:block.end] = tomlkit.dumps(doc).rstrip("\n").split("\n")


def _insert(lines: list[str], section: str, name: str, values: dict[str, Any], kind: str) -> None:
    body = tomlkit.document()
    for key, value in values.items():
        body[key] = to_item(value)
    body_text = tomlkit.dumps(body).rstrip("\n")
    new_lines = [header_text(_block_path(section, name, kind))] + (body_text.split("\n") if body_text else [])

    sections = KIND_SECTIONS[kind]
    blocks = find_blocks(lines, kind)
    same = [b for b in blocks if b.section == section]
    rank = sections.index(section)
    later = [b for b in blocks if sections.index(b.section) > rank]

    if same:
        at = same[-1].end
    elif later:
        at = later[0].lead
    else:
        at = len(lines)

    if at > 0 and lines[at - 1].strip():
        new_lines.insert(0, "")
    if at < len(lines) and lines[at].strip():
        new_lines.append("")
    lines[at:at] = new_lines


def write_blocks(text: str, blocks: list[dict[str, Any]], renames: list[dict[str, str]], kind: str) -> str:
    """
    Patch `text` so its blocks match `blocks` (a list of {section, name, values}).
    `renames` ({section, from, to}) are applied first so renamed blocks keep their place and comments.
    Sections the editor doesn't manage are left alone.
    """
    lines = text.splitlines()

    # Rename through temporary names so swaps (a -> b, b -> a) don't collide
    renames = [r for r in renames if r["from"] != r["to"]]
    for i, r in enumerate(renames):
        _rename(lines, r["section"], r["from"], f"__modulus_rename_{i}", kind)
    for i, r in enumerate(renames):
        _rename(lines, r["section"], f"__modulus_rename_{i}", r["to"], kind)

    wanted = {(b["section"], b["name"]): b for b in blocks}

    while True:
        current = find_blocks(lines, kind)
        unwanted = [b for b in current if (b.section, b.name) not in wanted]
        if not unwanted:
            break
        _delete(lines, unwanted[-1], current)

    for b in blocks:
        block = _find(lines, b["section"], b["name"], kind)
        if block is None:
            _insert(lines, b["section"], b["name"], b["values"], kind)
        else:
            _update(lines, block, b["values"], kind)

    return "\n".join(lines).rstrip("\n") + "\n"


def update_table(text: str, section: str, values: dict[str, Any]) -> str:
    """
    Update a single top-level [section] table in a TOML file while keeping all other sections,
    comments, and formatting intact. If `values` is empty, the table is removed if present.
    """
    lines = text.splitlines()
    kinds, headers = _scan(lines)
    header_lines = sorted(headers)
    target_idx = next((idx for idx, h in enumerate(header_lines) if headers[h] == [section]), None)

    if target_idx is not None:
        h = header_lines[target_idx]
        boundary = header_lines[target_idx + 1] if target_idx + 1 < len(header_lines) else len(lines)
        end = boundary
        while end > h + 1:
            if kinds[end - 1] == "blank":
                end -= 1
                continue
            if kinds[end - 1] == "comment":
                group = end
                while group - 1 > h and kinds[group - 1] == "comment":
                    group -= 1
                if kinds[group - 1] == "blank":
                    end = group
                    continue
            break
        if not values:
            del lines[h:end]
            _collapse_blanks(lines, h)
        else:
            doc = tomlkit.parse("\n".join(lines[h:end]))
            table = doc[section]
            current = table.unwrap()
            changed = False
            for key in list(current):
                if key not in values:
                    del table[key]
                    changed = True
            for key, value in values.items():
                if key not in current or current[key] != _plain(value):
                    table[key] = to_item(value)
                    changed = True
            if changed:
                lines[h:end] = tomlkit.dumps(doc).rstrip("\n").split("\n")
    elif values:
        body = tomlkit.document()
        for key, value in values.items():
            body[key] = to_item(value)
        body_text = tomlkit.dumps(body).rstrip("\n")
        new_lines = [header_text([section])] + (body_text.split("\n") if body_text else [])
        if lines and lines[-1].strip():
            new_lines.insert(0, "")
        lines.extend(new_lines)

    return "\n".join(lines).rstrip("\n") + "\n"


def rename_tables(text: str, old: str, new: str) -> str:
    """
    Rename every table whose header starts with `old` ([old.x], [old.x.y], [[old.x]]) to start with
    `new` instead, leaving everything else as it is (`modulus migrate`: [step.x] is now [node.x]).
    """
    lines = text.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        double = stripped.startswith("[[")
        path = _header_path(stripped[1:-1]) if double and stripped.endswith("]]") else _header_path(line)
        if path and path[0] == old:
            indent = line[:len(line) - len(line.lstrip())]
            header = header_text([new] + path[1:])
            comment = line.split("]", 2 if double else 1)[-1] if "#" in line.split("]")[-1] else ""
            lines[i] = indent + ("[" + header + "]" if double else header) + comment
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
