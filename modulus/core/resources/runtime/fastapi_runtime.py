# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import logging
import queue
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
import uvicorn

from modulus.core.models.deployment import NodeConfig
from modulus.core.live import DEPLOYMENTS_ROUTE, RELOAD_ROUTE, START_ROUTE, TOKEN_HEADER
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.memory import ConversationMemory, Memory, VectorMemory

# Routes the chat page uses. Under /_modulus so no api or chat node's path collides with them
INFO_ROUTE = "/_modulus/info"
VERSION_ROUTE = "/_modulus/version"
MEMORY_ROUTE = "/_modulus/memory"
STATIC_ROUTE = "/_modulus/static"
STATIC_DIR = Path(__file__).parent / "static"


async def _read_body(request: Request):
    """JSON if the request is JSON, otherwise the raw text."""
    raw = await request.body()
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text) if text.strip() else {}
    except ValueError:
        return text


class _Fixed:
    """A deployment that never reloads, for build_app(deployment)."""

    def __init__(self, deployment: Deployment):
        self.deployment = deployment
        self.version, self.updated, self.changed, self.notes = 1, time.time(), [], []

    def status(self):
        return {"deployment": self.deployment.name, "version": 1, "updated": self.updated, "changed": [], "notes": []}

    def summary(self):
        from modulus.core.live import LiveDeployment
        return LiveDeployment.summary(self)


