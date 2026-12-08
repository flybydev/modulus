# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Formatting helpers and OS/hardware telemetry probes for the TUI dashboard."""
from __future__ import annotations

import glob
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple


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
