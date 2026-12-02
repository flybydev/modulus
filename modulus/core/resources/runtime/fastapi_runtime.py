import threading
from typing import Dict, Optional

from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool
import uvicorn
from threading import Thread

from modulus.core.resources.task import Task
from modulus.core.resources.deployment import DeploymentRuntime
from modulus.core.resources.memory import ConversationMemory, Memory, VectorMemory

# Routes for inspecting memories (used by the editor). Two path segments, so no task route
# (/<task>) can collide with them
MEMORY_ROUTE = "/_modulus/memory"


class FastAPIRuntime(DeploymentRuntime):
    def start(self, tasks: list[Task], port: int, memories: Optional[Dict[str, Memory]] = None):
        app = FastAPI()

        if not tasks:
            raise ValueError("FastAPI runtime requires at least one task to expose.")

        # Agents keep per-request state (last tool calls, memory events), so tasks run one at a
        # time. They run in a worker thread so the server stays responsive while one does.
        task_lock = threading.Lock()

        def run_task(task: Task, input_data):
            with task_lock:
                return task.start(input_data)

        # A closure per task. (Not a `task=task` default argument: FastAPI treats every handler
        # argument as a request parameter and deep-copies its default on each request.)
        def make_handler(task: Task):
            async def handler(request: Request):
                input_data = await request.json()
                return await run_in_threadpool(run_task, task, input_data)
            return handler

        for task in tasks:
            app.post(f"/{task.name}")(make_handler(task))

        if memories:
            add_memory_routes(app, memories)

        # Run in a separate thread to avoid blocking
        thread = Thread(
            target=uvicorn.run,
            args=(app,),
            kwargs={"host": "0.0.0.0", "port": port},
            daemon=True
        )
        thread.start()


def add_memory_routes(app: FastAPI, memories: Dict[str, Memory]) -> None:
    """
        GET    /_modulus/memory                     every memory's summary
        GET    /_modulus/memory/<name>?q=&offset=   vector: newest items, or search results for q
                                                    conversation: live sessions and their turns
        POST   /_modulus/memory/<name>              vector: add {"text": "..."}
        DELETE /_modulus/memory/<name>/<id>         vector: delete an item; conversation: forget a session
    """
    def get(name: str) -> Memory:
        memory = memories.get(name)
        if memory is None:
            raise HTTPException(404, f"No memory named '{name}'")
        return memory

    @app.get(MEMORY_ROUTE)
    async def list_memories():
        return [await run_in_threadpool(m.describe) for m in memories.values()]

    @app.get(MEMORY_ROUTE + "/{name}")
    async def read_memory(name: str, q: str = "", offset: int = 0, limit: int = 50):
        memory = get(name)
        if isinstance(memory, ConversationMemory):
            return {"memory": memory.describe(), "sessions": memory.sessions()}
        if q.strip():
            # min_score=-1: show every match with its score, so it's clear why something isn't recalled
            hits = await run_in_threadpool(memory.search, q, max(1, min(limit, 50)), -1.0)
            return {"memory": memory.describe(), "query": q, "items": [h.to_dict() for h in hits],
                    "min_score": memory.min_score}
        items, total = memory.items(offset, limit)
        return {"memory": memory.describe(), "items": [i.to_dict() for i in items], "total": total}

    @app.post(MEMORY_ROUTE + "/{name}")
    async def add_to_memory(name: str, request: Request):
        memory = get(name)
        if not isinstance(memory, VectorMemory):
            raise HTTPException(400, f"Memory '{name}' is a {memory.type} memory; only vector memories take notes")
        text = str((await request.json()).get("text", "")).strip()
        if not text:
            raise HTTPException(400, "text is empty")
        return {"id": await run_in_threadpool(memory.add, text, {"kind": "note", "added_by": "editor"})}

    @app.delete(MEMORY_ROUTE + "/{name}/{item_id}")
    async def delete_from_memory(name: str, item_id: str):
        memory = get(name)
        removed = memory.clear(item_id) if isinstance(memory, ConversationMemory) else memory.delete(item_id)
        if not removed:
            raise HTTPException(404, f"Nothing with id '{item_id}' in memory '{name}'")
        return {"deleted": item_id}
