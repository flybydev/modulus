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
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modulus.core import budget
from modulus.core.crash import scrub_secrets
from modulus.core.models.deployment import REPLY_NODES, SERVER_NODES, DeploymentConfig, NodeConfig
from modulus.core.nodes import NodeType, NodeTypes, SinkContext, SourceContext, load_node_types
from modulus.core.reply import with_answer, with_reply_to
from modulus.core.resources.agent import Budget
from modulus.core.resources.agent.budget import NO_LIMIT
from modulus.core.resources.flow import Flow, FlowError, plain_text
from modulus.core.resources.human import Waiting, unattended_reporter, waiting, worker_info
from modulus.core.resources.memory import Memory
from modulus.core.serving.polling import Poller
from modulus.core.serving.sweeper import Sweeper
from modulus.core.state import leases, locks
from modulus.core.state.store import Conflict, LocalStateStore, StateStore

# What a trigger may define to hear about the runs it started (see Deployment._conversation_nodes)
CONVERSATION_HOOKS = ("ask", "progress", "failed", "notify")


# How much of a question nobody could answer is kept in the run's record
REFUSED_LENGTH = 1000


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
    reply_to: Any = None            # where a source node's answers go (JSON-serializable, or None)
    began: float | None = None      # when it got its turn (`started` counts waiting for the runs ahead)
    stop_reason: str | None = None  # why it's being stopped, when that wasn't a person
    output: str | None = None       # what the last flow it ran answered (printed by -p when no reply was reached)

    def own_limit(self) -> float | None:
        """Its max_cost, or None when that's only what is left above the chat's budget (for automatic work): it ends with the turn."""
        above = self.budget.parent if self.budget is not None else None
        while above is not None and (above.apart or above.limit != self.max_cost):
            above = above.parent
        return self.max_cost if above is None else None

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "node": self.origin, "query": (self.query or "")[:200], "started": self.started,
                "step": self.step, "waiting": self.waiting, "stopping": self.cancel.is_set()}


# The pack whose reply nodes answer a run, by the type of the deployment node that started it
CHAT_PACKS = {"terminal": "terminal", "web": "web", "api": "api"}


