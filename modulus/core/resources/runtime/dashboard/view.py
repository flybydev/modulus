# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Interactive state and Rich panel renderer for /dashboard."""
from __future__ import annotations

import time
from collections import deque
from typing import Any

from rich.columns import Columns
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.dashboard.inspector import (
    DashboardChatProtocol,
    collect_dashboard_items,
    collect_provider_model_info,
)
from modulus.core.resources.runtime.dashboard.telemetry import (
    _bar,
    _clip,
    _fmt_bytes,
    _fmt_duration,
    _fmt_rate,
    _sparkline,
)


class DashboardState:
    """Interactive state and renderer for /dashboard."""

    def __init__(self, chat: DashboardChatProtocol | Any, machine_ttl: float = 1.0, history_len: int = 60):
        import modulus.core.resources.runtime.dashboard as _dash

        self.chat = chat
        self.machine_ttl = machine_ttl
        self.history_len = max(10, history_len)
        self._machine: dict[str, Any] | None = None
        self._machine_at: float = 0.0
        self._prev_net: tuple[float, int, int] | None = getattr(chat, "_dashboard_prev_net", None)
        existing_hist = getattr(chat, "_dashboard_history", None)
        if isinstance(existing_hist, dict) and all(
            k in existing_hist for k in ("cpu", "gpu", "battery", "net_rx", "net_tx")
        ):
            self._history: dict[str, deque[float]] = existing_hist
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
        self.started: float = _dash.time.monotonic()
        self.items: list[dict[str, Any]] = []
        self.refresh(force_machine=True)

    def refresh(self, force_machine: bool = False) -> None:
        import modulus.core.resources.runtime.dashboard as _dash

        now = _dash.time.monotonic()
        if force_machine or self._machine is None or (now - self._machine_at) >= self.machine_ttl:
            info = _dash.collect_machine_info()
            rx = info.get("rx_bytes")
            tx = info.get("tx_bytes")
            rx_bps: float | None = None
            tx_bps: float | None = None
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

    def selected_item(self) -> dict[str, Any] | None:
        if 0 <= self.selected < len(self.items):
            return self.items[self.selected]
        return None

    def handle_key(self, key: str) -> dict[str, Any] | None:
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
                    tasks = getattr(self.chat, "tasks", None)
                    if tasks is not None:
                        tasks.stop(pid)
                    else:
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
                    tasks = getattr(self.chat, "tasks", None)
                    if tasks is not None:
                        if tasks.dismiss(pid):
                            if self.chat._selected_parallel == pid:
                                self.chat._selected_parallel = None
                            if self.chat._viewing_parallel == pid:
                                self.chat._viewing_parallel = None
                    else:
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
        import modulus.core.resources.runtime.dashboard as _dash

        m = self._machine or _dash.collect_machine_info()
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
        rows_spec: list[tuple[str, str, deque[float], float, float, str, str, str]] = []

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
        lines: list[Text] = []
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
            lines.append(Text("  No active agents or parallel tasks.", style="dim"))

        return Panel(
            Group(*lines),
            title="Tasks, Agents & Subagents  (↑/↓ select · Enter open chat · x stop · d dismiss)",
            border_style="green",
        )

    def render(self, width: int = 100, height: int = 30) -> Group:
        import modulus.core.resources.runtime.dashboard as _dash

        self.refresh()
        header = Text.assemble(
            (" Modulus Dashboard ", "bold black on cyan"),
            (f"  session {getattr(self.chat, 'session_id', '—')}", "dim"),
            (f" · up {_fmt_duration(_dash.time.monotonic() - self.started)}", "dim"),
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
