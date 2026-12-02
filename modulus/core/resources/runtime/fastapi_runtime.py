# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import queue
import threading
import time
from pathlib import Path
from typing import Dict

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
import uvicorn

from modulus.core.models.deployment import NodeConfig
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.memory import ConversationMemory, Memory, VectorMemory

# Routes the chat page uses. Under /_modulus so no api or chat node's path collides with them
INFO_ROUTE = "/_modulus/info"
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


def build_app(deployment: Deployment) -> FastAPI:
    app = FastAPI(title=f"modulus: {deployment.name}")

    # A closure per node. (Not a `node=node` default argument: FastAPI treats every handler
    # argument as a request parameter and deep-copies its default on each request.)
    def api_handler(node: NodeConfig):
        trace = bool(node.params.get("trace"))

        async def handler(request: Request):
            body = await _read_body(request)
            started = time.monotonic()
            event = await run_in_threadpool(deployment.handle, node.name, body)
            if not event.responded:
                raise HTTPException(500, f"Nothing is connected back to '{node.name}', so there's no response")
            if trace:
                return {"output": event.response, "trace": event.trace,
                        "elapsed": round(time.monotonic() - started, 3)}
            return event.response
        return handler

    def chat_handler(node: NodeConfig):
        async def handler(request: Request):
            body = await _read_body(request)
            if isinstance(body, dict) and body.pop("stream", False):
                return StreamingResponse(_stream(node, body), media_type="application/x-ndjson")
            started = time.monotonic()
            event = await run_in_threadpool(deployment.handle, node.name, body)
            return {"output": event.response if event.responded else None, "trace": event.trace,
                    "elapsed": round(time.monotonic() - started, 3)}
        return handler

    def _stream(node: NodeConfig, body):
        """
        Run the request in a thread and send its progress as it happens, one JSON object per line:
        the flow events (see Flow.run), then {"event": "done", output, trace, elapsed} or
        {"event": "error", error}.
        """
        events: "queue.Queue" = queue.Queue()

        def work():
            started = time.monotonic()
            try:
                event = deployment.handle(node.name, body, on_event=events.put)
                events.put({"event": "done", "output": event.response if event.responded else None,
                            "trace": event.trace, "elapsed": round(time.monotonic() - started, 3)})
            except Exception as e:
                events.put({"event": "error", "error": f"{type(e).__name__}: {e}"})
            finally:
                events.put(None)

        threading.Thread(target=work, daemon=True).start()
        # A plain generator: Starlette runs it in a worker thread, so waiting on the queue is fine
        while (item := events.get()) is not None:
            yield json.dumps(item, default=str) + "\n"

    for node in deployment.nodes_of("api"):
        app.post(node.path)(api_handler(node))

    for node in deployment.nodes_of("chat"):
        page = node.path.rstrip("/") or "/"
        for path in dict.fromkeys([page, page.rstrip("/") + "/"]):
            app.get(path, include_in_schema=False)(lambda: FileResponse(STATIC_DIR / "chat.html"))
        app.post(page)(chat_handler(node))

    @app.get(INFO_ROUTE)
    async def info():
        return JSONResponse(deployment.info())

    @app.get(STATIC_ROUTE + "/{name}", include_in_schema=False)
    async def static(name: str):
        path = STATIC_DIR / name
        if path.resolve().parent != STATIC_DIR.resolve() or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path)

    add_memory_routes(app, deployment.memories)
    return app


def add_memory_routes(app: FastAPI, memories: Dict[str, Dict[str, Memory]]) -> None:
    """
        GET    /_modulus/memory                             every memory's summary
        GET    /_modulus/memory/<agent>/<name>?q=&offset=   vector: newest items, or search results for q
                                                            conversation: live sessions and their turns
        POST   /_modulus/memory/<agent>/<name>              vector: add {"text": "..."}
        DELETE /_modulus/memory/<agent>/<name>/<id>         vector: delete an item; conversation: forget a session
    """
    def get(agent: str, name: str) -> Memory:
        memory = memories.get(agent, {}).get(name)
        if memory is None:
            raise HTTPException(404, f"Agent '{agent}' has no memory named '{name}'")
        return memory

    @app.get(MEMORY_ROUTE)
    async def list_memories():
        return [{**(await run_in_threadpool(m.describe)), "agent": agent}
                for agent, ms in memories.items() for m in ms.values()]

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


class FastAPIServer:
    """Serves a deployment's api and chat nodes in a background thread."""

    def __init__(self, deployment: Deployment, port: int, host: str = "0.0.0.0"):
        self.server = uvicorn.Server(uvicorn.Config(build_app(deployment), host=host, port=port, log_level="info"))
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
