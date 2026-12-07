# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Fullscreen TUI dashboard for TerminalChat (/dashboard).

Shows live machine stats (CPU, RAM, disk, network), configured providers/models
with pricing and session token/cost usage, and all parallel tasks, agents, and
subagents with live snippets. Arrow keys navigate items and Enter opens that
item's chat view directly.
"""
from __future__ import annotations

from collections import deque
import glob
import os
import platform
import re
import select
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

from rich.columns import Columns
from rich.console import Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from modulus.core.resources.llm.prices import money, price_for


def _fmt_bytes(num: Optional[float]) -> str:
    if num is None or num < 0:
        return "n/a"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(num)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def _fmt_rate(bps: Optional[float]) -> str:
    if bps is None or bps < 0:
        return "—"
    return f"{_fmt_bytes(bps)}/s"


def _fmt_duration(seconds: float) -> str:
    total = int(round(max(0.0, seconds)))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60}s"
    return f"{total // 3600}h {total % 3600 // 60}m"


def _clip(text: str, width: int) -> str:
    clean = " ".join(str(text or "").split())
    if width <= 1:
        return clean[:width]
    return clean if len(clean) <= width else clean[: width - 1] + "…"


_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def _bar(pct: Optional[float], width: int = 10) -> str:
    if pct is None:
        return ""
    clamped = max(0.0, min(100.0, pct))
    filled = int(round((clamped / 100.0) * width))
    return "[" + ("#" * filled) + ("-" * (width - filled)) + f"] {clamped:3.0f}%"


def _sparkline(
    values: Sequence[float],
    width: int = 36,
    min_val: float = 0.0,
    max_val: Optional[float] = 100.0,
) -> str:
    """Render a right-aligned Unicode block sparkline of recent samples."""
    width = max(4, width)
    if not values:
        return "·" * width
    recent = list(values)[-width:]
    hi = max_val if max_val is not None else max(max(recent), min_val + 1.0)
    span = max(1e-9, hi - min_val)
    chars: List[str] = []
    n_blocks = len(_SPARK_BLOCKS) - 1
    for v in recent:
        norm = max(0.0, min(1.0, (float(v) - min_val) / span))
        idx = int(round(norm * n_blocks))
        chars.append(_SPARK_BLOCKS[idx])
    pad = "·" * max(0, width - len(chars))
    return pad + "".join(chars)


def _memory_stats() -> Tuple[Optional[int], Optional[int]]:
    """Return (used_bytes, total_bytes) using OS-native probes with no third-party deps."""
    if sys.platform == "darwin":
        try:
            total_out = subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"], stderr=subprocess.DEVNULL, timeout=1.0
            ).decode().strip()
            total = int(total_out)
            vm_out = subprocess.check_output(
                ["vm_stat"], stderr=subprocess.DEVNULL, timeout=1.0
            ).decode()
            page_size = 4096
            pages: Dict[str, int] = {}
            for line in vm_out.splitlines():
                if "page size of" in line:
                    for tok in line.split():
                        if tok.isdigit():
                            page_size = int(tok)
                            break
                elif ":" in line:
                    key, val = line.split(":", 1)
                    val = val.strip().rstrip(".")
                    if val.isdigit():
                        pages[key.strip()] = int(val)
            active = pages.get("Pages active", 0)
            wired = pages.get("Pages wired down", 0)
            compressed = pages.get("Pages occupied by compressor", 0)
            used = (active + wired + compressed) * page_size
            return min(used, total), total
        except Exception:
            return None, None

    if os.path.exists("/proc/meminfo"):
        try:
            info: Dict[str, int] = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if ":" in line:
                        key, rest = line.split(":", 1)
                        parts = rest.split()
                        if parts and parts[0].isdigit():
                            info[key.strip()] = int(parts[0]) * 1024
            total = info.get("MemTotal")
            avail = info.get("MemAvailable", info.get("MemFree"))
            if total is not None and avail is not None:
                return max(0, total - avail), total
        except Exception:
            return None, None

    return None, None


def _network_stats() -> Dict[str, Any]:
    """Return local IP and cumulative RX/TX bytes when available."""
    ip = "127.0.0.1"
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.1)
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
        finally:
            sock.close()
    except Exception:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "n/a"

    rx_bytes: Optional[int] = None
    tx_bytes: Optional[int] = None
    if os.path.exists("/proc/net/dev"):
        try:
            rx_total = 0
            tx_total = 0
            with open("/proc/net/dev", "r", encoding="utf-8") as f:
                for line in f.readlines()[2:]:
                    if ":" not in line:
                        continue
                    iface, data = line.split(":", 1)
                    if iface.strip() == "lo":
                        continue
                    cols = data.split()
                    if len(cols) >= 9:
                        rx_total += int(cols[0])
                        tx_total += int(cols[8])
            rx_bytes, tx_bytes = rx_total, tx_total
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["netstat", "-ibn"], stderr=subprocess.DEVNULL, timeout=1.0
            ).decode()
            seen = set()
            rx_total = 0
            tx_total = 0
            for line in out.splitlines()[1:]:
                cols = line.split()
                if len(cols) < 10:
                    continue
                iface = cols[0]
                if iface.startswith("lo") or "<Link#" not in cols[2]:
                    continue
                if iface in seen:
                    continue
                seen.add(iface)
                if cols[6].isdigit() and cols[9].isdigit():
                    rx_total += int(cols[6])
                    tx_total += int(cols[9])
            if seen:
                rx_bytes, tx_bytes = rx_total, tx_total
        except Exception:
            pass

    return {"ip": ip, "rx_bytes": rx_bytes, "tx_bytes": tx_bytes}


def _gpu_stats() -> Optional[Dict[str, Any]]:
    """Return GPU utilization percent and name when available, or None."""
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=utilization.gpu,name", "--format=csv,noheader,nounits"],
                stderr=subprocess.DEVNULL,
                timeout=0.5,
            ).decode()
            for line in out.splitlines():
                if "," in line:
                    pct_s, name = line.split(",", 1)
                    return {"pct": max(0.0, min(100.0, float(pct_s.strip()))), "name": name.strip() or "GPU"}
        except Exception:
            pass

    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"],
                stderr=subprocess.DEVNULL,
                timeout=0.5,
            ).decode(errors="replace")
            m = re.search(r'"(?:Device Utilization %|GPU Activity\(%\))"\s*=\s*(\d+)', out)
            if m:
                pct = max(0.0, min(100.0, float(m.group(1))))
                nm = re.search(r'"model"\s*=\s*"([^"]+)"', out)
                name = nm.group(1).strip() if nm else "GPU"
                return {"pct": pct, "name": name}
        except Exception:
            pass

    for path in sorted(glob.glob("/sys/class/drm/card*/device/gpu_busy_percent")):
        try:
            with open(path, "r", encoding="utf-8") as f:
                val = float(f.read().strip())
            return {"pct": max(0.0, min(100.0, val)), "name": "GPU"}
        except Exception:
            continue

    return None


def _battery_stats() -> Optional[Dict[str, Any]]:
    """Return battery percentage and charging status when a battery is present, or None."""
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["pmset", "-g", "batt"], stderr=subprocess.DEVNULL, timeout=0.5
            ).decode(errors="replace")
            for line in out.splitlines():
                if "InternalBattery" in line or "%" in line:
                    m = re.search(r"(\d+)%", line)
                    if m:
                        pct = max(0.0, min(100.0, float(m.group(1))))
                        low = line.lower()
                        if "discharging" in low:
                            status = "batt"
                            charging = False
                        elif "not charging" in low:
                            status = "ac"
                            charging = False
                        elif "charged" in low or (pct >= 100.0 and "ac power" in out.lower()):
                            status = "full"
                            charging = False
                        elif "charging" in low:
                            status = "chg"
                            charging = True
                        else:
                            status = "ac" if "ac power" in out.lower() else "batt"
                            charging = False
                        return {"pct": pct, "charging": charging, "status": status}
        except Exception:
            pass
        return None

    for cap_path in sorted(glob.glob("/sys/class/power_supply/BAT*/capacity")):
        try:
            with open(cap_path, "r", encoding="utf-8") as f:
                pct = max(0.0, min(100.0, float(f.read().strip())))
            status_path = os.path.join(os.path.dirname(cap_path), "status")
            raw_status = ""
            if os.path.exists(status_path):
                with open(status_path, "r", encoding="utf-8") as f:
                    raw_status = f.read().strip().lower()
            if raw_status == "charging":
                status, charging = "chg", True
            elif raw_status == "full":
                status, charging = "full", False
            else:
                status, charging = "batt", False
            return {"pct": pct, "charging": charging, "status": status}
        except Exception:
            continue

    return None


def collect_machine_info() -> Dict[str, Any]:
    """Collect standard machine info (host, OS, CPU, GPU, RAM, disk, battery, network)."""
    cpus = os.cpu_count() or 1
    try:
        load1, load5, load15 = os.getloadavg()
        cpu_pct = min(100.0, (load1 / max(1, cpus)) * 100.0)
    except Exception:
        load1 = load5 = load15 = None
        cpu_pct = None

    ram_used, ram_total = _memory_stats()
    ram_pct = (ram_used / ram_total * 100.0) if (ram_used is not None and ram_total) else None

    try:
        disk = shutil.disk_usage(os.getcwd())
        disk_used, disk_total = disk.used, disk.total
        disk_pct = (disk.used / disk.total * 100.0) if disk.total else None
    except Exception:
        disk_used = disk_total = disk_pct = None

    gpu = _gpu_stats()
    batt = _battery_stats()
    net = _network_stats()
    return {
        "host": platform.node() or "localhost",
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": platform.python_version(),
        "cpus": cpus,
        "load": (load1, load5, load15) if load1 is not None else None,
        "cpu_pct": cpu_pct,
        "gpu_pct": gpu["pct"] if gpu else None,
        "gpu_name": gpu["name"] if gpu else None,
        "battery_pct": batt["pct"] if batt else None,
        "battery_charging": batt["charging"] if batt else None,
        "battery_status": batt["status"] if batt else None,
        "ram_used": ram_used,
        "ram_total": ram_total,
        "ram_pct": ram_pct,
        "disk_used": disk_used,
        "disk_total": disk_total,
        "disk_pct": disk_pct,
        "ip": net["ip"],
        "rx_bytes": net["rx_bytes"],
        "tx_bytes": net["tx_bytes"],
    }


def _provider_name(agent: Any) -> str:
    llm = getattr(agent, "llm", None)
    if llm is None:
        return "unknown"
    provider = getattr(llm, "provider", None)
    if provider is not None:
        cfg = getattr(provider, "config", None)
        if cfg is not None and getattr(cfg, "type", None):
            return str(cfg.type)
        name = type(provider).__name__
        if name.endswith("Provider"):
            name = name[:-8]
        return name.lower() or "unknown"
    name = type(llm).__name__
    if name.endswith("LLM"):
        name = name[:-3]
    return name.lower() or "unknown"


def _agent_model(agent: Any) -> str:
    llm = getattr(agent, "llm", None)
    if llm is None:
        return "unknown"
    if hasattr(llm, "get_model"):
        try:
            return str(llm.get_model())
        except Exception:
            pass
    return str(getattr(llm, "model", "unknown"))


def _iter_deployment_agents(deployment: Any) -> List[Tuple[str, Any]]:
    """Collect all agents across flows, nested subflows, and AgentTool subagents."""
    found: List[Tuple[str, Any]] = []
    seen_agents = set()
    seen_flows = set()

    def _visit_agent(name: str, agent: Any) -> None:
        if agent is None or name in seen_agents:
            return
        seen_agents.add(name)
        found.append((name, agent))
        for tool in getattr(agent, "tools", None) or ():
            sub_agent = getattr(tool, "agent", None)
            if sub_agent is not None:
                sub_name = getattr(sub_agent, "name", None) or getattr(tool, "name", None) or "subagent"
                _visit_agent(str(sub_name), sub_agent)

    def _visit_flow(flow: Any) -> None:
        if flow is None or id(flow) in seen_flows:
            return
        seen_flows.add(id(flow))
        for agent_name, agent in (getattr(flow, "agents", None) or {}).items():
            _visit_agent(str(agent_name), agent)
        for subflow in (getattr(flow, "subflows", None) or {}).values():
            _visit_flow(subflow)

    for flow in (getattr(deployment, "flows", None) or {}).values():
        _visit_flow(flow)
    return found


def collect_provider_model_info(chat: Any) -> Dict[str, Any]:
    """Collect configured providers, models, pricing, and session/live token & cost usage."""
    deployment = getattr(chat, "deployment", None)
    prices_table = getattr(deployment, "prices", None) if deployment is not None else None

    spent = getattr(chat, "spent", None) or {}
    agent_costs: Dict[str, float] = dict(spent.get("agents") or {})
    total_cost = float(spent.get("cost") or 0.0)
    total_input = int(spent.get("input") or 0)
    total_output = int(spent.get("output") or 0)
    total_requests = int(spent.get("requests") or 0)

    active = getattr(chat, "_active_activity", None)
    if active is not None:
        alock = getattr(active, "lock", None)
        if alock is not None:
            with alock:
                a_cost = float(getattr(active, "cost", 0.0) or 0.0)
                a_in = int(getattr(active, "input_tokens", 0) or 0)
                a_out = int(getattr(active, "output_tokens", 0) or 0)
                a_by_agent = dict(getattr(active, "cost_by_agent", None) or {})
        else:
            a_cost = float(getattr(active, "cost", 0.0) or 0.0)
            a_in = int(getattr(active, "input_tokens", 0) or 0)
            a_out = int(getattr(active, "output_tokens", 0) or 0)
            a_by_agent = dict(getattr(active, "cost_by_agent", None) or {})
        total_cost += a_cost
        total_input += a_in
        total_output += a_out
        for name, c in a_by_agent.items():
            agent_costs[name] = agent_costs.get(name, 0.0) + float(c or 0.0)

    parallel_tasks: List[Dict[str, Any]] = []
    lock = getattr(chat, "_input_lock", None)
    if lock is not None and hasattr(chat, "_parallel_snapshot"):
        with lock:
            parallel_tasks = chat._parallel_snapshot()
    for t in parallel_tasks:
        total_cost += float(t.get("cost") or 0.0)
        total_input += int(t.get("input_tokens") or 0)
        total_output += int(t.get("output_tokens") or 0)

    rows: List[Dict[str, Any]] = []
    seen_agents = set()
    for agent_name, agent in _iter_deployment_agents(deployment):
        seen_agents.add(agent_name)
        provider = _provider_name(agent)
        model = _agent_model(agent)
        llm = getattr(agent, "llm", None)
        params = getattr(llm, "params", None) or {}
        price = price_for(model, params, prices_table)
        rows.append({
            "agent": agent_name,
            "provider": provider,
            "model": model,
            "price": price,
            "cost": agent_costs.get(agent_name, 0.0),
        })

    # Include any agent that incurred cost even if not in top-level flow.agents
    for agent_name, c in agent_costs.items():
        if agent_name not in seen_agents:
            rows.append({
                "agent": agent_name,
                "provider": "—",
                "model": "—",
                "price": None,
                "cost": c,
            })

    return {
        "rows": rows,
        "total_cost": total_cost,
        "total_input": total_input,
        "total_output": total_output,
        "total_requests": total_requests,
        "session_limit": getattr(chat, "session_limit", None),
        "request_limit": getattr(chat, "request_limit", None),
    }


def collect_dashboard_items(chat: Any) -> List[Dict[str, Any]]:
    """Build the navigable list of main session, active agents/subagents, and parallel tasks."""
    items: List[Dict[str, Any]] = []
    active = getattr(chat, "_active_activity", None)
    running_agents: List[Any] = []
    active_output_tokens = 0
    active_cost = 0.0
    if active is not None:
        alock = getattr(active, "lock", None)
        if alock is not None:
            with alock:
                running_agents = list(getattr(active, "running", None) or [])
                active_output_tokens = int(getattr(active, "output_tokens", 0) or 0)
                active_cost = float(getattr(active, "cost", 0.0) or 0.0)
        else:
            running_agents = list(getattr(active, "running", None) or [])
            active_output_tokens = int(getattr(active, "output_tokens", 0) or 0)
            active_cost = float(getattr(active, "cost", 0.0) or 0.0)

    # 1. Main session entry
    if running_agents:
        top = running_agents[0]
        doing = f"calling {top.tool}" if getattr(top, "tool", None) else "working"
        snippet = getattr(top, "text", "") or getattr(top, "thinking", "") or doing
        items.append({
            "kind": "main",
            "id": None,
            "title": f"main ({getattr(chat, 'session_id', 'session')})",
            "status": "running",
            "doing": doing,
            "snippet": _clip(snippet, 120),
            "elapsed": time.monotonic() - getattr(top, "started", time.monotonic()),
            "tokens": active_output_tokens,
            "cost": active_cost,
            "depth": 0,
        })
    else:
        spent = getattr(chat, "spent", None) or {}
        reqs = int(spent.get("requests") or 0)
        items.append({
            "kind": "main",
            "id": None,
            "title": f"main ({getattr(chat, 'session_id', 'session')})",
            "status": "idle",
            "doing": f"{reqs} request{'s' if reqs != 1 else ''} completed",
            "snippet": "Press Enter to return to the main chat session.",
            "elapsed": 0.0,
            "tokens": int(spent.get("output") or 0),
            "cost": float(spent.get("cost") or 0.0),
            "depth": 0,
        })

    # 2. Active agents & subagents
    for idx, state in enumerate(running_agents):
        depth = int(getattr(state, "depth", 0) or 0)
        name = getattr(state, "name", None) or getattr(state, "step", "agent")
        tool = getattr(state, "tool", None)
        doing = f"running {tool}" if tool else (f"turn {state.turn}" if getattr(state, "turn", 0) else "working")
        snippet = getattr(state, "text", "") or getattr(state, "thinking", "") or doing
        items.append({
            "kind": "agent",
            "id": idx,
            "title": f"{'subagent' if depth > 0 else 'agent'} {name}",
            "status": "running",
            "doing": doing,
            "snippet": _clip(snippet, 120),
            "elapsed": time.monotonic() - getattr(state, "started", time.monotonic()),
            "tokens": int(getattr(state, "output_tokens", 0) or 0),
            "cost": float(getattr(state, "cost", 0.0) or 0.0),
            "depth": depth + 1,
        })

    # 3. Parallel tasks
    parallel_tasks: List[Dict[str, Any]] = []
    lock = getattr(chat, "_input_lock", None)
    if lock is not None and hasattr(chat, "_parallel_snapshot"):
        with lock:
            parallel_tasks = chat._parallel_snapshot()

    for t in parallel_tasks:
        status = t.get("status") or "running"
        doing = t.get("doing") or status
        live_text = (t.get("live_text") or "").strip()
        result = (t.get("result") or "").strip()
        error = (t.get("error") or "").strip()
        events = t.get("events") or []
        if status == "error" and error:
            snippet = error
        elif status == "done" and result:
            snippet = result
        elif live_text:
            snippet = live_text.splitlines()[-1]
        elif events:
            snippet = events[-1]
        else:
            snippet = t.get("prompt") or ""

        items.append({
            "kind": "parallel",
            "id": t["id"],
            "title": f"parallel #{t['id']} · {_clip(t.get('prompt') or '', 42)}",
            "status": status,
            "doing": doing,
            "snippet": _clip(snippet, 120),
            "elapsed": float(t.get("elapsed") or 0.0),
            "tokens": int(t.get("output_tokens") or 0),
            "cost": float(t.get("cost") or 0.0),
            "depth": 0,
        })

    return items


class DashboardState:
    """Interactive state and renderer for /dashboard."""

    def __init__(self, chat: Any, machine_ttl: float = 1.0, history_len: int = 60):
        self.chat = chat
        self.machine_ttl = machine_ttl
        self.history_len = max(10, history_len)
        self._machine: Optional[Dict[str, Any]] = None
        self._machine_at: float = 0.0
        self._prev_net: Optional[Tuple[float, int, int]] = getattr(chat, "_dashboard_prev_net", None)
        existing_hist = getattr(chat, "_dashboard_history", None)
        if isinstance(existing_hist, dict) and all(
            k in existing_hist for k in ("cpu", "gpu", "battery", "net_rx", "net_tx")
        ):
            self._history: Dict[str, Deque[float]] = existing_hist
        else:
            self._history = {
                "cpu": deque(maxlen=self.history_len),
                "gpu": deque(maxlen=self.history_len),
                "battery": deque(maxlen=self.history_len),
                "net_rx": deque(maxlen=self.history_len),
                "net_tx": deque(maxlen=self.history_len),
            }
            try:
                setattr(chat, "_dashboard_history", self._history)
            except Exception:
                pass
        self.selected: int = 0
        self.started: float = time.monotonic()
        self.items: List[Dict[str, Any]] = []
        self.refresh(force_machine=True)

    def refresh(self, force_machine: bool = False) -> None:
        now = time.monotonic()
        if force_machine or self._machine is None or (now - self._machine_at) >= self.machine_ttl:
            info = collect_machine_info()
            rx = info.get("rx_bytes")
            tx = info.get("tx_bytes")
            rx_bps: Optional[float] = None
            tx_bps: Optional[float] = None
            if rx is not None and tx is not None:
                if self._prev_net is not None:
                    prev_t, prev_rx, prev_tx = self._prev_net
                    dt = now - prev_t
                    if dt > 0:
                        rx_bps = max(0.0, (rx - prev_rx) / dt)
                        tx_bps = max(0.0, (tx - prev_tx) / dt)
                self._prev_net = (now, rx, tx)
                try:
                    setattr(self.chat, "_dashboard_prev_net", self._prev_net)
                except Exception:
                    pass
            info["rx_bps"] = rx_bps
            info["tx_bps"] = tx_bps
            self._machine = info
            self._machine_at = now

            if info.get("cpu_pct") is not None:
                self._history["cpu"].append(float(info["cpu_pct"]))
            if info.get("gpu_pct") is not None:
                self._history["gpu"].append(float(info["gpu_pct"]))
            if info.get("battery_pct") is not None:
                self._history["battery"].append(float(info["battery_pct"]))
            if rx_bps is not None:
                self._history["net_rx"].append(float(rx_bps))
            if tx_bps is not None:
                self._history["net_tx"].append(float(tx_bps))
        self.items = collect_dashboard_items(self.chat)
        if self.items:
            self.selected = max(0, min(self.selected, len(self.items) - 1))
        else:
            self.selected = 0

    def selected_item(self) -> Optional[Dict[str, Any]]:
        if 0 <= self.selected < len(self.items):
            return self.items[self.selected]
        return None

    def handle_key(self, key: str) -> Optional[Dict[str, Any]]:
        """Process a keypress; returns an action dict when exiting or opening an item."""
        if key in ("\x1b", "q", "Q", "\x03", "\x04"):
            return {"action": "exit"}
        if key in ("\x1b[A", "\x1bOA", "k", "K"):
            if self.items:
                self.selected = (self.selected - 1) % len(self.items)
            return None
        if key in ("\x1b[B", "\x1bOB", "j", "J"):
            if self.items:
                self.selected = (self.selected + 1) % len(self.items)
            return None
        if key in ("r", "R"):
            self.refresh(force_machine=True)
            return None
        if key in ("\r", "\n"):
            item = self.selected_item()
            if item is not None:
                return {"action": "open", "item": item}
            return {"action": "exit"}
        if key in ("x", "X"):
            item = self.selected_item()
            if item is not None and item["kind"] == "parallel":
                pid = item["id"]
                with self.chat._input_lock:
                    info = self.chat._parallel_runs.get(pid)
                    if info and info["status"] == "running":
                        info["cancel"].set()
                        info["status"] = "stopped"
                        info["doing"] = "stopped"
                        info["elapsed"] = time.monotonic() - info["started"]
                self.refresh()
            return None
        if key in ("d", "D"):
            item = self.selected_item()
            if item is not None and item["kind"] == "parallel":
                pid = item["id"]
                with self.chat._input_lock:
                    info = self.chat._parallel_runs.get(pid)
                    if info and info["status"] != "running":
                        del self.chat._parallel_runs[pid]
                        if self.chat._selected_parallel == pid:
                            self.chat._selected_parallel = None
                        if self.chat._viewing_parallel == pid:
                            self.chat._viewing_parallel = None
                self.refresh()
            return None
        return None

    def _render_machine_panel(self) -> Panel:
        m = self._machine or collect_machine_info()
        tbl = Table.grid(expand=True, padding=(0, 2))
        tbl.add_column(style="bold cyan", no_wrap=True)
        tbl.add_column(ratio=1)
        tbl.add_column(justify="right", no_wrap=True)

        tbl.add_row("Host", m["host"], Text(f"Python {m['python']}", style="dim"))
        tbl.add_row("OS", m["os"], "")
        if m["load"] is not None:
            l1, l5, l15 = m["load"]
            tbl.add_row("CPU", f"{m['cpus']} cores · load {l1:.2f} {l5:.2f} {l15:.2f}", _bar(m["cpu_pct"]))
        else:
            tbl.add_row("CPU", f"{m['cpus']} cores", "")
        if m.get("gpu_pct") is not None:
            tbl.add_row("GPU", _clip(m.get("gpu_name") or "GPU", 28), _bar(m["gpu_pct"]))
        if m["ram_total"] is not None:
            tbl.add_row("RAM", f"{_fmt_bytes(m['ram_used'])} / {_fmt_bytes(m['ram_total'])}", _bar(m["ram_pct"]))
        else:
            tbl.add_row("RAM", "n/a", "")
        if m["disk_total"] is not None:
            tbl.add_row("Disk", f"{_fmt_bytes(m['disk_used'])} / {_fmt_bytes(m['disk_total'])}", _bar(m["disk_pct"]))
        else:
            tbl.add_row("Disk", "n/a", "")
        if m.get("battery_pct") is not None:
            b_status = m.get("battery_status") or ("chg" if m.get("battery_charging") else "batt")
            tbl.add_row("Battery", b_status, _bar(m["battery_pct"]))

        ip = m["ip"]
        online = ip not in ("127.0.0.1", "n/a", "")
        net_left = Text.assemble(
            (ip, ""),
            (" · ", "dim"),
            ("online" if online else "offline", "green" if online else "yellow"),
        )
        if m.get("rx_bytes") is not None and m.get("tx_bytes") is not None:
            net_right = Text.assemble(
                ("↓ ", "green"),
                (_fmt_rate(m.get("rx_bps")), ""),
                ("  ↑ ", "cyan"),
                (_fmt_rate(m.get("tx_bps")), ""),
            )
            tbl.add_row("Net", net_left, net_right)
            tbl.add_row(
                "",
                Text("Total", style="dim"),
                Text(f"RX {_fmt_bytes(m['rx_bytes'])} · TX {_fmt_bytes(m['tx_bytes'])}", style="dim"),
            )
        else:
            tbl.add_row("Net", net_left, Text("n/a", style="dim"))
        return Panel(tbl, title="Machine", border_style="cyan")

    def _render_graphs_panel(self, width: int) -> Panel:
        m = self._machine or {}
        # Build row metadata first so we can size the sparkline to fit without right-edge cropping
        rows_spec: List[Tuple[str, str, Deque[float], float, float, str, str, str]] = []

        # CPU usage over time (0-100%)
        cpu_hist = self._history["cpu"]
        cpu_now = m.get("cpu_pct")
        cpu_style = (
            "red" if (cpu_now is not None and cpu_now >= 80.0)
            else ("yellow" if (cpu_now is not None and cpu_now >= 50.0) else "cyan")
        )
        cpu_val = f"{cpu_now:3.0f}%" if cpu_now is not None else "n/a"
        rows_spec.append(("CPU", "bold cyan", cpu_hist, 0.0, 100.0, cpu_style, cpu_val, cpu_style))

        # GPU usage over time (only if GPU telemetry exists)
        gpu_hist = self._history["gpu"]
        gpu_now = m.get("gpu_pct")
        if gpu_now is not None or gpu_hist:
            gpu_val = f"{gpu_now:3.0f}%" if gpu_now is not None else "n/a"
            rows_spec.append(("GPU", "bold magenta", gpu_hist, 0.0, 100.0, "magenta", gpu_val, "magenta"))

        # Battery over time (only if battery exists)
        batt_hist = self._history["battery"]
        batt_now = m.get("battery_pct")
        if batt_now is not None or batt_hist:
            b_status = m.get("battery_status") or ("chg" if m.get("battery_charging") else "batt")
            batt_style = (
                "red" if (batt_now is not None and batt_now <= 20.0 and b_status == "batt")
                else ("yellow" if (batt_now is not None and batt_now <= 40.0 and b_status == "batt") else "green")
            )
            batt_val = f"{batt_now:3.0f}% {b_status}" if batt_now is not None else "n/a"
            rows_spec.append(("Battery", "bold green", batt_hist, 0.0, 100.0, batt_style, batt_val, batt_style))

        # Network RX / TX over time (auto-scaled to peak, min 1 KB/s)
        rx_hist = self._history["net_rx"]
        tx_hist = self._history["net_tx"]
        rx_peak = max(rx_hist) if rx_hist else 0.0
        tx_peak = max(tx_hist) if tx_hist else 0.0
        rx_max = max(rx_peak, 1024.0)
        tx_max = max(tx_peak, 1024.0)
        rx_label = _fmt_rate(m.get("rx_bps"))
        tx_label = _fmt_rate(m.get("tx_bps"))
        if rx_peak > 0:
            rx_label = f"{rx_label} (pk {_fmt_rate(rx_peak)})"
        if tx_peak > 0:
            tx_label = f"{tx_label} (pk {_fmt_rate(tx_peak)})"
        rows_spec.append((
            "Net ↓", "bold green", rx_hist, 0.0, rx_max, "green",
            rx_label, "green" if m.get("rx_bps") is not None else "dim",
        ))
        rows_spec.append((
            "Net ↑", "bold cyan", tx_hist, 0.0, tx_max, "cyan",
            tx_label, "cyan" if m.get("tx_bps") is not None else "dim",
        ))

        max_label_len = max(len(r[0]) for r in rows_spec)
        max_val_len = max(len(r[6]) for r in rows_spec)
        # Panel border + inner padding (4) + 2 column gaps with padding=(0, 1) (4) = 8
        graph_width = max(4, min(self.history_len, width - 8 - max_label_len - max_val_len))

        tbl = Table.grid(expand=True, padding=(0, 1))
        tbl.add_column(style="bold", no_wrap=True)
        tbl.add_column(ratio=1, no_wrap=True)
        tbl.add_column(justify="right", no_wrap=True)

        for label, label_style, hist, lo, hi, spark_style, val_text, val_style in rows_spec:
            tbl.add_row(
                Text(label, style=label_style),
                Text(_sparkline(hist, width=graph_width, min_val=lo, max_val=hi), style=spark_style),
                Text(val_text, style=val_style),
            )

        return Panel(tbl, title="Graphs", border_style="blue")

    def _render_models_panel(self) -> Panel:
        info = collect_provider_model_info(self.chat)
        tbl = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        tbl.add_column("Agent", style="bold")
        tbl.add_column("Provider", style="cyan")
        tbl.add_column("Model")
        tbl.add_column("Price ($/1M)", style="dim")
        tbl.add_column("Cost", justify="right", style="green")

        if info["rows"]:
            for r in info["rows"]:
                price = r["price"]
                if price:
                    p_str = f"in ${price['input']:g} / out ${price['output']:g}"
                else:
                    p_str = "n/a"
                tbl.add_row(r["agent"], r["provider"], r["model"], p_str, money(r["cost"]))
        else:
            tbl.add_row("—", "—", "no agents loaded", "—", money(0.0))

        summary = Text()
        summary.append(f"Total: {money(info['total_cost'])}", style="bold green")
        summary.append(
            f" · {info['total_input']:,} in / {info['total_output']:,} out tokens"
            f" · {info['total_requests']} req",
            style="dim",
        )
        if info["session_limit"] is not None:
            summary.append(f" · budget {money(info['session_limit'])}", style="yellow")
        return Panel(Group(tbl, Text(""), summary), title="Providers & Models", border_style="magenta")

    def _render_tasks_panel(self, width: int) -> Panel:
        lines: List[Text] = []
        snippet_width = max(30, width - 14)
        for idx, item in enumerate(self.items):
            is_sel = idx == self.selected
            prefix = "▸ " if is_sel else "  "
            indent = "  " * int(item.get("depth") or 0)
            status = item["status"]
            badge_style = (
                "bold green" if status == "done"
                else ("bold red" if status in ("error", "stopped")
                      else ("bold cyan" if status == "running" else "dim"))
            )
            row_style = "reverse" if is_sel else ""
            header = Text.assemble(
                (prefix + indent, "bold cyan" if is_sel else "dim"),
                (item["title"], "bold" if is_sel else ""),
                ("  ", ""),
                (f"[{status}]", badge_style),
                (f"  {_fmt_duration(item['elapsed'])}", "dim"),
                (f" · {item['doing']}", "cyan" if status == "running" else "dim"),
                (f" · {money(item['cost'])}" if item["cost"] else "", "green"),
            )
            if row_style:
                header.stylize(row_style)
            lines.append(header)
            if item.get("snippet"):
                lines.append(Text(f"    {indent}{_clip(item['snippet'], snippet_width)}", style="dim"))

        if not lines:
            lines.append(Text("  No active sessions, agents, or parallel tasks.", style="dim"))

        return Panel(
            Group(*lines),
            title="Tasks, Agents & Subagents  (↑/↓ select · Enter open chat · x stop · d dismiss)",
            border_style="green",
        )

    def render(self, width: int = 100, height: int = 30) -> Group:
        self.refresh()
        header = Text.assemble(
            (" Modulus Dashboard ", "bold black on cyan"),
            (f"  session {getattr(self.chat, 'session_id', '—')}", "dim"),
            (f" · up {_fmt_duration(time.monotonic() - self.started)}", "dim"),
            ("  ·  ↑/↓ navigate · Enter open chat · r refresh · Esc/q exit", "dim"),
        )
        machine_panel = self._render_machine_panel()
        models_panel = self._render_models_panel()
        if width >= 110:
            top = Columns([machine_panel, models_panel], expand=True, equal=False)
        else:
            top = Group(machine_panel, models_panel)
        graphs_panel = self._render_graphs_panel(width)
        tasks_panel = self._render_tasks_panel(width)
        return Group(header, Text(""), top, graphs_panel, tasks_panel)


def apply_dashboard_action(chat: Any, action: Optional[Dict[str, Any]]) -> Optional[str]:
    """Apply the selected dashboard action to TerminalChat. Returns 'parallel_view' if idle chat should open it."""
    if not action or action.get("action") != "open":
        return None
    item = action.get("item") or {}
    kind = item.get("kind")
    if kind == "parallel":
        pid = item.get("id")
        with chat._input_lock:
            chat._selected_parallel = pid
            chat._viewing_parallel = pid
        if getattr(chat, "_active_activity", None) is None and hasattr(chat, "_watch_parallel_view"):
            return "parallel_view"
        return "parallel_active"
    if kind == "agent":
        active = getattr(chat, "_active_activity", None)
        if active is not None:
            with chat._input_lock:
                chat._viewing_parallel = None
            with active.lock:
                idx = item.get("id")
                if isinstance(idx, int) and 0 <= idx < len(active.running):
                    active.view_index = idx
        return "agent"
    # Main session
    with chat._input_lock:
        chat._viewing_parallel = None
    active = getattr(chat, "_active_activity", None)
    if active is not None:
        with active.lock:
            active.view_index = None
    return "main"


def _read_key(fd: int, timeout: float = 0.15) -> Optional[str]:
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        return None
    raw = os.read(fd, 1)
    if not raw:
        return "\x04"  # EOF
    ch = raw.decode("utf-8", errors="replace")
    if ch == "\x1b":
        # Read full CSI or SS3 escape sequence if immediately available
        r2, _, _ = select.select([fd], [], [], 0.03)
        if not r2:
            return ch
        b2 = os.read(fd, 1)
        if not b2:
            return ch
        c2 = b2.decode("utf-8", errors="replace")
        if c2 == "[":
            seq = [ch, c2]
            for _ in range(16):
                rn, _, _ = select.select([fd], [], [], 0.02)
                if not rn:
                    break
                bn = os.read(fd, 1)
                if not bn:
                    break
                cn = bn.decode("utf-8", errors="replace")
                seq.append(cn)
                if "@" <= cn <= "~":
                    break
            return "".join(seq)
        if c2 == "O":
            r3, _, _ = select.select([fd], [], [], 0.02)
            if r3:
                b3 = os.read(fd, 1)
                if b3:
                    return ch + c2 + b3.decode("utf-8", errors="replace")
        return ch + c2
    return ch


def run_dashboard(chat: Any) -> Optional[Dict[str, Any]]:
    """Take over the TUI with the fullscreen dashboard until the user exits or opens an item."""
    state = DashboardState(chat)
    console = chat.console

    if not sys.stdin.isatty():
        console.print(state.render(width=console.width, height=console.height))
        return None

    import termios
    import tty

    # Pause any outer Rich Live (e.g. when /dashboard is invoked mid-turn from _watch)
    live_stack = list(getattr(console, "_live_stack", ()))
    outer_live = live_stack[-1] if live_stack else None
    if outer_live is not None:
        outer_live.stop()

    in_watch = bool(getattr(chat, "_in_watch", False))
    if in_watch:
        sys.stdout.write("\x1b[?2004l")
        sys.stdout.flush()

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    action: Optional[Dict[str, Any]] = None
    try:
        tty.setcbreak(fd)
        with Live(
            state.render(width=console.width, height=console.height),
            console=console,
            screen=True,
            refresh_per_second=6,
            transient=True,
        ) as live:
            while True:
                key = _read_key(fd, timeout=0.15)
                if key is not None:
                    action = state.handle_key(key)
                    if action is not None:
                        break
                live.update(state.render(width=console.width, height=console.height))
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        if in_watch:
            sys.stdout.write("\x1b[?2004h")
            sys.stdout.flush()
        if outer_live is not None:
            outer_live.start()

    result = apply_dashboard_action(chat, action)
    if result == "parallel_view":
        chat._watch_parallel_view()
    return action
