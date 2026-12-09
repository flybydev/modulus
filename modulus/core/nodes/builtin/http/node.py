# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import Any

import httpx

from modulus.core.nodes import NodeError
from modulus.core.nodes.text import as_text, json_path, loads_loose

ERROR_BODY_CHARS = 300
# Seconds to wait for a response, unless the step sets `timeout`
DEFAULT_TIMEOUT = 30


def run(input, config, ctx):
    timeout = ctx.timeout or DEFAULT_TIMEOUT
    request: dict[str, Any] = {"headers": {k: str(v) for k, v in (config.get("headers") or {}).items()}}
    if config.get("json") is not None:
        request["json"] = config["json"]
    elif config.get("body") is not None:
        request["content"] = config["body"].encode("utf-8")
    try:
        response = httpx.request(config.get("method", "GET"), config["url"], timeout=timeout,
                                 follow_redirects=True, **request)
    except httpx.TimeoutException:
        raise NodeError(f"{config['url']} didn't respond within {timeout:g}s") from None
    except httpx.HTTPError as e:
        raise NodeError(f"couldn't reach {config['url']}: {e}") from None
    if response.status_code >= 400:
        # An HTML error page says nothing a status line doesn't; other bodies often explain the error
        html = "html" in response.headers.get("content-type", "")
        body = "" if html else " ".join(response.text.split())[:ERROR_BODY_CHARS]
        # Client errors (except rate limits and timeouts) would fail the same way again
        retry = response.status_code >= 500 or response.status_code in (408, 429)
        raise NodeError(f"{config.get('method', 'GET')} {config['url']} returned HTTP {response.status_code} "
                        f"{response.reason_phrase}" + (f": {body}" if body else ""), retry=retry)
    ctx.log(f"{config.get('method', 'GET')} {config['url']} → {response.status_code}")
    if config.get("output") == "input":
        return input
    if config.get("json_path"):
        try:
            return as_text(json_path(loads_loose(response.text), config["json_path"]))
        except (ValueError, KeyError):
            raise NodeError(f"the response has no '{config['json_path']}'") from None
    return response.text
