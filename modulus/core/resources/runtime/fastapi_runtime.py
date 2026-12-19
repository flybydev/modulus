# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import asyncio
import json
import logging
import queue
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from modulus.core.live import DEPLOYMENTS_ROUTE, RELOAD_ROUTE, START_ROUTE, TEST_ROUTE, TOKEN_HEADER
from modulus.core.models.deployment import NodeConfig
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.human import NoOneToAsk, ask_kind, asking
from modulus.core.resources.memory import ConversationMemory, Memory, NotesMemory, VectorMemory

# Routes the chat page uses. Under /_modulus so no api or web node's path collides with them
INFO_ROUTE = "/_modulus/info"
VERSION_ROUTE = "/_modulus/version"
MEMORY_ROUTE = "/_modulus/memory"
STATIC_ROUTE = "/_modulus/static"
STATIC_DIR = Path(__file__).parent / "static"
# Files dropped on a chat page that has `uploads = true` are kept here, under the project folder
UPLOAD_DIR = Path(".modulus") / "uploads"
# Files a tool leaves here (a label, a report) can be downloaded from /_modulus/files/<path under it>
OUTPUT_DIR = Path(".modulus") / "outputs"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024


class _WebAsk:
    """A question a running request put to the person at the chat page, waiting for the answer."""

    def __init__(self, deployment: str):
        self.id = secrets.token_urlsafe(9)
        self.deployment = deployment
        self.answer: str | None = None
        self.done = threading.Event()


def _safe_filename(name: str) -> str:
    """The last part of what the browser called the file, with nothing in it that could climb out of the folder."""
    base = re.sub(r"[^\w.\- ]", "_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")
    return base[:120] or "upload"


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