def build_app(source, token: Optional[str] = None, hub: Optional[Dict[str, Any]] = None,
              starter: Optional[Callable[[str], Dict[str, Any]]] = None) -> FastAPI:
    """
    Serve a Deployment, or a LiveDeployment (modulus.core.live) whose deployment can be swapped
    while it runs. The api and chat routes look their node up on every request, so nodes added
    or removed by a reload work right away. With a `token`, POST /_modulus/reload reloads it.

    `starter(name)` starts another deployment of the project (POST /_modulus/start, with the token),
    so Apply can start deployments that weren't running. `hub` is every deployment `modulus run`
    started (name -> LiveDeployment), so the chat page on this port can talk to all of them:

        GET  /                                         the chat page
        GET  /_modulus/deployments                     each deployment: port, version, chat nodes
        POST /_modulus/deployments/<name>/chat/<node>  send to a chat node of any deployment
    """
    live = _Fixed(source) if isinstance(source, Deployment) else source
    # The same dict `modulus run` adds to, so deployments it starts later show up here too
    hub = hub if hub is not None else {live.deployment.name: live}
    app = FastAPI(title=f"modulus: {live.deployment.name}")

    def find(path: str, *types: str) -> Optional[NodeConfig]:
        path = "/" + path.strip("/")
        for node in live.deployment.nodes_of(*types):
            if ("/" + node.path.strip("/")) == path:
                return node
        return None

    async def run_api(deployment: Deployment, node: NodeConfig, request: Request):
        body = await _read_body(request)
        started = time.monotonic()
        event = await run_in_threadpool(deployment.handle, node.name, body)
        if event.error:
            # The failing flow and step, and (with trace = true) what ran before it
            return JSONResponse({"error": event.error["message"], "flow": event.error["flow"],
                                 "step": event.error["step"],
                                 **({"trace": event.trace} if node.params.get("trace") else {})}, status_code=500)
        if not event.responded:
            raise HTTPException(500, f"Nothing is connected back to '{node.name}', so there's no response")
        if node.params.get("trace"):
            return {"output": event.response, "trace": event.trace, "elapsed": round(time.monotonic() - started, 3)}
        return event.response

    async def run_chat(deployment: Deployment, node: NodeConfig, request: Request):
        body = await _read_body(request)
        if isinstance(body, dict) and body.pop("stream", False):
            return StreamingResponse(_stream(deployment, node, body), media_type="application/x-ndjson")
        started = time.monotonic()
        event = await run_in_threadpool(deployment.handle, node.name, body)
        reply = {"output": event.response if event.responded else None, "trace": event.trace,
                 "elapsed": round(time.monotonic() - started, 3)}
        if event.error:
            return JSONResponse({**reply, "error": event.error["message"], "step": event.error["step"]}, status_code=500)
        return reply

    def _stream(deployment: Deployment, node: NodeConfig, body):
        """
        Run the request in a thread and send its progress as it happens, one JSON object per line:
        the flow events (see Flow.run), then {"event": "done", output, trace, elapsed} or
        {"event": "error", error, trace, elapsed}.
        """
        events: "queue.Queue" = queue.Queue()

        def work():
            started = time.monotonic()
            try:
                event = deployment.handle(node.name, body, on_event=events.put)
                elapsed = round(time.monotonic() - started, 3)
                if event.error:
                    events.put({"event": "error", "error": event.error["message"], "step": event.error["step"],
                                "trace": event.trace, "elapsed": elapsed})
                else:
                    events.put({"event": "done", "output": event.response if event.responded else None,
                                "trace": event.trace, "elapsed": elapsed})
            except Exception as e:
                events.put({"event": "error", "error": f"{type(e).__name__}: {e}"})
            finally:
                events.put(None)

        threading.Thread(target=work, daemon=True).start()
        # A plain generator: Starlette runs it in a worker thread, so waiting on the queue is fine
        while (item := events.get()) is not None:
            yield json.dumps(item, default=str) + "\n"

    @app.get("/", include_in_schema=False)
    async def chat_page():
        if find("/", "api", "chat") is not None and find("/", "chat") is None:
            raise HTTPException(405, "POST to this path")
        return FileResponse(STATIC_DIR / "chat.html", headers={"Cache-Control": "no-cache"})

    @app.get(DEPLOYMENTS_ROUTE)
    async def deployments():
        return [{**other.summary(), "home": other.deployment.name == live.deployment.name} for other in hub.values()]

    @app.post(DEPLOYMENTS_ROUTE + "/{name}/chat/{node_name}")
    async def chat_any(name: str, node_name: str, request: Request):
        other = hub.get(name)
        if other is None:
            raise HTTPException(404, f"No running deployment named '{name}'")
        deployment = other.deployment
        node = deployment.config.nodes.get(node_name)
        if node is None or node.type != "chat":
            raise HTTPException(404, f"Deployment {name} has no chat node named '{node_name}'")
        return await run_chat(deployment, node, request)

    @app.get(INFO_ROUTE)
    async def info():
        return JSONResponse({**live.deployment.info(), **live.status()})

    @app.get(VERSION_ROUTE)
    async def version():
        return live.status()

    if token:
        @app.post(RELOAD_ROUTE, include_in_schema=False)
        async def reload(request: Request):
            if not secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token):
                raise HTTPException(403, "Reloading needs the token in .modulus/run/<deployment>.json")
            result = await run_in_threadpool(live.reload)
            return JSONResponse(result, status_code=200 if result.get("ok") else 422)

    if token and starter:
        @app.post(START_ROUTE, include_in_schema=False)
        async def start(request: Request):
            if not secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token):
                raise HTTPException(403, "Starting a deployment needs the token in .modulus/run/<deployment>.json")
            name = str((await _read_body(request) or {}).get("deployment", ""))
            result = await run_in_threadpool(starter, name)
            return JSONResponse(result, status_code=200 if result.get("ok") else 422)

    @app.get(STATIC_ROUTE + "/{name}", include_in_schema=False)
    async def static(name: str):
        path = STATIC_DIR / name
        if path.resolve().parent != STATIC_DIR.resolve() or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    add_memory_routes(app, lambda: live.deployment.memories)

    # Last, so the routes above come first: api and chat nodes, by path
    @app.api_route("/{path:path}", methods=["GET", "POST"], include_in_schema=False)
    async def node_route(path: str, request: Request):
        deployment = live.deployment   # this request finishes on this version, even if a reload swaps it
        if request.method == "GET":
            if find(path, "chat") is None:
                raise HTTPException(404)
            return FileResponse(STATIC_DIR / "chat.html", headers={"Cache-Control": "no-cache"})
        node = find(path, "api", "chat")
        if node is None:
            raise HTTPException(404, f"Nothing in deployment {deployment.name} serves /{path.strip('/')}")
        return await (run_api if node.type == "api" else run_chat)(deployment, node, request)

    return app


