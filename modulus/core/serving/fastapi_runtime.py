# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import asyncio
import json
import logging
import queue
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from modulus.core.models.deployment import NodeConfig
from modulus.core.resources.memory import ConversationMemory, Memory, NotesMemory, VectorMemory
from modulus.core.serving.deployment import Deployment
from modulus.core.serving.live import DEPLOYMENTS_ROUTE, RELOAD_ROUTE, START_ROUTE, TEST_ROUTE, TOKEN_HEADER

# Routes the chat page uses. Under /_modulus so no api or web node's path collides with them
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
        from modulus.core.serving.live import LiveDeployment
        # Borrows LiveDeployment's summary: it reads only the attributes this class also has
        fixed: Any = self
        return LiveDeployment.summary(fixed)


def build_app(source, token: str | None = None, hub: dict[str, Any] | None = None,
              starter: Callable[[str], dict[str, Any]] | None = None, port: int | None = None) -> FastAPI:
    """
    Serve a Deployment, or a LiveDeployment (modulus.core.serving.live) whose deployment can be swapped
    while it runs. The api and web routes look their node up on every request, so nodes added
    or removed by a reload work right away. With a `token`, POST /_modulus/reload reloads it.

    `starter(name)` starts another deployment of the project (POST /_modulus/start, with the token),
    so Apply can start deployments that weren't running. `hub` is every deployment `modulus run`
    started (name -> LiveDeployment), so the chat page on this port can talk to all of them:

        GET  /                                         the chat page
        GET  /_modulus/deployments                     each deployment: port, version, web nodes
        POST /_modulus/deployments/<name>/chat/<node>  send to a web node of any deployment
        POST /_modulus/deployments/<name>/stop[/<id>]  stop a request (or all of them)

    A request also stops when its client goes away (a closed or reloaded chat page, a cancelled
    curl), so nothing keeps the deployment busy for no one.

    With `port`, a flow's triggers are served only on the port each one names (/hooks/<trigger>):
    `modulus run` builds one app per port.
    """
    live = _Fixed(source) if isinstance(source, Deployment) else source
    # The same dict `modulus run` adds to, so deployments it starts later show up here too
    hub = hub if hub is not None else {live.deployment.name: live}
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        live.deployment.sweeper.start()
        try:
            yield
        finally:
            live.deployment.sweeper.stop()

    app = FastAPI(title=f"modulus: {live.deployment.name}", lifespan=lifespan)

    def find(path: str, *types: str) -> NodeConfig | None:
        path = "/" + path.strip("/")
        on_port = live.deployment.ports().get(int(port), []) if port is not None else None
        for node in live.deployment.nodes_of(*types):
            if on_port is not None and node.name not in on_port:
                continue
            if ("/" + node.path.strip("/")) == path:
                return node
        return None

    async def handle_watching(deployment: Deployment, node: NodeConfig, request: Request, body):
        """Run a request in a worker thread, and stop it if the client disconnects first."""
        event = deployment.new_event(node.name)
        work = asyncio.ensure_future(run_in_threadpool(deployment.handle, node.name, body, None, event))
        while not work.done():
            await asyncio.wait({work}, timeout=0.5)
            if not work.done() and await request.is_disconnected():
                event.cancel.set()
        return work.result()

    def stopped(event, extra=None):
        """The response to a request someone stopped (409: it was cut short by another request)."""
        return JSONResponse({"error": event.error["message"], "stopped": True, "step": event.error["step"],
                             **(extra or {})}, status_code=409)

    async def run_api(deployment: Deployment, node: NodeConfig, request: Request):
        body = await _read_body(request)
        started = time.monotonic()
        event = await handle_watching(deployment, node, request, body)
        if event.error and event.error.get("stopped"):
            return stopped(event)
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
            lines, cleanup = _stream(deployment, node, body, request)
            # Starlette runs the background task once the response ends, also when the client went
            # away mid-stream (when the generator itself may never resume to clean up)
            return StreamingResponse(lines, media_type="application/x-ndjson", background=BackgroundTask(cleanup))
        started = time.monotonic()
        event = await handle_watching(deployment, node, request, body)
        reply = {"output": event.response if event.responded else None, "trace": event.trace,
                 "elapsed": round(time.monotonic() - started, 3)}
        if event.error and event.error.get("stopped"):
            return stopped(event, reply)
        if event.error:
            return JSONResponse({**reply, "error": event.error["message"], "step": event.error["step"]}, status_code=500)
        return reply

    def _stream(deployment: Deployment, node: NodeConfig, body, request: Request):
        """
        Run the request in a thread and send its progress as it happens, one JSON object per line:
        {"event": "run", id} first (to stop it with), the flow events (see Flow.run), then
        {"event": "done", output, trace, elapsed}, {"event": "stopped", trace, elapsed} or
        {"event": "error", error, trace, elapsed}. If the client goes away, the request stops.
        """
        events: queue.Queue = queue.Queue()
        event = deployment.new_event(node.name)

        def work():
            started = time.monotonic()
            try:
                deployment.handle(node.name, body, on_event=events.put, event=event)
                elapsed = round(time.monotonic() - started, 3)
                if event.error and event.error.get("stopped"):
                    events.put({"event": "stopped", "error": event.error["message"], "step": event.error["step"],
                                "trace": event.trace, "elapsed": elapsed})
                elif event.error:
                    events.put({"event": "error", "error": event.error["message"], "step": event.error["step"],
                                "trace": event.trace, "elapsed": elapsed})
                else:
                    events.put({"event": "done", "output": event.response if event.responded else None,
                                "trace": event.trace, "elapsed": elapsed})
            except Exception as e:
                events.put({"event": "error", "error": f"{type(e).__name__}: {e}"})
            finally:
                events.put(None)

        async def lines():
            threading.Thread(target=work, daemon=True).start()
            yield json.dumps({"event": "run", "id": event.id, "deployment": deployment.name}) + "\n"
            try:
                while True:
                    try:
                        item = events.get_nowait()
                    except queue.Empty:
                        if await request.is_disconnected():
                            break
                        await asyncio.sleep(0.05)
                        continue
                    if item is None:
                        break
                    yield json.dumps(item, default=str) + "\n"
            finally:
                cleanup()

        def cleanup():
            # Still running once the response is over: the page was closed or reloaded, or the
            # request was aborted. Nobody is waiting for the answer, so stop it.
            if event.id in deployment.runs:
                event.cancel.set()

        return lines(), cleanup

    def stop_runs(name: str, run_id: str | None):
        other = hub.get(name)
        if other is None:
            raise HTTPException(404, f"No running deployment named '{name}'")
        stopped_ids = other.deployment.stop(run_id)
        if run_id and not stopped_ids:
            raise HTTPException(404, f"Nothing with id '{run_id}' is running in {name} (it may have just finished)")
        return {"stopped": stopped_ids}

    def require_token(request: Request, action: str) -> None:
        if token and not secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token):
            raise HTTPException(403, f"{action} needs the token in .modulus/run/<deployment>.json")

    @app.post(DEPLOYMENTS_ROUTE + "/{name}/stop")
    async def stop_all(name: str, request: Request):
        require_token(request, "Stopping runs")
        return stop_runs(name, None)

    @app.post(DEPLOYMENTS_ROUTE + "/{name}/stop/{run_id}")
    async def stop_one(name: str, run_id: str, request: Request):
        require_token(request, "Stopping runs")
        return stop_runs(name, run_id)

    @app.get("/", include_in_schema=False)
    async def chat_page():
        if find("/", "api", "web") is not None and find("/", "web") is None:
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
        if node is None or node.type != "web":
            raise HTTPException(404, f"Deployment {name} has no web node named '{node_name}'")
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
            reload = getattr(live, "reload", None)
            if reload is None:
                # build_app(deployment) serves a fixed deployment: nothing to reload from
                return JSONResponse({"ok": False, "problems": ["this deployment doesn't reload"]}, status_code=409)
            result = await run_in_threadpool(reload)
            return JSONResponse(result, status_code=200 if result.get("ok") else 422)

    if token:
        @app.post(TEST_ROUTE, include_in_schema=False)
        async def test(request: Request):
            """
            Try an agent or flow of the project on a message, built from the files on disk (the editor's Test
            pane): {"kind", "name", "message"}, answered with progress lines like the chat page's stream.
            It builds and runs any agent in the project, so it needs the token, like reloading does.
            """
            if not secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token):
                raise HTTPException(403, "Testing needs the token in .modulus/run/<deployment>.json")
            body = await _read_body(request) or {}
            if not isinstance(body, dict):
                return JSONResponse({"error": "send a JSON object"}, status_code=400)
            return StreamingResponse(_test_lines(live.deployment.root, body, request),
                                     media_type="application/x-ndjson")

    if token and starter:
        @app.post(START_ROUTE, include_in_schema=False)
        async def start(request: Request):
            if not secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token):
                raise HTTPException(403, "Starting a deployment needs the token in .modulus/run/<deployment>.json")
            body = await _read_body(request) or {}
            if not isinstance(body, dict):
                return JSONResponse({"error": "send a JSON object"}, status_code=400)
            name = str(body.get("deployment", ""))
            result = await run_in_threadpool(starter, name)
            return JSONResponse(result, status_code=200 if result.get("ok") else 422)

    @app.get(STATIC_ROUTE + "/{name}", include_in_schema=False)
    async def static(name: str):
        path = STATIC_DIR / name
        if path.resolve().parent != STATIC_DIR.resolve() or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    add_memory_routes(app, lambda: live.deployment.memories, token=token)

    def _to_response(result: Any) -> Response:
        from modulus.core.nodes import HttpResponse
        if isinstance(result, HttpResponse):
            headers = result.headers or {}
            if result.body is None:
                return Response(status_code=result.status, headers=headers)
            if isinstance(result.body, (dict, list)):
                return JSONResponse(result.body, status_code=result.status, headers=headers)
            if isinstance(result.body, bytes):
                return Response(result.body, status_code=result.status, headers=headers)
            return PlainTextResponse(str(result.body), status_code=result.status, headers=headers)
        if isinstance(result, (dict, list)):
            return JSONResponse(result, status_code=200)
        if isinstance(result, bytes):
            return Response(result, status_code=200)
        if result is None:
            return Response(status_code=204)
        return PlainTextResponse(str(result), status_code=200)

    HOOK_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

    @app.api_route("/hooks/{node_name}", methods=HOOK_METHODS, include_in_schema=False)
    @app.api_route("/hooks/{node_name}/{rest:path}", methods=HOOK_METHODS, include_in_schema=False)
    async def hook_route(node_name: str, request: Request, rest: str = ""):
        from modulus.core.nodes import HttpRequest
        deployment = live.deployment
        on_port = port is None or node_name in deployment.ports().get(int(port), [])
        routes = deployment.source_routes(node_name) if on_port else None
        if routes is None:
            raise HTTPException(404, f"No source node '{node_name}' in deployment {deployment.name}")
        target = "/" + rest.lstrip("/") if rest else "/"
        method = request.method.upper()
        handler = next((h for m, p, h in routes if m == method and p == target), None)
        if handler is None:
            raise HTTPException(404, f"No route {method} {target} on source node '{node_name}'")
        http_req = HttpRequest(
            method=method,
            path=target,
            headers={k.lower(): v for k, v in request.headers.items()},
            query=dict(request.query_params),
            body=await request.body(),
        )
        result = await run_in_threadpool(handler, http_req)
        return _to_response(result)

    # Last, so the routes above come first: api and web nodes, by path
    @app.api_route("/{path:path}", methods=["GET", "POST"], include_in_schema=False)
    async def node_route(path: str, request: Request):
        deployment = live.deployment   # this request finishes on this version, even if a reload swaps it
        if request.method == "GET":
            if find(path, "web") is None:
                raise HTTPException(404)
            return FileResponse(STATIC_DIR / "chat.html", headers={"Cache-Control": "no-cache"})
        node = find(path, "api", "web")
        if node is None:
            raise HTTPException(404, f"Nothing in deployment {deployment.name} serves /{path.strip('/')}")
        return await (run_api if node.type == "api" else run_chat)(deployment, node, request)

    return app


