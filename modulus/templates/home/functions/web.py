# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools for reaching the internet, for any agent: give it `functions/web.http_get` as a tool.
"""
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Annotated

from modulus.core.resources.tool import function

MAX_CHARS = 8000


@function("Fetch a URL with an HTTP GET request. JSON responses come back as JSON, web pages as text")
def http_get(url: Annotated[str, "The full URL, with its query parameters, e.g. "
                                 "https://api.open-meteo.com/v1/forecast?latitude=34.05&longitude=-118.24&current=temperature_2m"]) -> str:
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        raise ValueError("Only http:// and https:// URLs can be fetched")
    request = urllib.request.Request(url, headers={"User-Agent": "modulus-agent/1.0", "Accept": "application/json, */*"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read(MAX_CHARS * 4).decode(response.headers.get_content_charset() or "utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise ValueError(f"{url} answered HTTP {e.code}: {e.read(500).decode('utf-8', 'replace')}") from None
    except urllib.error.URLError as e:
        raise ValueError(f"Couldn't reach {url}: {e.reason}") from None
    try:
        body = json.dumps(json.loads(body), ensure_ascii=False, separators=(",", ":"))
    except ValueError:
        pass
    return body if len(body) <= MAX_CHARS else body[:MAX_CHARS] + f"... ({len(body) - MAX_CHARS} more characters)"
