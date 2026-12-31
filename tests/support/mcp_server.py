# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A small stand-in MCP server: its answers, and a script that gives them over stdio."""

from tests.support.paths import ROOT

TOOLS = [
    {"name": "add", "description": "Add two numbers", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                     "required": ["a", "b"]}},
    {"name": "fail", "description": "Always fails", "inputSchema": {"type": "object", "properties": {}}},
]


def answer(message):
    """The stand-in server's reply to one JSON-RPC message (None for notifications)."""
    if "id" not in message:
        return None
    method, params = message["method"], message.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "calc", "version": "1"}}
    elif method == "tools/list":
        # Two pages, to check the cursor is followed
        result = {"tools": TOOLS[:1], "nextCursor": "2"} if not params.get("cursor") else {"tools": TOOLS[1:]}
    elif method == "tools/call" and params["name"] == "add":
        args = params["arguments"]
        result = {"content": [{"type": "text", "text": str(args["a"] + args["b"])}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "it broke"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "unknown method"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


# Modulus starts it, with an environment of its own choosing, so the script itself says where this checkout is
STDIO_SERVER = f'''
import json, sys
sys.path.insert(0, {str(ROOT)!r})
from tests.support.mcp_server import answer
print("a server that says hello on stdout first", flush=True)
for line in sys.stdin:
    reply = answer(json.loads(line))
    if reply is not None:
        print(json.dumps(reply), flush=True)
'''