def add_memory_routes(app: FastAPI, memories) -> None:
    """
        GET    /_modulus/memory                             every memory's summary
        GET    /_modulus/memory/<agent>/<name>?q=&offset=   vector: newest items, or search results for q
                                                            conversation: live sessions and their turns
        POST   /_modulus/memory/<agent>/<name>              vector: add {"text": "..."}
        DELETE /_modulus/memory/<agent>/<name>/<id>         vector: delete an item; conversation: forget a session
    """
    # `memories` is agent -> name -> Memory, or a function returning it (it changes when a deployment reloads)
    current = memories if callable(memories) else (lambda: memories)

    def get(agent: str, name: str) -> Memory:
        memory = current().get(agent, {}).get(name)
        if memory is None:
            raise HTTPException(404, f"Agent '{agent}' has no memory named '{name}'")
        return memory

    @app.get(MEMORY_ROUTE)
    async def list_memories():
        return [{**(await run_in_threadpool(m.describe)), "agent": agent}
                for agent, ms in current().items() for m in ms.values()]

    @app.get(MEMORY_ROUTE + "/{agent}/{name}")
    async def read_memory(agent: str, name: str, q: str = "", offset: int = 0, limit: int = 50):
        memory = get(agent, name)
        if isinstance(memory, ConversationMemory):
            return {"memory": memory.describe(), "sessions": memory.sessions()}
        if q.strip():
            # min_score=-1: show every match with its score, so it's clear why something isn't recalled
            hits = await run_in_threadpool(memory.search, q, max(1, min(limit, 50)), -1.0)
            return {"memory": memory.describe(), "query": q, "items": [h.to_dict() for h in hits],
                    "min_score": memory.min_score}
        items, total = memory.items(offset, limit)
        return {"memory": memory.describe(), "items": [i.to_dict() for i in items], "total": total}

    @app.post(MEMORY_ROUTE + "/{agent}/{name}")
    async def add_to_memory(agent: str, name: str, request: Request):
        memory = get(agent, name)
        if not isinstance(memory, VectorMemory):
            raise HTTPException(400, f"Memory '{name}' is a {memory.type} memory; only vector memories take notes")
        text = str((await request.json()).get("text", "")).strip()
        if not text:
            raise HTTPException(400, "text is empty")
        return {"id": await run_in_threadpool(memory.add, text, {"kind": "note", "added_by": "chat"})}

    @app.delete(MEMORY_ROUTE + "/{agent}/{name}/{item_id}")
    async def delete_from_memory(agent: str, name: str, item_id: str):
        memory = get(agent, name)
        removed = memory.clear(item_id) if isinstance(memory, ConversationMemory) else memory.delete(item_id)
        if not removed:
            raise HTTPException(404, f"Nothing with id '{item_id}' in memory '{name}'")
        return {"deleted": item_id}


class _QuietPolling(logging.Filter):
    """Keep the chat page's version checks (every 2 seconds) out of the access log."""

    POLLS = (f'"GET {VERSION_ROUTE} ', f'"GET {DEPLOYMENTS_ROUTE} ')

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not any(poll in message for poll in self.POLLS)


logging.getLogger("uvicorn.access").addFilter(_QuietPolling())


class FastAPIServer:
    """Serves a deployment's api and chat nodes in a background thread (see build_app)."""

    def __init__(self, source, port: int, host: str = "0.0.0.0", token: Optional[str] = None,
                 hub: Optional[Dict[str, Any]] = None, starter: Optional[Callable[[str], Dict[str, Any]]] = None):
        app = build_app(source, token, hub, starter)
        self.server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self, timeout: float = 30) -> None:
        self.thread.start()
        deadline = time.monotonic() + timeout
        while not self.server.started:
            if not self.thread.is_alive():
                raise RuntimeError("The HTTP server stopped while starting (is the port already in use?)")
            if time.monotonic() > deadline:
                raise RuntimeError("The HTTP server did not start")
            time.sleep(0.05)

    def wait(self) -> None:
        while self.thread.is_alive():
            self.thread.join(0.5)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(5)
