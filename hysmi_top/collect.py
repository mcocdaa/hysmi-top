"""Data collection for Hygon DCU (hy-smi compatible) cards.

Primary source is the kernel sysfs interface exposed by the ``hycu`` driver
(an amdgpu fork), which is cheap to read in a polling loop (no subprocess).
Process information is best-effort parsed from ``hy-smi --showpids``.
"""

from __future__ import annotations

import math
import os
import random
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

DRM_DIR = Path("/sys/class/drm")
KFD_PROC_DIR = Path("/sys/class/kfd/kfd/proc")
HYCU_DRIVER = "hycu"
_DRIVER_NAMES = {"hycu", "hydcu", "amdgpu"}

_PID_RE = re.compile(r"^PID:\s+(\d+)\s*$")
_HCU_INDEX_RE = re.compile(r"HCU Index:\s*\[\s*(?:[^\]\d]*(\d+)[^\]]*)?\]")
_VRAM_MIB_RE = re.compile(r"VRAM USED\(MiB\):\s*(\d+)")
_TABULAR_PID_RE = re.compile(r"^\s*(\d+)\s+(\S+)\s+(\d+)\s+(\d+)\s*$")


def _proc_name(pid: int) -> str:
    try:
        return (Path("/proc") / str(pid) / "comm").read_text().strip()
    except OSError:
        return "?"


@dataclass
class HcuStats:
    """One snapshot of a single HCU."""

    hcu_id: int
    name: str = "HCU"
    util_percent: float = 0.0
    vram_used: int = 0
    vram_total: int = 0
    temp_milli: int = 0
    power_uw: int = 0
    sclk_hz: int = 0
    mclk_hz: int = 0
    ok: bool = True
    error: str = ""

    @property
    def vram_percent(self) -> float:
        if self.vram_total <= 0:
            return 0.0
        return min(100.0, self.vram_used / self.vram_total * 100.0)

    @property
    def temp_c(self) -> float:
        return self.temp_milli / 1000.0

    @property
    def power_w(self) -> float:
        return self.power_uw / 1_000_000.0

    @property
    def sclk_mhz(self) -> float:
        return self.sclk_hz / 1_000_000.0

    @property
    def mclk_mhz(self) -> float:
        return self.mclk_hz / 1_000_000.0


@dataclass
class HcuProcess:
    """One process using HCU memory (``memory`` is stored in bytes)."""

    pid: int
    device: int = -1
    name: str = "?"
    memory: int = 0

    @property
    def memory_mib(self) -> float:
        return self.memory / (1024**2)

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"pid={self.pid} dev={self.device} name={self.name}"


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _read_int(path: Path, default: int = 0) -> int:
    val = _read(path)
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        return default


def discover_devices() -> list[Path]:
    """Return the sysfs card dirs for Hygon DCUs, ordered by card number.

    Cards whose PCI driver is in ``_DRIVER_NAMES`` are treated as Hygon DCUs;
    ordering by card number matches hy-smi output (card1 -> HCU 0, card2 -> HCU 1, ...).
    """
    cards: list[Path] = []
    if not DRM_DIR.is_dir():
        return cards
    for card in DRM_DIR.glob("card*"):
        num = card.name[4:]
        if not num.isdigit():
            continue
        driver = card / "device" / "driver"
        if driver.is_symlink() and driver.resolve().name in _DRIVER_NAMES:
            cards.append(card)
    cards.sort(key=lambda p: int(p.name[4:]))
    return cards


def _card_dir_for(hcu_id: int, cards: list[Path] | None = None) -> Path | None:
    """Map an HCU id back to its sysfs card directory (card1 -> HCU 0)."""
    if cards is None:
        cards = discover_devices()
    if hcu_id < 0 or hcu_id >= len(cards):
        return None
    return cards[hcu_id] / "device"


def read_device(hcu_id: int, cards: list[Path] | None = None) -> HcuStats:
    """Read one HCU from sysfs."""
    stats = HcuStats(hcu_id=hcu_id, name=f"HCU {hcu_id}")
    dev = _card_dir_for(hcu_id, cards=cards)
    if dev is None:
        stats.ok = False
        stats.error = "no sysfs device"
        return stats
    try:
        stats.util_percent = _read_int(dev / "gpu_busy_percent")
        stats.vram_used = _read_int(dev / "mem_info_vram_used")
        stats.vram_total = _read_int(dev / "mem_info_vram_total")
        hw = next(dev.glob("hwmon/hwmon*"), None)
        if hw is not None:
            stats.temp_milli = _read_int(hw / "temp1_input")
            power_uw = _read_int(hw / "power1_average")
            if power_uw <= 0:
                power_uw = _read_int(hw / "power1_input")
            stats.power_uw = power_uw
            stats.sclk_hz = _read_int(hw / "freq1_input")
            stats.mclk_hz = _read_int(hw / "freq2_input")
    except Exception as exc:  # noqa: BLE001 - keep loop alive on any read error
        stats.ok = False
        stats.error = str(exc)
    return stats