async def _test_lines(root: Path, body: dict[str, Any], request: Request):
    """A test run's progress, one JSON object per line, ending with done (output, trace, cost) or error."""
    from modulus.core.serving.trial_run import ProblemsError, run_test

    events: queue.Queue = queue.Queue()
    cancel = threading.Event()

    def work():
        try:
            result = run_test(root, str(body.get("kind", "")), str(body.get("name", "")), str(body.get("message", "")),
                              on_event=events.put, cancel=cancel, session_id=body.get("session_id") or None)
            events.put({"event": "done", **result})
        except ProblemsError as e:
            events.put({"event": "error", "error": str(e), "problems": e.problems})
        except Exception as e:
            events.put({"event": "error", "error": f"{type(e).__name__}: {e}", "trace": getattr(e, "trace", None)})
        finally:
            events.put(None)

    threading.Thread(target=work, daemon=True).start()
    try:
        while True:
            try:
                item = events.get_nowait()
            except queue.Empty:
                if await request.is_disconnected():
                    break
                await asyncio.sleep(0.05)
                continue
            if item is None:
                break
            yield json.dumps(item, default=str) + "\n"
    finally:
        # The editor closed the pane or stopped the test
        cancel.set()


def add_memory_routes(app: FastAPI,
                      memories: dict[str, dict[str, Memory]] | Callable[[], dict[str, dict[str, Memory]]],
                      token: str | None = None) -> None:
    """
        GET    /_modulus/memory                             every memory's summary
        GET    /_modulus/memory/<agent>/<name>?q=&offset=   vector: newest items, or search results for q
                                                            conversation: live sessions and their turns
        POST   /_modulus/memory/<agent>/<name>              vector: add {"text": "..."}
        DELETE /_modulus/memory/<agent>/<name>/<id>         vector: delete an item; conversation: forget a session
    """
    # `memories` is agent -> name -> Memory, or a function returning it (it changes when a deployment reloads)
    current = memories if callable(memories) else (lambda: memories)

    def require_token(request: Request) -> None:
        if token and not secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token):
            raise HTTPException(403, "Accessing memory needs the token in .modulus/run/<deployment>.json")

    def get(agent: str, name: str) -> Memory:
        memory = current().get(agent, {}).get(name)
        if memory is None:
            raise HTTPException(404, f"Agent '{agent}' has no memory named '{name}'")
        return memory

    @app.get(MEMORY_ROUTE)
    async def list_memories(request: Request):
        require_token(request)
        return [{**(await run_in_threadpool(m.describe)), "agent": agent}
                for agent, ms in current().items() for m in ms.values()]

    @app.get(MEMORY_ROUTE + "/{agent}/{name}")
    async def read_memory(agent: str, name: str, request: Request, q: str = "", offset: int = 0, limit: int = 50):
        require_token(request)
        memory = get(agent, name)
        if isinstance(memory, ConversationMemory):
            return {"memory": memory.describe(), "sessions": memory.sessions()}
        if isinstance(memory, NotesMemory):
            notes = await run_in_threadpool(memory.list_notes)
            return {
                "memory": memory.describe(),
                "notes": [
                    {"name": n.name, "description": n.description, "type": n.type, "content": n.content}
                    for n in notes
                ],
            }
        # The only memory types left (see modulus.core.resources.memory)
        assert isinstance(memory, VectorMemory)
        if q.strip():
            # min_score=-1: show every match with its score, so it's clear why something isn't recalled
            hits = await run_in_threadpool(memory.search, q, max(1, min(limit, 50)), -1.0)
            return {"memory": memory.describe(), "query": q, "items": [h.to_dict() for h in hits],
                    "min_score": memory.min_score}
        items, total = memory.items(offset, limit)
        return {"memory": memory.describe(), "items": [i.to_dict() for i in items], "total": total}

    @app.post(MEMORY_ROUTE + "/{agent}/{name}")
    async def add_to_memory(agent: str, name: str, request: Request):
        require_token(request)
        memory = get(agent, name)
        if not isinstance(memory, VectorMemory):
            raise HTTPException(400, f"Memory '{name}' is a {memory.type} memory; only vector memories take notes")
        text = str((await request.json()).get("text", "")).strip()
        if not text:
            raise HTTPException(400, "text is empty")
        return {"id": await run_in_threadpool(memory.add, text, {"kind": "note", "added_by": "chat"})}

    @app.delete(MEMORY_ROUTE + "/{agent}/{name}/{item_id}")
    async def delete_from_memory(agent: str, name: str, item_id: str, request: Request):
        require_token(request)
        memory = get(agent, name)
        if isinstance(memory, ConversationMemory):
            removed = memory.clear(item_id)
        else:
            # The only memory types left (see modulus.core.resources.memory)
            assert isinstance(memory, (VectorMemory, NotesMemory))
            removed = memory.delete(item_id)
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
    """Serves a deployment's api and web nodes in a background thread (see build_app)."""

    def __init__(self, source, port: int, host: str = "0.0.0.0", token: str | None = None,
                 hub: dict[str, Any] | None = None, starter: Callable[[str], dict[str, Any]] | None = None,
                 per_port: bool = False):
        # A flow's triggers name their own ports: each server serves only the ones on its port
        app = build_app(source, token, hub, starter, port=port if per_port else None)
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
