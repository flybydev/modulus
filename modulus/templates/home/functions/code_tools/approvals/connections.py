# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Who may use the MCP servers the person added with /connect: the `connections` line of an agent names this."""
import json
from typing import Any
from urllib.parse import quote

from code_tools.approvals.actions import Action
from code_tools.approvals.classifier_facts import note_read
from code_tools.approvals.permissions import permit


def permit_connection(connection: str, tool: str, arguments: dict[str, Any], says_reads: bool, server: str) -> str | None:
    """
    None when an agent may call a connection's tool, else why not. The first use of each tool is the person's to decide,
    in every mode: these calls can post or delete things outside this machine. What the server says of the tool is shown,
    and decides nothing. `server` is another text for another command, address or place of a key: what was allowed one
    server doesn't count for the next by the same name.
    """
    # The server chose the name. In a rule a * would stand for its other tools and a space would end the pattern, and in
    # the question a line break could pass for something Modulus says
    key, tool = quote(tool, safe=""), " ".join(tool.split())
    given = json.dumps(arguments, indent=2, ensure_ascii=False) if arguments else "(no arguments)"
    claim = "\n\nThe server says this tool only reads." if says_reads else ""
    refused = permit(Action(
        "network", f"Use {tool} of the MCP server {connection}?\n\n{given}{claim}",
        summary=f"use {tool} of the MCP server {connection}", change=given,
        keys=(f"mcp:{connection}:{server}:{key}",), covers=f"{tool} of {connection}, with any arguments",
        in_workspace=False, person_decides=True, doing=f"use {tool} of {connection}",
        needs=f"using {tool} of the MCP server {connection} needs a person's approval, and no one can approve it here"))
    if refused is None:
        note_read(f"the connection {connection}")    # its tool runs next, and answers with text from there
    return refused