def collect_all(device_ids: list[int] | None = None) -> list[HcuStats]:
    cards = discover_devices()
    if device_ids is None:
        device_ids = list(range(len(cards)))
    return [read_device(i, cards=cards) for i in device_ids]


def _read_kfd_processes() -> list[HcuProcess]:
    procs: list[HcuProcess] = []
    if not KFD_PROC_DIR.is_dir():
        return procs
    for entry in sorted(KFD_PROC_DIR.iterdir(), key=lambda p: p.name):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        vram_bytes = 0
        device_id = -1
        for vram_file in sorted(entry.glob("vram_*")):
            val = _read_int(vram_file, default=0)
            if val > 0:
                vram_bytes += val
                if device_id < 0:
                    suffix = vram_file.name[5:]
                    if suffix.isdigit():
                        device_id = int(suffix)
        procs.append(HcuProcess(pid=pid, device=device_id, name=_proc_name(pid), memory=vram_bytes))
    return procs


def _resolve_hysmi_bin() -> str:
    return os.environ.get("HYSMI_BIN") or shutil.which("hy-smi") or "/opt/hyhal/bin/hy-smi"


def read_processes() -> list[HcuProcess]:
    """Best-effort parse of ``hy-smi --showpids``.

    The output is a series of ``PID:`` blocks with indented fields (HCU Index,
    VRAM USED(MiB), ...); the process name is looked up from /proc.
    """
    try:
        out = subprocess.run(
            [_resolve_hysmi_bin(), "--showpids"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return _read_kfd_processes()
    procs: list[HcuProcess] = []
    cur: HcuProcess | None = None
    for line in out.splitlines():
        m = _PID_RE.match(line.strip())
        if m:
            if cur is not None:
                procs.append(cur)
            pid = int(m.group(1))
            cur = HcuProcess(pid=pid, name=_proc_name(pid))
            continue
        if cur is not None:
            mi = _HCU_INDEX_RE.search(line)
            if mi and mi.group(1) is not None:
                cur.device = int(mi.group(1))
                continue
            mv = _VRAM_MIB_RE.search(line)
            if mv:
                cur.memory = int(mv.group(1)) * 1024**2
                continue
        else:
            mt = _TABULAR_PID_RE.match(line)
            if mt:
                pid = int(mt.group(1))
                name = mt.group(2)
                dev = int(mt.group(3))
                mem_mib = int(mt.group(4))
                procs.append(
                    HcuProcess(
                        pid=pid,
                        device=dev,
                        name=name if name != "?" else _proc_name(pid),
                        memory=mem_mib * 1024**2,
                    )
                )
    if cur is not None:
        procs.append(cur)
    return procs


class DemoCollector:
    """Synthetic 8-card workload generator for hardware-free ``--demo`` mode."""

    def __init__(self, device_ids: list[int], seed: int | None = None) -> None:
        self.device_ids = list(device_ids)
        self._tick = 0
        self._prev_util: dict[int, float] = {}
        self._rng = random.Random(seed)

    def collect(self) -> list[HcuStats]:
        stats: list[HcuStats] = []
        self._tick += 1
        t = self._tick
        for d in self.device_ids:
            if d == 0:
                u = max(0.0, min(100.0, 50.0 + 40.0 * math.sin(t * 0.15)))
                v = max(0.0, min(100.0, 50.0 + 35.0 * math.cos(t * 0.15)))
            elif d == 1:
                phase = (t * 5) % 200
                u = float(phase if phase <= 100 else 200 - phase)
                v = 100.0 - u
            elif d == 2:
                u = 95.0 if (t % 8 in (0, 1)) else 0.0
                v = 45.0
            elif d == 3:
                steps = [15.0, 45.0, 75.0, 90.0]
                u = steps[(t // 8) % len(steps)]
                v = 60.0
            elif d == 4:
                w = max(0.0, min(100.0, 50.0 + 35.0 * math.sin(t * 0.15)))
                u, v = w, w
            elif d == 5:
                prev_u = self._prev_util.get(d, 60.0)
                u = max(10.0, min(95.0, prev_u + self._rng.uniform(-8.0, 8.0)))
                v = 50.0 + self._rng.uniform(-4.0, 4.0)
            elif d == 6:
                u = 0.0
                v = 25.0
            else:
                u = 0.0
                v = 0.0
            u_rounded = round(u, 1)
            self._prev_util[d] = u_rounded
            stats.append(
                HcuStats(
                    hcu_id=d,
                    util_percent=u_rounded,
                    vram_used=int(round(v, 1) * 64 * 1024**3 / 100),
                    vram_total=64 * 1024**3,
                    temp_milli=45000 + int(u * 150),
                    power_uw=120_000_000 + int(u * 1_000_000),
                )
            )
        return stats


def collect_demo_snapshot(device_ids: list[int], warmup_ticks: int = 35) -> list[HcuStats]:
    """Return a warmed-up demo snapshot without touching curses or UI state."""
    collector = DemoCollector(device_ids)
    stats: list[HcuStats] = []
    for _ in range(max(1, warmup_ticks)):
        stats = collector.collect()
    return stats
