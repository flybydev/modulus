# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Runs a deployment: a graph of input/output nodes and flows.

A value starts at a source node (a text node when the deployment starts, an api, web or terminal
node when a request arrives) and is passed to every node whose `input` is that node. Flow nodes run
their flow on it and pass the output on; console and file nodes write it out; when it gets back to
the api, web or terminal node the request came in on, it becomes the response.
"""
import json
import os
import secrets
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modulus.core.models.deployment import REPLY_NODES, SERVER_NODES, DeploymentConfig, NodeConfig
from modulus.core.resources.flow import Flow, FlowError, plain_text
from modulus.core.resources.memory import Memory


@dataclass
class Event:
    """One value travelling through the deployment, from the node it started at."""
    origin: str
    session_id: str | None = None
    query: str | None = None
    response: str | None = None
    responded: bool = False
    trace: list[dict[str, Any]] = field(default_factory=list)
    # Called with progress events as flows run (see Flow.run), for chats that show it live
    on_event: Callable[[dict[str, Any]], None] | None = None
    # Why there's no response, when something failed: {"message", "flow", "step", "stopped"}
    error: dict[str, Any] | None = None
    # Set to stop it (see Deployment.stop); the flows stop at their next step, or an agent's next token
    cancel: threading.Event = field(default_factory=threading.Event)
    id: str = field(default_factory=lambda: secrets.token_hex(6))
    started: float = field(default_factory=time.time)
    step: str | None = None      # what's running now, for the list of runs
    # A limit on what this request may cost, in dollars, in place of its flows' own max_cost, and the
    # budget it spends from too (a chat's limit for the whole session)
    max_cost: float | None = None
    budget: Any = None
    # What its model calls cost, in dollars, once it's done
    cost: float = 0.0
    waiting: bool = True            # queued behind another request
    record: Any = None              # its run file, to pause and resume it (modulus.core.runs)

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "node": self.origin, "query": (self.query or "")[:200], "started": self.started,
                "step": self.step, "waiting": self.waiting, "stopping": self.cancel.is_set()}


class SessionLocks:
    """
    One lock per conversation: requests in different conversations run at the same time (each flow step
    runs its own copy of an agent), while a conversation's requests take turns, so a follow-up sees the
    answer before it. Requests without a session id share one lock. With `one_at_a_time = true` under
    [deployment], every request takes its turn.
    """

    def __init__(self):
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, session_id: str | None) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(session_id or "", threading.Lock())


def request_text(body: Any):
    """
    Turn a request body into (flow input text, session_id). JSON objects lose their `session_id`
    (it selects the conversation, it isn't part of the request), and a lone string field becomes
    just its value.
    """
    session_id = None
    if isinstance(body, dict) and "session_id" in body:
        body = dict(body)
        session_id = body.pop("session_id")
        session_id = str(session_id) if session_id not in (None, "") else None
    return plain_text(body), session_id


class Deployment:
    def __init__(self, config: DeploymentConfig, flows: dict[str, Flow],
                 memories: dict[str, dict[str, Memory]] | None = None, root: Path = Path("."),
                 lock: "threading.Lock | None" = None, runs: dict[str, "Event"] | None = None,
                 vars: dict[str, Any] | None = None):
        self.name = config.name
        self.config = config
        self.flows = flows
        # agent name -> its memories, so they can be inspected through the deployment
        self.memories = memories or {}
        self.root = root
        self.vars: dict[str, Any] = dict(vars) if vars else {}
        self.consumers: dict[str, list[NodeConfig]] = {}
        for node in config.nodes.values():
            for source in node.inputs:
                self.consumers.setdefault(source, []).append(node)
        # Requests take turns per conversation (see SessionLocks). A reloaded deployment shares its
        # predecessor's locks, so the two don't overlap either.
        self.locks = lock if isinstance(lock, SessionLocks) else SessionLocks()
        # Requests that are running or waiting for the lock, by id (see stop). Shared with the
        # deployment's earlier versions too, which may still be finishing a request.
        self.runs: dict[str, Event] = runs if runs is not None else {}
        self._runs_lock = threading.Lock()
        self._file_lock = threading.Lock()

    def nodes_of(self, *types: str) -> list[NodeConfig]:
        return [n for n in self.config.nodes.values() if n.type in types]

    @property
    def serves_http(self) -> bool:
        return bool(self.nodes_of(*SERVER_NODES))

    def handle(self, origin: str, body: Any, on_event=None, event: Event | None = None) -> Event:
        """A request arrived at api/web node `origin`: push it through and return the event with its response."""
        text, session_id = request_text(body)
        return self.push(origin, text, session_id, on_event, event)

    def new_event(self, origin: str) -> Event:
        """An event to pass to handle/push, for a caller that needs its id (to stop it) before it runs."""
        return Event(origin)

    @property
    def run_store(self):
        from modulus.core.runs import RunStore
        return RunStore(self.root, self.name, self.config.params.get("keep_runs"))

    def resume(self, run_id: str, on_event=None, event: Event | None = None) -> Event:
        """
        Carry on with a run that was stopped, failed, or whose process ended: from the step it was on.
        Raises ValueError if there's no such run to resume.
        """
        record = self.run_store.find(run_id)
        if record is None:
            raise ValueError(f"There's no paused run {run_id!r} in deployment {self.name}")
        event = event or Event(record.data["node"])
        event.id, event.origin, event.record = record.id, record.data["node"], record
        record.set(status="running", pid=os.getpid(), error=None)
        return self.push(record.data["node"], record.data["text"], record.data.get("session_id"), on_event, event)

    def push(self, origin: str, text: str, session_id: str | None = None, on_event=None,
             event: Event | None = None) -> Event:
        """
        Send a value from node `origin` through the deployment. Failures don't raise: they end the
        event with `error` set, and the trace of what ran before. So does stopping it (see stop).
        The run is checkpointed as it goes, so a stopped or failed one can be resumed (see resume).
        """
        event = event or Event(origin)
        event.session_id, event.query = session_id, text
        if event.record is None:
            try:
                event.record = self.run_store.create(event.id, origin, text, session_id)
            except OSError as e:   # a read-only project still runs, without pausing
                print(f"[modulus] deployment {self.name}: runs can't be saved, so they can't be resumed: {e}", file=sys.stderr)
        watcher = on_event

        def track(progress: dict[str, Any]) -> None:
            if progress.get("event") == "step":
                event.step = progress.get("step")
                if event.record is not None and not progress.get("depth"):
                    event.record.data["step"] = event.step
            if watcher:
                watcher(progress)
        event.on_event = track

        with self._runs_lock:
            self.runs[event.id] = event
        try:
            # Wait for the requests ahead, but give up waiting if this one is stopped meanwhile
            lock = self.locks.get(None if self.config.params.get("one_at_a_time") else session_id)
            while not lock.acquire(timeout=0.2):
                if event.cancel.is_set():
                    event.error = {"message": "Stopped before it started", "flow": None, "step": None, "stopped": True}
                    return event
            try:
                event.waiting = False
                self._deliver_from(origin, text, event, depth=0)
            except FlowError as e:
                print(f"[modulus] deployment {self.name}: {e}", file=sys.stderr)
                event.error = {"message": str(e), "flow": e.flow, "step": e.step, "stopped": e.stopped}
            except Exception as e:
                print(f"[modulus] deployment {self.name}: {origin} failed:", file=sys.stderr)
                traceback.print_exc()
                event.error = {"message": f"{type(e).__name__}: {e}", "flow": None, "step": None}
            finally:
                lock.release()
                if event.record is not None:
                    if event.error is None:
                        # Done: nothing to resume, kept as history (see modulus.core.runs)
                        event.record.finish(event.response, event.cost, event.trace,
                                            keep=self.config.params.get("keep_runs") != 0)
                        self.run_store.prune()
                    else:
                        event.record.record_outcome(event.cost, event.trace)
                        event.record.set(status="paused" if event.error.get("stopped") else "failed",
                                         error=event.error["message"], step=event.error.get("step") or event.step)
        finally:
            with self._runs_lock:
                self.runs.pop(event.id, None)
        return event

    def active_runs(self) -> list[Event]:
        """Snapshot of currently active or waiting runs."""
        with self._runs_lock:
            return list(self.runs.values())

    def stop(self, run_id: str | None = None) -> list[str]:
        """Stop one request (or all of them). Returns the ids that were asked to stop."""
        targets = [e for e in self.active_runs() if run_id in (None, e.id)]
        for event in targets:
            event.cancel.set()
        return [e.id for e in targets]

    def run_text_nodes(self) -> None:
        """Send each text node's text through once, and each file node without an input its file's text."""
        from modulus.core.documents import DocumentError, read_document
        for node in self.nodes_of("text", "file"):
            if node.type == "file":
                if node.inputs or not self.consumers.get(node.name):
                    continue
                try:
                    text = read_document(self.file_path(node))
                except DocumentError as e:
                    print(f"[modulus] {node.name}: {e}", file=sys.stderr)
                    continue
            else:
                text = str(node.params.get("text", ""))
            print(f"[modulus] {node.name}: running")
            event = self.push(node.name, text)
            if event.error:
                print(f"[modulus] {node.name}: {event.error['message']}", file=sys.stderr)

    def file_path(self, node: NodeConfig) -> Path:
        """A file node's file: its path (~ is your home folder), relative to the project unless it's absolute."""
        path = Path(str(node.params.get("path") or f"{node.name}.txt")).expanduser()
        return path if path.is_absolute() else self.root / path

    def _deliver_from(self, source: str, value: str, event: Event, depth: int) -> None:
        if depth > 50:
            raise RuntimeError(f"Deployment {self.name}: nodes are connected in a loop")
        for node in self.consumers.get(source, []):
            self._receive(node, value, event, depth)

    def _receive(self, node: NodeConfig, value: str, event: Event, depth: int) -> None:
        if node.type in REPLY_NODES:
            if node.name == event.origin and not event.responded:
                event.response, event.responded = value, True
            return

        if node.type == "console":
            print(f"[{node.name}] {value}", flush=True)
            return

        if node.type == "file":
            path = self.file_path(node)
            with self._file_lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a" if node.params.get("append") else "w", encoding="utf-8") as f:
                    f.write(value + ("\n" if node.params.get("append") else ""))
            print(f"[modulus] {node.name}: wrote {path}")
            return

        if node.type == "flow":
            flow = self.flows[node.flow]
            started = time.monotonic()
            if event.on_event:
                event.on_event({"event": "flow", "node": node.name, "flow": flow.name})
            try:
                try:
                    result = flow.run(value, session_id=event.session_id, query=event.query, on_event=event.on_event,
                                      cancel=event.cancel, budget=event.budget, max_cost=event.max_cost,
                                      checkpoint=event.record.checkpoint(node.name) if event.record is not None else None)
                finally:
                    spent = getattr(flow, "last_budget", None)
                    event.cost += spent.spent if spent is not None else 0.0
            except FlowError as e:
                event.trace.append({"node": node.name, "flow": flow.name, "input": value, "output": None,
                                    "steps": e.trace, "error": str(e), "elapsed": round(time.monotonic() - started, 3)})
                raise
            event.trace.append({"node": node.name, "flow": flow.name, "input": value, "output": result.output,
                                "steps": result.trace, "elapsed": round(time.monotonic() - started, 3)})
            self._deliver_from(node.name, result.output, event, depth + 1)

    def info(self) -> dict[str, Any]:
        """What the chat page needs to know about this deployment."""
        def flows_into(node: NodeConfig) -> list[str]:
            """The chain of flows that leads back into a node (following each one's first flow input)."""
            names, current, seen = [], node.inputs[0] if node.inputs else None, set()
            while current and current not in seen:
                seen.add(current)
                upstream = self.config.nodes.get(current)
                if upstream is None or upstream.type != "flow":
                    break
                names.insert(0, upstream.flow)
                current = next((i for i in upstream.inputs if self.config.nodes.get(i, None) is not None
                                and self.config.nodes[i].type == "flow"), None)
            return names

        def describe(node: NodeConfig) -> dict[str, Any]:
            entry = {"name": node.name, "type": node.type, "inputs": node.inputs}
            if node.type == "terminal":
                entry.update(flows=flows_into(node), title=str(node.params.get("title") or node.name))
            if node.type in SERVER_NODES:
                entry.update(path=node.path, flows=flows_into(node),
                             title=str(node.params.get("title") or node.name),
                             input_schema=json.loads(json.dumps(node.params.get("input_schema") or {})),
                             uploads=bool(node.params.get("uploads")))
            if node.type == "flow":
                flow = self.flows.get(node.flow)
                entry.update(flow=node.flow, steps=list(flow.config.steps) if flow else [],
                             agents=flow.agent_names() if flow else [],
                             step_types={n: s.type for n, s in flow.config.steps.items()} if flow else {})
            return entry

        return {
            "deployment": self.name,
            "port": self.config.port,
            "nodes": [describe(n) for n in self.config.nodes.values()],
            "memories": [{"agent": agent, "name": name, "type": memory.type}
                         for agent, ms in self.memories.items() for name, memory in ms.items()],
        }