def build_app(source, token: str | None = None, hub: dict[str, Any] | None = None,
              starter: Callable[[str], dict[str, Any]] | None = None) -> FastAPI:
    """
    Serve a Deployment, or a LiveDeployment (modulus.core.live) whose deployment can be swapped
    while it runs. The api and web routes look their node up on every request, so nodes added
    or removed by a reload work right away. With a `token`, POST /_modulus/reload reloads it.

    `starter(name)` starts another deployment of the project (POST /_modulus/start, with the token),
    so Apply can start deployments that weren't running. `hub` is every deployment `modulus run`
    started (name -> LiveDeployment), so the chat page on this port can talk to all of them:

        GET  /                                         the chat page
        GET  /_modulus/deployments                     each deployment: port, version, web nodes
        POST /_modulus/deployments/<name>/chat/<node>  send to a web node of any deployment
        POST /_modulus/deployments/<name>/stop[/<id>]  stop a request (or all of them)
        POST /_modulus/deployments/<name>/answer/<id>  answer a question a streamed request asked (ask_user)
        POST /_modulus/deployments/<name>/upload       keep a file for a web node with uploads = true
        GET  /_modulus/files/<path>                    download a file a tool saved under .modulus/outputs/

    A request also stops when its client goes away (a closed or reloaded chat page, a cancelled
    curl), so nothing keeps the deployment busy for no one.
    """
    live = _Fixed(source) if isinstance(source, Deployment) else source
    # The same dict `modulus run` adds to, so deployments it starts later show up here too
    hub = hub if hub is not None else {live.deployment.name: live}
    app = FastAPI(title=f"modulus: {live.deployment.name}")
    # Questions a streamed request is waiting on the chat page to answer, by id
    asks: dict[str, _WebAsk] = {}

    def find(path: str, *types: str) -> NodeConfig | None:
        path = "/" + path.strip("/")
        for node in live.deployment.nodes_of(*types):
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
        # The page says it can answer questions; a script that only streams can't, and would wait for one forever
        interactive = bool(body.pop("interactive", False)) if isinstance(body, dict) else False
        if isinstance(body, dict) and body.pop("stream", False):
            lines, cleanup = _stream(deployment, node, body, request, interactive)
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

    def _stream(deployment: Deployment, node: NodeConfig, body, request: Request, interactive: bool = False):
        """
        Run the request in a thread and send its progress as it happens, one JSON object per line:
        {"event": "run", id} first (to stop it with), the flow events (see Flow.run), then
        {"event": "done", output, trace, elapsed}, {"event": "stopped", trace, elapsed} or
        {"event": "error", error, trace, elapsed}. If the client goes away, the request stops.
        """
        events: queue.Queue = queue.Queue()
        event = deployment.new_event(node.name)

        def ask(question: str, choices: list[str] | None) -> str:
            """ask_user for this request: put the question on the stream and wait for the page's answer."""
            pending = _WebAsk(deployment.name)
            asks[pending.id] = pending
            events.put({"event": "ask", "id": pending.id, "run": event.id, "question": question, "choices": choices,
                        "kind": ask_kind()})
            try:
                # Checked in short turns so stopping the request, or the page going away, ends the wait
                while not pending.done.wait(0.2):
                    if event.cancel.is_set():
                        raise NoOneToAsk("the request was stopped before the question was answered")
            finally:
                asks.pop(pending.id, None)
                events.put({"event": "ask_done", "id": pending.id})
            return pending.answer or ""

        def work():
            started = time.monotonic()
            try:
                with asking(ask if interactive else None):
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

    @app.post(DEPLOYMENTS_ROUTE + "/{name}/answer/{ask_id}")
    async def answer(name: str, ask_id: str, request: Request):
        """The person's answer to a question a request asked through ask_user (see _stream)."""
        pending = asks.get(ask_id)
        if pending is None or pending.deployment != name:
            raise HTTPException(404, "That question is no longer waiting for an answer (the request may have stopped)")
        body = await _read_body(request)
        pending.answer = str(body.get("answer", "")) if isinstance(body, dict) else str(body)
        pending.done.set()
        return {"ok": True}

    @app.post(DEPLOYMENTS_ROUTE + "/{name}/upload")
    async def upload(name: str, request: Request, filename: str = "upload"):
        """Keep a file dropped on a chat page that has `uploads = true`; the reply says where, for the message to name."""
        other = hub.get(name)
        if other is None:
            raise HTTPException(404, f"No running deployment named '{name}'")
        deployment = other.deployment
        if not any(n.params.get("uploads") for n in deployment.nodes_of("web")):
            raise HTTPException(403, f"No chat page of deployment {name} takes uploads: set uploads = true on its web node")
        if int(request.headers.get("content-length") or 0) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"Files can be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        data = await request.body()
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"Files can be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        # A folder of its own per upload, so two files with the same name never replace each other
        folder = UPLOAD_DIR / secrets.token_hex(4)
        target = folder / _safe_filename(filename)
        (deployment.root / folder).mkdir(parents=True, exist_ok=True)
        (deployment.root / target).write_bytes(data)
        return {"path": target.as_posix(), "name": target.name, "size": len(data)}

    @app.get("/_modulus/files/{path:path}")
    async def output_file(path: str):
        """A file a tool saved under .modulus/outputs/ (a label to print), and nothing else in the project."""
        root = (live.deployment.root / OUTPUT_DIR).resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(404, "No such file")
        return FileResponse(target)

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
            result = await run_in_threadpool(live.reload)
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
            return StreamingResponse(_test_lines(live.deployment.root, body, request),
                                     media_type="application/x-ndjson")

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

    add_memory_routes(app, lambda: live.deployment.memories, token=token)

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
    from modulus.core.testing import ProblemsError, run_test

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


def add_memory_routes(app: FastAPI, memories, token: str | None = None) -> None:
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
    """Serves a deployment's api and web nodes in a background thread (see build_app)."""

    def __init__(self, source, port: int, host: str = "0.0.0.0", token: str | None = None,
                 hub: dict[str, Any] | None = None, starter: Callable[[str], dict[str, Any]] | None = None):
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