def _answer(event: "Event", text: str) -> None:
    """A reply node answers the person waiting on the run (a chat, an API request); several answers join up."""
    if event.responded and event.response:
        event.response = f"{event.response}\n\n{text}"
    else:
        event.response, event.responded = text, True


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
                 vars: dict[str, Any] | None = None, node_types: NodeTypes | None = None,
                 state: StateStore | None = None, telemetry: dict[str, Any] | None = None):
        self.name = config.name
        # [telemetry] in force (modulus.core.telemetry.settings), or None: each run is then sent as a trace
        self.telemetry = telemetry
        self.config = config
        self.flows = flows
        # agent name -> its memories, so they can be inspected through the deployment
        self.memories = memories or {}
        self.root = root
        self.state: StateStore = state if state is not None else LocalStateStore(self.root / ".modulus")
        self.vars: dict[str, Any] = dict(vars) if vars else {}
        self.node_types: NodeTypes = node_types if node_types is not None else load_node_types(self.root)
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
        self._routes_lock = threading.Lock()
        self._source_routes_cache: dict[str, list[tuple[str, str, Callable[..., Any]]]] = {}
        self.poller = Poller(self)
        self.sweeper = Sweeper(self)

    def nodes_of(self, *types: str) -> list[NodeConfig]:
        return [n for n in self.config.nodes.values() if n.type in types]

    def _node_type(self, node: NodeConfig) -> NodeType | None:
        if node.type != "node":
            return None
        return self.node_types.get(node.node_type)

    def source_nodes(self) -> list[NodeConfig]:
        return [n for n in self.nodes_of("node") if (nt := self._node_type(n)) is not None and nt.kind == "trigger"]

    def scheduled_nodes(self) -> list[NodeConfig]:
        """Triggers that fire on their own (a schedule's due(), or poll()), which the sweeper looks after."""
        return [n for n in self.source_nodes() if (nt := self._node_type(n)) is not None
                and (nt.has_callable("due") or nt.has_callable("poll"))]

    def _is_polled(self, origin: str) -> bool:
        node = self.config.nodes.get(origin)
        nt = self._node_type(node) if node is not None else None
        try:
            return nt is not None and nt.kind == "trigger" and nt.has_callable("poll")
        except Exception:
            return False   # its node.py can't be loaded, which is reported where that matters

    @property
    def serves_http(self) -> bool:
        # A schedule doesn't listen for anything, so a flow with only schedules needs no server
        listening = [n for n in self.source_nodes() if n not in self.scheduled_nodes()]
        return bool(self.nodes_of(*SERVER_NODES)) or bool(listening)

    def _node_config(self, node: NodeConfig, nt: NodeType) -> dict[str, Any]:
        params = {k: v for k, v in node.params.items() if k != "type"}
        return nt.resolve_config(params, self.vars)

    def _sink_context(self, node: NodeConfig) -> SinkContext:
        return SinkContext(root=self.root, vars=self.vars, node=f"{self.name}/{node.name}",
                           _log=lambda text: print(f"[{node.name}] {text}", flush=True))

    def _source_context(self, node: NodeConfig) -> SourceContext:
        def start_run(text: str, reply_to: Any = None, session_id: str | None = None,
                      max_cost: float | None = None, run_id: str | None = None) -> str:
            event = Event(node.name, reply_to=reply_to, max_cost=max_cost)
            event.id = run_id or event.id
            try:
                event.record = self.run_store.create(event.id, node.name, text, session_id, reply_to=reply_to,
                                                     once=run_id is not None, max_cost=max_cost)
            except Conflict:
                return event.id   # started before, by this process or another
            except OSError as e:
                if run_id is not None:
                    raise   # unsaved, it could start twice
                self._warn_unsaved(e)
            self._push_in_background(event, text, session_id)
            return event.id

        def runs() -> list[dict[str, Any]]:
            active = {e.id: e for e in self.active_runs()}
            result: list[dict[str, Any]] = []
            for record in self.run_store.list():
                data = dict(record.data)
                live = active.get(record.id)
                if live is not None and live.step is not None:
                    data["step"] = live.step
                result.append({
                    "id": record.id,
                    "status": data.get("status"),
                    "step": data.get("step"),
                    "reply_to": data.get("reply_to"),
                    "node": data.get("node"),
                    "started": data.get("started"),
                    "updated": data.get("updated"),
                    "error": data.get("error"),
                    "cost": data.get("cost"),
                    "wait": data.get("wait"),
                })
            return result

        return SourceContext(
            root=self.root,
            vars=self.vars,
            _start_run=start_run,
            _resume_waiting=self.resume_waiting,
            _runs=runs,
            _stop=self.stop,
            _log=lambda text: print(f"[{node.name}] {text}", flush=True),
        )

    def source_routes(self, node_name: str) -> list[tuple[str, str, Callable[..., Any]]] | None:
        """HTTP routes declared by source node `node_name`, or None if no such source node exists."""
        node = self.config.nodes.get(node_name)
        if node is None:
            return None
        nt = self._node_type(node)
        if nt is None or nt.kind != "trigger":
            return None
        with self._routes_lock:
            cached = self._source_routes_cache.get(node_name)
            if cached is None:
                raw = nt.module().routes(self._node_config(node, nt), self._source_context(node))
                cached = [(str(m).upper(), str(p) if str(p).startswith("/") else "/" + str(p), h)
                          for m, p, h in raw]
                self._source_routes_cache[node_name] = cached
            return cached

    def _downstream_sinks(self, origin: str) -> list[NodeConfig]:
        """All sink nodes reachable from `origin` in the deployment graph."""
        sinks: list[NodeConfig] = []
        seen: set[str] = {origin}
        queue = list(self.consumers.get(origin, []))
        while queue:
            node = queue.pop(0)
            if node.name in seen:
                continue
            seen.add(node.name)
            nt = self._node_type(node)
            if nt is not None and nt.kind == "reply":
                sinks.append(node)
            if node.type not in REPLY_NODES:
                queue.extend(self.consumers.get(node.name, []))
        return sinks

    def _conversation_nodes(self, origin: str) -> list[NodeConfig]:
        """
        The nodes that hear about a run started at `origin`, its questions, progress and failures: the trigger itself,
        when it defines any of ask/progress/failed/notify, else the reply nodes downstream of it.
        """
        from modulus.core.reply import replies_on
        if not replies_on():
            return []   # one request with -p: nobody to talk to
        node = self.config.nodes.get(origin)
        nt = self._node_type(node) if node is not None else None
        if node is not None and nt is not None and nt.kind == "trigger":
            try:
                if any(nt.has_callable(name) for name in CONVERSATION_HOOKS):
                    return [node]
            except Exception as e:
                print(f"[modulus] warning: trigger '{origin}' can't be loaded: {e}", file=sys.stderr)
        return self._downstream_sinks(origin)

    def _origin_type(self, origin: str) -> str:
        node = self.config.nodes.get(origin)
        return node.type if node is not None else ""

    def ports(self) -> dict[int, list[str]]:
        """The ports this serves HTTP on, and the trigger (source) nodes each one serves."""
        from modulus.core.nodes import _resolve
        configured = self.config.params.get("ports")
        if isinstance(configured, dict):
            result: dict[int, list[str]] = {}
            for name, value in configured.items():
                result.setdefault(int(_resolve(value, self.vars)), []).append(name)
            return dict(sorted(result.items()))
        if self.serves_http and self.config.port is not None:
            listening = [n.name for n in self.source_nodes() if n not in self.scheduled_nodes()]
            return {int(self.config.port): [n.name for n in self.nodes_of(*SERVER_NODES)] + listening}
        return {}

    def _hook(self, node: NodeConfig, name: str) -> Callable[..., object] | None:
        """A trigger's or reply's function `name`, called with the node's settings and context last. None without one."""
        nt = self._node_type(node)
        if nt is None or nt.kind not in ("reply", "trigger"):
            return None
        fn = getattr(nt.module(), name, None)
        if not callable(fn):
            return None
        return lambda *args: fn(*args, self._node_config(node, nt), self._sink_context(node))

    def _record_refused(self, event: Event, question: str) -> None:
        """Keep a question that nobody could answer in the run's record: a tool may hide that it was refused."""
        if event.record is None:
            return
        with event.record._lock:
            event.record.data.setdefault("refused", []).append({
                "question": scrub_secrets(question)[:REFUSED_LENGTH],
                "step": worker_info().get("role") or event.step, "when": time.time()})
        event.record.save()

    def _call_sink(self, node: NodeConfig, name: str, *args: Any) -> bool:
        """Call a node's function `name`, if it has one (False without). A failure is only warned about."""
        hook = self._hook(node, name)
        if hook is None:
            return False
        try:
            hook(*args)
        except Exception as e:
            print(f"[modulus] warning: node '{node.name}' {name}() failed: {e}", file=sys.stderr)
        return True

    def _notify_sinks(self, sinks: list[NodeConfig], reply_to: Any, text: str) -> None:
        notified = [self._call_sink(sink, "notify", reply_to, text) for sink in sinks]
        if not any(notified):
            print(f"[modulus] warning: {text}", file=sys.stderr)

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
        return RunStore(self.root, self.name, self.config.params.get("keep_runs"), store=self.state)

    def resume(self, run_id: str, on_event=None, event: Event | None = None) -> Event:
        """
        Carry on with a run that was stopped, failed, or whose process ended: from the step it was on.
        Raises ValueError if there's no such run to resume.
        """
        record = self.run_store.find(run_id)
        if record is None:
            raise ValueError(f"There's no paused run {run_id!r} in deployment {self.name}")
        event = self._resumed(record, event)
        record.set(status="running", pid=os.getpid(), error=None)
        # What the run spent before, for the chat to show the whole run's totals. The flow charges the cost
        # to its own budget (Checkpoint.carry).
        usage = record.usage()
        if on_event is not None and any(usage.values()):
            on_event({"event": "usage_carried", **usage})
        return self.push(record.data["node"], record.data["text"], record.data.get("session_id"), on_event, event,
                         reply_to=event.reply_to)

    @staticmethod
    def _resumed(record: Any, event: Event | None = None) -> Event:
        """The event that carries on with a run, under the limit it had unless `event` sets another, which is kept instead."""
        event = event or Event(record.data["node"])
        event.id, event.origin, event.record = record.id, record.data["node"], record
        event.reply_to = record.data.get("reply_to")
        if event.max_cost is None:
            event.max_cost = record.data.get("max_cost")
        else:
            record.data["max_cost"] = None if event.max_cost == NO_LIMIT else event.max_cost
        return event

    def push(self, origin: str, text: str, session_id: str | None = None, on_event=None,
             event: Event | None = None, reply_to: Any = None, held: dict[str, leases.Lease] | None = None) -> Event:
        """
        Send a value from node `origin` through the deployment. Failures don't raise: they end the
        event with `error` set, and the trace of what ran before. So does stopping it (see stop).
        The run is checkpointed as it goes, so a stopped or failed one can be resumed (see resume).
        `held` are the locks it waited for and has now, by name (see Sweeper).
        """
        event = event or Event(origin)
        if reply_to is not None:
            event.reply_to = reply_to
        event.session_id, event.query = session_id, text
        if event.record is None:
            try:
                event.record = self.run_store.create(event.id, origin, text, session_id, reply_to=event.reply_to,
                                                     max_cost=event.own_limit())
                self.run_store.carry_worktree(event.record)
            except OSError as e:   # a read-only project still runs, without pausing
                self._warn_unsaved(e)
        sinks = self._conversation_nodes(origin)
        # The node that asks a person what the run needs to know: such a run can wait for the answer without a thread
        asker = None
        if event.reply_to is not None and event.record is not None:
            asker = next((sink for sink in sinks if self._hook(sink, "ask")), None)
        traced = None
        if self.telemetry:
            from modulus.core.telemetry import RunTrace
            traced = RunTrace(self.telemetry, self.name, event.id, text, session_id)
        event.on_event = self._tracker(event, sinks, [traced.on_event] if traced else [], on_event)

        with self._runs_lock:
            self.runs[event.id] = event
        try:
            turn = self._wait_for_turn(event)
            if turn is None:
                event.error = {"message": "Stopped before it started", "flow": None, "step": None, "stopped": True}
                self._tell_failed(event, sinks)
                return event
            wait: Waiting | None = None
            try:
                wait = self._run_nodes(event, text, sinks, asker, held)
            finally:
                turn.release()
                for lease in (held or {}).values():
                    lease.release()     # the run ended before the step that needed it
                self._record_end(event, wait, sinks, asker)
                if event.error is not None:
                    self._tell_failed(event, sinks)
        finally:
            with self._runs_lock:
                self.runs.pop(event.id, None)
            if traced is not None:
                traced.finish((event.error or {}).get("message"), event.cost)
        return event

    def _push_in_background(self, event: Event, text: str, session_id: str | None,
                            held: dict[str, leases.Lease] | None = None) -> None:
        threading.Thread(target=self.push, args=(event.origin, text, session_id), kwargs={"event": event, "held": held},
                         daemon=True).start()

    def _warn_unsaved(self, error: OSError) -> None:
        print(f"[modulus] {self.name}: runs can't be saved, so they can't be resumed: {error}", file=sys.stderr)

    def _tracker(self, event: Event, sinks: list[NodeConfig], first: list[Callable[[dict[str, Any]], None]],
                 watcher: Callable[[dict[str, Any]], None] | None) -> Callable[[dict[str, Any]], None]:
        """What a run's progress events go to: its trace, its record, whoever watches it, and the nodes that show it."""
        def track(progress: dict[str, Any]) -> None:
            for follow in first:
                follow(progress)
            if progress.get("event") == "turn_done" and event.record is not None:
                event.record.add_usage(progress)
            if progress.get("event") == "step":
                event.step = progress.get("step")
                if event.record is not None and not progress.get("depth"):
                    event.record.data["step"] = event.step
            if watcher:
                watcher(progress)
            # What a background helper does in between its start and end isn't the conversation's progress
            for sink in sinks if not progress.get("in_background") else ():
                self._call_sink(sink, "progress", event.reply_to, progress)
        return track

    def _wait_for_turn(self, event: Event) -> "threading.Lock | None":
        """Wait for the requests ahead, and return the lock to release after this one. None if it's stopped meanwhile."""
        conversation = event.session_id
        if conversation is None and event.reply_to is not None:
            conversation = event.id     # it answers someone of its own
        if self.config.params.get("one_at_a_time"):
            conversation = None
        turn = self.locks.get(conversation)
        while not turn.acquire(timeout=0.2):
            if event.cancel.is_set():
                return None
        return turn

    def _run_nodes(self, event: Event, text: str, sinks: list[NodeConfig], asker: NodeConfig | None,
                   held: dict[str, leases.Lease] | None) -> Waiting | None:
        """Run what follows the event's node. Returns what the run has to wait for, or None; a failure is in event.error."""
        polled = self._is_polled(event.origin)
        event.waiting, event.began = False, time.time()
        try:
            with (
                with_reply_to(event.reply_to),
                with_answer(lambda text: _answer(event, text), CHAT_PACKS.get(self._origin_type(event.origin))),
                waiting((lambda question, choices: secrets.token_urlsafe(24)) if asker is not None else None),
                unattended_reporter(lambda q: self._record_refused(event, q)) if polled else nullcontext(),
                locks.lock_context(on_release=self.sweeper.lock_released, preacquired=held),
                budget.budget_context(self.root, self.state, event.id,
                                      on_warn=lambda text: self._notify_sinks(sinks, event.reply_to, text)),
            ):
                self._deliver_from(event.origin, text, event, depth=0)
        except Waiting as wait:
            return wait
        except FlowError as e:
            print(f"[modulus] {self.name}: {e}", file=sys.stderr)
            event.error = {"message": (e.stopped and event.stop_reason) or str(e), "flow": e.flow, "step": e.step,
                           "stopped": e.stopped}
        except Exception as e:
            print(f"[modulus] {self.name}: {event.origin} failed:", file=sys.stderr)
            traceback.print_exc()
            event.error = {"message": f"{type(e).__name__}: {e}", "flow": None, "step": None}
        except BaseException:
            # Ctrl+C where no chat turns it into a stop (-p, replay, evals): it goes on up, and the run is paused
            event.cancel.set()
            event.error = {"message": "Interrupted", "flow": None, "step": event.step, "stopped": True}
            raise
        return None

    def _record_end(self, event: Event, wait: Waiting | None, sinks: list[NodeConfig], asker: NodeConfig | None) -> None:
        """Save how the run ended: done, failed, stopped, or waiting for something."""
        if event.record is None:
            return
        if wait is None and event.error is None:
            # Done: nothing to resume, kept as history (see modulus.core.runs)
            event.record.finish(event.response, event.cost, event.trace)
            self.run_store.prune()
            return
        event.record.record_outcome(event.cost, event.trace)
        if wait is not None:
            self._leave_waiting(event, wait, sinks, asker)
        elif event.error is not None:
            event.record.set(status="paused" if event.error.get("stopped") else "failed",
                             error=event.error["message"], step=event.error.get("step") or event.step)

    def _leave_waiting(self, event: Event, wait: Waiting, sinks: list[NodeConfig], asker: NodeConfig | None) -> None:
        """Save what the run waits for, then see to it that somebody ends the wait: the sweeper, or the person asked."""
        step = wait.step or event.step
        if wait.kind == "lock":
            what: dict[str, Any] = {"kind": "lock", "lock": wait.lock}
        elif wait.kind == "budget":
            what = {"kind": "budget"}
        else:
            what = {"key": wait.wait_key, "question": wait.question, "choices": wait.choices}
        event.record.set(status="waiting", step=step, wait={**what, "step": step, "when": time.time()})
        if wait.kind == "lock":
            # It may have been released before this run was saved as waiting for it
            if wait.lock and leases.holder(self.state, locks.lease_name(wait.lock)) is None:
                self.sweeper.lock_released(wait.lock)
        elif wait.kind == "budget":
            settings = budget.load_budget_config(self.root)
            cap = f" (${settings.monthly:.2f})" if settings is not None else ""
            self._notify_sinks(sinks, event.reply_to, f"Monthly budget{cap} is spent; this run is waiting. "
                                                      f"Raise [budget] monthly in modulus.toml to resume.")
        elif asker is not None and (ask := self._hook(asker, "ask")) is not None:
            try:
                ask(event.reply_to, wait.question, wait.choices, wait.wait_key)
            except Exception as e:
                print(f"[modulus] warning: sink '{asker.name}' ask() failed: {e}", file=sys.stderr)
                event.error = {"message": f"{type(e).__name__}: {e}", "flow": None, "step": step}
                event.record.set(status="failed", error=event.error["message"], step=step, wait=None)

    def _tell_failed(self, event: Event, sinks: list[NodeConfig]) -> None:
        assert event.error is not None
        for sink in sinks:
            self._call_sink(sink, "failed", event.reply_to, event.error["message"])

    def resume_waiting(self, wait_key: str, answer: str) -> str:
        """Deliver `answer` to a waiting run by `wait_key`, resume it in the background, and return its run_id."""
        return self.carry_on(self.run_store.claim_wait(wait_key, answer))

    def carry_on(self, record: Any, held: dict[str, leases.Lease] | None = None) -> str:
        """Go on with a waiting run this process just claimed, in the background, from the step it was on. Returns its id."""
        self._push_in_background(self._resumed(record), record.data.get("text", ""), record.data.get("session_id"), held)
        return record.id

    def active_runs(self) -> list[Event]:
        """Snapshot of currently active or waiting runs."""
        with self._runs_lock:
            return list(self.runs.values())

    def stop(self, run_id: str | None = None) -> list[str]:
        """Stop one request (or all of them). Returns the ids that were asked to stop."""
        targets = [e for e in self.active_runs() if run_id in (None, e.id)]
        stopped: list[str] = []
        for event in targets:
            event.cancel.set()
            stopped.append(event.id)
        return stopped + [rid for rid in self.run_store.stop_waiting(run_id) if rid not in stopped]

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

        if node.type == "node":
            self._call_sink(node, "send", event.reply_to, value)
            return

        if node.type == "flow":
            flow = self.flows[node.flow]
            started = time.monotonic()
            if event.on_event:
                event.on_event({"event": "flow", "node": node.name, "flow": flow.name})
            # This run's own budget, under the request's: the flow is shared by every task and helper running it at
            # once, so reading back its last budget charged this run with whichever of them started last
            spent = Budget(None, event.budget, owner=f"the flow {flow.name}")
            try:
                try:
                    result = flow.run(value, session_id=event.session_id, query=event.query, on_event=event.on_event,
                                      cancel=event.cancel, budget=spent, max_cost=event.max_cost,
                                      checkpoint=event.record.checkpoint(node.name) if event.record is not None else None)
                finally:
                    event.cost += spent.spent
            except FlowError as e:
                event.trace.append({"node": node.name, "flow": flow.name, "input": value, "output": None,
                                    "steps": e.trace, "error": str(e), "elapsed": round(time.monotonic() - started, 3)})
                raise
            event.trace.append({"node": node.name, "flow": flow.name, "input": value, "output": result.output,
                                "steps": result.trace, "elapsed": round(time.monotonic() - started, 3)})
            event.output = result.output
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
                             input_schema=json.loads(json.dumps(node.params.get("input_schema") or {})))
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
