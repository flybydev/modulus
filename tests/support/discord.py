# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A stand-in for Discord's REST API."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeDiscord:
    """
    Records REST calls; messages get increasing ids, and a thread made from a message shares its id.
    Faults for posting in a channel: `post_delay` seconds before answering, `fail_posts` answers of
    502 before working again, and `refuse_posts` (status, message) for every post.
    """

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None, dict]] = []
        self.messages: dict[str, list[dict]] = {}
        self.followups: list[dict] = []
        self.next_id = 1000
        self.post_delay = 0.0
        self.fail_posts = 0
        self.refuse_posts: tuple[int, str] | None = None
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                headers = {k.lower(): v for k, v in self.headers.items()}
                if method == "POST" and self.path.split("?")[0].endswith("/messages") and fake.post_delay:
                    time.sleep(fake.post_delay)
                with fake.lock:
                    fake.calls.append((method, self.path, body, headers))
                    status, reply = fake.route(method, self.path, body)
                self._reply(status, reply)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PUT(self):
                self._handle("PUT")

            def do_PATCH(self):
                self._handle("PATCH")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/v10"

    def route(self, method, path, body):
        parts = path.split("?")[0].split("/")[3:]   # after /api/v10
        if method == "POST" and parts[0] == "channels" and parts[2:] == ["messages"]:
            if self.refuse_posts:
                return self.refuse_posts[0], {"message": self.refuse_posts[1], "code": 50001}
            if self.fail_posts > 0:
                self.fail_posts -= 1
                return 502, {"message": "Bad Gateway"}
            self.next_id += 1
            message = {"id": str(self.next_id), "channel_id": parts[1], **(body or {})}
            self.messages.setdefault(parts[1], []).append(message)
            return 200, message
        if method == "POST" and parts[0] == "channels" and len(parts) == 5 and parts[4] == "threads":
            return 201, {"id": parts[3], "name": (body or {}).get("name"), "parent_id": parts[1]}
        if method == "GET" and parts[0] == "channels" and parts[2:] == ["messages"]:
            return 200, list(reversed(self.messages.get(parts[1], [])))
        if method == "PUT" and parts[0] == "applications":
            return 200, body
        # Editing a deferred interaction's reply: /webhooks/<application>/<token>/messages/@original
        if method == "PATCH" and parts[0] == "webhooks" and parts[3:] == ["messages", "@original"]:
            self.followups.append({"application": parts[1], "token": parts[2], **(body or {})})
            return 200, {"id": "reply", **(body or {})}
        return 404, {"message": f"no route for {method} {path}"}

    def posted(self, channel: str) -> list[dict]:
        return list(self.messages.get(channel, []))

    def stop(self):
        self.server.shutdown()
