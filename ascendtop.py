#!/usr/bin/env python3
"""nvitop-like terminal monitor for Ascend NPUs."""

from __future__ import annotations

import argparse
import ctypes
import math
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

import psutil


__version__ = "0.1.0"

MAX_CARD_NUM = 64
MAX_CHIP_NAME_LEN = 32
MAX_PROCESSES = 512

DCMI_UTILIZATION_RATE_AICORE = 2
DCMI_UTILIZATION_RATE_NPU = 13

ANSI_COLORS = {
    "red": 31,
    "green": 32,
    "yellow": 33,
    "blue": 34,
    "magenta": 35,
    "cyan": 36,
    "dark_grey": 90,
    "white": 97,
}
ANSI_ATTRS = {
    "bold": 1,
    "dim": 2,
    "italic": 3,
    "underline": 4,
}
COLOR_ENABLED = True


@dataclass
class DeviceSample:
    index: int
    card_id: int | None = None
    device_id: int | None = None
    name: str = "Unknown"
    health: str = "Unknown"
    power_w: float | None = None
    temp_c: int | None = None
    aicore_util: float | None = None
    npu_util: float | None = None
    memory_used_mb: int = 0
    memory_total_mb: int = 0
    bus_id: str = "-"
    source: str = "unknown"

    @property
    def memory_percent(self) -> float:
        if self.memory_total_mb <= 0:
            return 0.0
        return min(100.0, max(0.0, self.memory_used_mb * 100.0 / self.memory_total_mb))


@dataclass
class ProcessSample:
    npu_id: int
    pid: int | None
    memory_mb: int
    command: str = "-"
    user: str = "-"
    cpu_percent: float | None = None
    memory_percent: float | None = None
    rss_mb: float | None = None
    running_time: str = "-"
    container_pid: int | None = None


@dataclass
class Snapshot:
    devices: list[DeviceSample] = field(default_factory=list)
    processes: list[ProcessSample] = field(default_factory=list)
    source: str = "unknown"
    error: str | None = None


class DcmiChipInfoV2(ctypes.Structure):
    _fields_ = [
        ("chip_type", ctypes.c_ubyte * MAX_CHIP_NAME_LEN),
        ("chip_name", ctypes.c_ubyte * MAX_CHIP_NAME_LEN),
        ("chip_ver", ctypes.c_ubyte * MAX_CHIP_NAME_LEN),
        ("aicore_cnt", ctypes.c_uint),
        ("npu_name", ctypes.c_ubyte * MAX_CHIP_NAME_LEN),
    ]


class DcmiPcieInfoAll(ctypes.Structure):
    _fields_ = [
        ("venderid", ctypes.c_uint),
        ("subvenderid", ctypes.c_uint),
        ("deviceid", ctypes.c_uint),
        ("subdeviceid", ctypes.c_uint),
        ("domain", ctypes.c_int),
        ("bdf_busid", ctypes.c_uint),
        ("bdf_deviceid", ctypes.c_uint),
        ("bdf_funcid", ctypes.c_uint),
        ("reserve", ctypes.c_ubyte * 32),
    ]


class DcmiHbmInfo(ctypes.Structure):
    _fields_ = [
        ("memory_size", ctypes.c_ulonglong),
        ("freq", ctypes.c_uint),
        ("memory_usage", ctypes.c_ulonglong),
        ("temp", ctypes.c_int),
        ("bandwith_util_rate", ctypes.c_uint),
    ]


class DcmiMultiUtilizationInfo(ctypes.Structure):
    _fields_ = [
        ("aic_util", ctypes.c_uint),
        ("aiv_util", ctypes.c_uint),
        ("aicore_util", ctypes.c_uint),
        ("npu_util", ctypes.c_uint),
        ("reserved", ctypes.c_uint * 8),
    ]


class DcmiProcMemInfo(ctypes.Structure):
    _fields_ = [
        ("proc_id", ctypes.c_int),
        ("proc_mem_usage", ctypes.c_ulong),
    ]


class DcmiBackend:
    def __init__(self) -> None:
        self.lib = self._load_library()
        self._bind()
        ret = self.lib.dcmi_init()
        if ret != 0:
            raise RuntimeError(f"dcmi_init failed: {ret}")
        self._try_enable_container_service()

    def _load_library(self) -> ctypes.CDLL:
        candidates = [
            "libdcmi.so",
            "/usr/local/Ascend/driver/lib64/driver/libdcmi.so",
            "/usr/local/Ascend/driver/lib64/libdcmi.so",
        ]
        for path in candidates:
            try:
                return ctypes.CDLL(path)
            except OSError:
                continue
        raise RuntimeError("libdcmi.so not found")

    def _bind(self) -> None:
        lib = self.lib
        lib.dcmi_init.argtypes = []
        lib.dcmi_init.restype = ctypes.c_int

        lib.dcmi_get_card_list.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_int,
        ]
        lib.dcmi_get_card_list.restype = ctypes.c_int

        lib.dcmi_get_device_num_in_card.argtypes = [
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.dcmi_get_device_num_in_card.restype = ctypes.c_int

        lib.dcmi_get_device_logic_id.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_int,
            ctypes.c_int,
        ]
        lib.dcmi_get_device_logic_id.restype = ctypes.c_int

        lib.dcmi_get_device_chip_info_v2.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(DcmiChipInfoV2),
        ]
        lib.dcmi_get_device_chip_info_v2.restype = ctypes.c_int

        lib.dcmi_get_device_pcie_info_v2.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(DcmiPcieInfoAll),
        ]
        lib.dcmi_get_device_pcie_info_v2.restype = ctypes.c_int

        lib.dcmi_get_device_power_info.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.dcmi_get_device_power_info.restype = ctypes.c_int

        lib.dcmi_get_device_temperature.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.dcmi_get_device_temperature.restype = ctypes.c_int

        lib.dcmi_get_device_health.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint),
        ]
        lib.dcmi_get_device_health.restype = ctypes.c_int

        lib.dcmi_get_device_hbm_info.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(DcmiHbmInfo),
        ]
        lib.dcmi_get_device_hbm_info.restype = ctypes.c_int

        lib.dcmi_get_device_multi_utilization_rate.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(DcmiMultiUtilizationInfo),
        ]
        lib.dcmi_get_device_multi_utilization_rate.restype = ctypes.c_int

        lib.dcmi_get_device_utilization_rate.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint),
        ]
        lib.dcmi_get_device_utilization_rate.restype = ctypes.c_int

        lib.dcmi_get_device_resource_info.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(DcmiProcMemInfo),
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.dcmi_get_device_resource_info.restype = ctypes.c_int

        if hasattr(lib, "dcmi_set_container_service_enable"):
            lib.dcmi_set_container_service_enable.argtypes = []
            lib.dcmi_set_container_service_enable.restype = ctypes.c_int

    def _try_enable_container_service(self) -> None:
        if hasattr(self.lib, "dcmi_set_container_service_enable"):
            self.lib.dcmi_set_container_service_enable()

    def snapshot(self) -> Snapshot:
        devices: list[DeviceSample] = []
        processes: list[ProcessSample] = []
        card_count = ctypes.c_int(0)
        card_array = (ctypes.c_int * MAX_CARD_NUM)()
        ret = self.lib.dcmi_get_card_list(
            ctypes.byref(card_count),
            card_array,
            MAX_CARD_NUM,
        )
        if ret != 0:
            raise RuntimeError(f"dcmi_get_card_list failed: {ret}")

        for card_id in list(card_array)[: card_count.value]:
            device_count = ctypes.c_int(0)
            ret = self.lib.dcmi_get_device_num_in_card(card_id, ctypes.byref(device_count))
            if ret != 0:
                continue
            for device_id in range(device_count.value):
                device = self._read_device(card_id, device_id, len(devices))
                devices.append(device)
                processes.extend(self._read_processes(device))

        processes.sort(key=lambda item: (item.npu_id, item.pid or 0))
        return Snapshot(devices=devices, processes=processes, source="dcmi")

    def _read_device(self, card_id: int, device_id: int, fallback_index: int) -> DeviceSample:
        logic_id = ctypes.c_int(fallback_index)
        if self.lib.dcmi_get_device_logic_id(ctypes.byref(logic_id), card_id, device_id) != 0:
            logic_id.value = fallback_index

        device = DeviceSample(
            index=logic_id.value,
            card_id=card_id,
            device_id=device_id,
            source="dcmi",
        )

        chip = DcmiChipInfoV2()
        if self.lib.dcmi_get_device_chip_info_v2(card_id, device_id, ctypes.byref(chip)) == 0:
            device.name = decode_c_ubyte_array(chip.npu_name) or decode_c_ubyte_array(chip.chip_name) or "Unknown"

        pcie = DcmiPcieInfoAll()
        if self.lib.dcmi_get_device_pcie_info_v2(card_id, device_id, ctypes.byref(pcie)) == 0:
            device.bus_id = f"{pcie.domain:04x}:{pcie.bdf_busid:02x}:{pcie.bdf_deviceid:02x}.{pcie.bdf_funcid}"

        health = ctypes.c_uint(0)
        if self.lib.dcmi_get_device_health(card_id, device_id, ctypes.byref(health)) == 0:
            device.health = "OK" if health.value == 0 else str(health.value)

        power = ctypes.c_int(0)
        if self.lib.dcmi_get_device_power_info(card_id, device_id, ctypes.byref(power)) == 0:
            device.power_w = normalize_power_to_w(power.value)

        temp = ctypes.c_int(0)
        if self.lib.dcmi_get_device_temperature(card_id, device_id, ctypes.byref(temp)) == 0:
            device.temp_c = temp.value

        hbm = DcmiHbmInfo()
        if self.lib.dcmi_get_device_hbm_info(card_id, device_id, ctypes.byref(hbm)) == 0:
            device.memory_used_mb = normalize_memory_to_mb(hbm.memory_usage)
            device.memory_total_mb = normalize_memory_to_mb(hbm.memory_size)

        util = DcmiMultiUtilizationInfo()
        if self.lib.dcmi_get_device_multi_utilization_rate(card_id, device_id, ctypes.byref(util)) == 0:
            device.aicore_util = float(util.aicore_util or util.aic_util)
            device.npu_util = float(util.npu_util)
        else:
            device.aicore_util = self._read_utilization(card_id, device_id, DCMI_UTILIZATION_RATE_AICORE)
            device.npu_util = self._read_utilization(card_id, device_id, DCMI_UTILIZATION_RATE_NPU)

        return device

    def _read_utilization(self, card_id: int, device_id: int, util_type: int) -> float | None:
        value = ctypes.c_uint(0)
        ret = self.lib.dcmi_get_device_utilization_rate(
            card_id,
            device_id,
            util_type,
            ctypes.byref(value),
        )
        if ret != 0:
            return None
        return float(value.value)

    def _read_processes(self, device: DeviceSample) -> list[ProcessSample]:
        if device.card_id is None or device.device_id is None:
            return []
        proc_num = ctypes.c_int(MAX_PROCESSES)
        proc_array = (DcmiProcMemInfo * MAX_PROCESSES)()
        ret = self.lib.dcmi_get_device_resource_info(
            device.card_id,
            device.device_id,
            proc_array,
            ctypes.byref(proc_num),
        )
        if ret != 0:
            return []

        processes: list[ProcessSample] = []
        for proc in proc_array[: max(0, min(proc_num.value, MAX_PROCESSES))]:
            if proc.proc_id <= 0:
                continue
            processes.append(
                enrich_process(
                    ProcessSample(
                        npu_id=device.index,
                        pid=proc.proc_id,
                        memory_mb=normalize_memory_to_mb(proc.proc_mem_usage),
                    )
                )
            )
        return processes


class NpuSmiBackend:
    def snapshot(self) -> Snapshot:
        result = subprocess.run(
            ["npu-smi", "info"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        output = result.stdout
        if result.returncode != 0:
            message = (result.stderr or result.stdout or "npu-smi info failed").strip()
            return Snapshot(source="npu-smi", error=message)
        devices, processes = parse_npu_smi_info(output)
        return Snapshot(devices=devices, processes=[enrich_process(p) for p in processes], source="npu-smi")


def decode_c_ubyte_array(value: Iterable[int]) -> str:
    data = bytes(value).split(b"\0", 1)[0]
    return data.decode("utf-8", "ignore").strip()


def normalize_memory_to_mb(value: int) -> int:
    if value <= 0:
        return 0
    if value > 1024 * 1024:
        return int(round(value / 1024.0))
    return int(value)


def normalize_power_to_w(value: int) -> float:
    if value <= 0:
        return 0.0
    if value > 500:
        return value / 10.0
    return float(value)


def split_smi_row(line: str) -> list[str]:
    line = line.strip()
    if not line.startswith("|") or not line.endswith("|"):
        return []
    return [cell.strip() for cell in line.strip("|").split("|")]


def parse_numbers(text: str) -> list[str]:
    return re.findall(r"\d+(?:\.\d+)?", text)


def parse_npu_smi_info(output: str) -> tuple[list[DeviceSample], list[ProcessSample]]:
    devices: list[DeviceSample] = []
    processes: list[ProcessSample] = []
    section = None
    pending: dict[str, object] | None = None

    for line in output.splitlines():
        if "NPU" in line and "Name" in line and "Health" in line:
            section = "device"
            pending = None
            continue
        if "Process id" in line and "Process memory" in line:
            section = "process"
            pending = None
            continue

        cells = split_smi_row(line)
        if not cells:
            continue

        if section == "device":
            id_name = cells[0].split(None, 1) if cells else []
            numbers = parse_numbers(cells[2]) if len(cells) > 2 else []
            if len(id_name) == 2 and id_name[0].isdigit() and len(numbers) >= 2:
                pending = {
                    "index": int(id_name[0]),
                    "name": id_name[1],
                    "health": cells[1] or "Unknown",
                    "power_w": float(numbers[0]),
                    "temp_c": int(float(numbers[1])),
                }
                continue

            if pending and len(cells) >= 3:
                detail_numbers = parse_numbers(cells[2])
                if detail_numbers:
                    memory_used = int(float(detail_numbers[-2])) if len(detail_numbers) >= 2 else 0
                    memory_total = int(float(detail_numbers[-1])) if len(detail_numbers) >= 2 else 0
                    devices.append(
                        DeviceSample(
                            index=int(pending["index"]),
                            name=str(pending["name"]),
                            health=str(pending["health"]),
                            power_w=float(pending["power_w"]),
                            temp_c=int(pending["temp_c"]),
                            aicore_util=float(detail_numbers[0]),
                            memory_used_mb=memory_used,
                            memory_total_mb=memory_total,
                            bus_id=cells[1],
                            source="npu-smi",
                        )
                    )
                    pending = None
                continue

        if section == "process":
            if len(cells) < 4:
                continue
            npu_chip = cells[0].split()
            pid_text = cells[1].split()
            memory_numbers = parse_numbers(cells[3])
            if not npu_chip or not npu_chip[0].isdigit() or not pid_text:
                continue
            container_pid = None
            if len(cells) > 4 and cells[4].strip().isdigit():
                container_pid = int(cells[4].strip())
            processes.append(
                ProcessSample(
                    npu_id=int(npu_chip[0]),
                    pid=int(pid_text[0]),
                    command=cells[2].strip() or "-",
                    memory_mb=int(float(memory_numbers[0])) if memory_numbers else 0,
                    container_pid=container_pid,
                )
            )

    return devices, processes


def enrich_process(sample: ProcessSample) -> ProcessSample:
    if sample.pid is None:
        return sample
    try:
        proc = psutil.Process(sample.pid)
        with proc.oneshot():
            sample.user = proc.username()
            sample.command = short_command(proc)
            sample.cpu_percent = proc.cpu_percent(interval=None)
            sample.memory_percent = proc.memory_percent()
            sample.rss_mb = proc.memory_info().rss / (1024 * 1024)
            sample.running_time = seconds_to_human(time.time() - proc.create_time())
    except (psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
        if sample.command == "-":
            sample.command = "<exited>"
    return sample


def short_command(proc: psutil.Process) -> str:
    try:
        cmdline = proc.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        cmdline = []
    if cmdline:
        command = " ".join(cmdline)
    else:
        command = proc.name()
    width = max(24, shutil.get_terminal_size((120, 30)).columns - 92)
    if len(command) > width:
        return command[: max(0, width - 3)] + "..."
    return command


def seconds_to_human(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days:
        return f"{days}d{hours:02d}h"
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def colorize(text: object, color: str | None = None, attrs: tuple[str, ...] = ()) -> str:
    result = str(text)
    if not COLOR_ENABLED:
        return result
    codes: list[str] = []
    if color is not None and color in ANSI_COLORS:
        codes.append(str(ANSI_COLORS[color]))
    for attr in attrs:
        if attr in ANSI_ATTRS:
            codes.append(str(ANSI_ATTRS[attr]))
    if not codes:
        return result
    return f"\033[{';'.join(codes)}m{result}\033[0m"


def color_for_percent(value: float | None, kind: str = "memory") -> str:
    if value is None:
        return "yellow"
    low, high = (10, 80) if kind == "memory" else (10, 75)
    if value >= high:
        return "red"
    if value >= low:
        return "yellow"
    return "green"


def device_color(device: DeviceSample) -> str:
    return max(
        (color_for_percent(device.memory_percent, "memory"), color_for_percent(device.aicore_util, "gpu")),
        key={"green": 0, "yellow": 1, "red": 2}.get,
    )


def make_bar_chart(prefix: str, percent: float | None, width: int, extra_text: str = "") -> str:
    return make_nvitop_bar_chart(prefix, percent, width, extra_text=extra_text, extra_blank=" ")


def make_nvitop_bar_chart(
    prefix: str,
    percent: float | str | None,
    width: int,
    *,
    extra_text: str = "",
    swap_text: bool = False,
    extra_blank: str = "",
) -> str:
    bar_chart = f"{prefix}: "
    if percent is not None and not (isinstance(percent, float) and not math.isfinite(percent)):
        if isinstance(percent, str) and percent.endswith("%"):
            percent = percent.replace("%", "")
            percent = float(percent) if "." in percent else int(percent)
        percentage = max(0.0, min(float(percent) / 100.0, 1.0))
        quotient, remainder = divmod(
            max(1, round(8 * (width - len(bar_chart) - 4) * percentage)),
            8,
        )
        bar_chart += "█" * quotient
        if remainder > 0:
            bar_chart += " ▏▎▍▌▋▊▉"[remainder]
        if isinstance(percent, float) and len(f"{bar_chart} {percent:.1f}%") <= width:
            text = f"{percent:.1f}%"
        else:
            text = f"{min(round(float(percent)), 100):d}%".replace("100%", "MAX")
    else:
        text = "N/A"
        if extra_text and "N/A" not in extra_text.upper() and swap_text and len(bar_chart) + len(extra_text) + 2 <= width:
            text, extra_text = extra_text, ""
        bar_chart += "░" * max(0, width - len(bar_chart) - len(text) - 1)
    if extra_text:
        if len(f"{bar_chart} {text} {extra_blank}{extra_text}") <= width:
            if swap_text:
                text, extra_text = extra_text, text
            return (
                f"{bar_chart} {text}".ljust(width - len(extra_blank) - len(extra_text) - 1)
                + f" {extra_blank}{extra_text}"
            )
        if len(f"{bar_chart} {extra_text}") <= width and swap_text:
            return f"{bar_chart} {extra_text}".ljust(width)
    return f"{bar_chart} {text}".ljust(width)


def make_ascii_bar_chart(prefix: str, percent: float | None, width: int, extra_text: str = "") -> str:
    width = max(width, len(prefix) + 8)
    head = f"{prefix}: "
    if percent is None:
        text = "N/A"
        bar = "." * max(0, width - len(head) - len(text) - 1)
        return f"{head}{bar} {text}"[:width].ljust(width)
    percent = min(100.0, max(0.0, float(percent)))
    usable = max(1, width - len(head) - 6)
    filled = int(round(usable * percent / 100.0))
    bar = "#" * filled + "-" * (usable - filled)
    text = f"{percent:.0f}%"
    result = f"{head}{bar} {text}"
    if extra_text and len(result) + 1 + len(extra_text) <= width:
        result = result.ljust(width - len(extra_text) - 1) + " " + extra_text
    return result[:width].ljust(width)


def make_bar(percent: float, width: int = 18) -> str:
    percent = min(100.0, max(0.0, percent))
    filled = int(round(width * percent / 100.0))
    return "#" * filled + "-" * (width - filled)


def percent_text(value: float | None, width: int = 5) -> str:
    if value is None:
        return "N/A".rjust(width)
    return f"{value:.0f}%".rjust(width)


def power_text(value: float | None, width: int = 5) -> str:
    if value is None:
        return "N/A".rjust(width)
    return f"{value:.0f}W".rjust(width)


def temp_text(value: int | None) -> str:
    if value is None:
        return "N/A"
    return f"{value}C"


def render(snapshot: Snapshot, interval: float) -> str:
    if snapshot.error:
        return "\n".join(
            [
                render_title(snapshot, interval),
                "╒" + "═" * 77 + "╕",
                "│ Error".ljust(78) + "│",
                "╞" + "═" * 77 + "╡",
                "│ " + snapshot.error[:75].ljust(75) + " │",
                "╘" + "═" * 77 + "╛",
            ]
        )

    return "\n".join(
        [
            render_title(snapshot, interval),
            render_devices(snapshot.devices, snapshot.source),
            render_host(),
            render_processes(snapshot.processes),
        ]
    )


def render_title(snapshot: Snapshot, interval: float) -> str:
    left = datetime.now().strftime("%a %b %d %H:%M:%S %Y")
    hint = "(Press h for help or q to quit)"
    source = f"source={snapshot.source} interval={interval:g}s"
    width = max(79, shutil.get_terminal_size((120, 30)).columns)
    middle_width = max(1, width - len(left) - len(hint) - len(source) - 4)
    return f"{left}  {source}{' ' * middle_width}{hint}"


def render_devices(devices: list[DeviceSample], source: str) -> str:
    width = max(79, min(180, shutil.get_terminal_size((160, 30)).columns))
    remaining_width = width - 79
    version = f"ASCENDTOP       Driver/API Source: {source}      Ascend Monitor"
    lines = [
        "╒═════════════════════════════════════════════════════════════════════════════╕",
        "│ " + version[:75].ljust(75) + " │",
    ]

    if not devices:
        lines.extend(
            [
                "╞═════════════════════════════════════════════════════════════════════════════╡",
                "│  No visible devices found                                                   │",
                "╘═════════════════════════════════════════════════════════════════════════════╛",
            ]
        )
        return "\n".join(lines)

    lines.extend(
        [
            "├───────────────────────────────┬──────────────────────┬──────────────────────┤",
            "│ NPU  Name        Health       │ Bus-Id               │ Chip                 │",
            "│ Temp  AICore  NPU  Pwr:Usage │         HBM-Usage    │ HBM-Util  Compute M.  │",
            "╞═══════════════════════════════╪══════════════════════╪══════════════════════╡",
        ]
    )

    if remaining_width > 0:
        lines[-1] = extend_device_rule(lines[-1], remaining_width, top=True)

    for index, device in enumerate(sorted(devices, key=lambda item: item.index)):
        if index:
            separator = "├───────────────────────────────┼──────────────────────┼──────────────────────┤"
            if remaining_width > 0:
                separator = extend_device_rule(separator, remaining_width, top=False)
            lines.append(separator)
        chip = f"Card {device.card_id}" if device.card_id is not None else "Physical"
        hbm_usage = (
            f"{device.memory_used_mb}MiB / {format_mib_precise(device.memory_total_mb)}"
            if device.memory_total_mb
            else "N/A"
        )
        left_row = (
            f"│ {device.index:>3}  {device.name:<19.19} {device.health:>4.4} "
            f"│ {device.bus_id:<16.16} {'':>3} │ {chip:>20.20} │"
        )
        color = device_color(device)
        lines.append(color_device_base_row(left_row, color))
        row1 = len(lines) - 1
        power_status = f"{power_text(device.power_w).strip()} / N/A"
        left_row = (
            f"│ {'N/A':>3}  {temp_text(device.temp_c):>4}  {'N/A':^4} {power_status:>13.13}"
            f" │ {hbm_usage:>20.20} │ {percent_text(device.aicore_util, 7)}  {'Default':>11} │"
        )
        lines.append(color_device_base_row(left_row, color))
        row2 = len(lines) - 1
        if remaining_width > 0:
            append_device_bars(lines, row1, row2, device, remaining_width)
    footer = "╘═══════════════════════════════╧══════════════════════╧══════════════════════╛"
    if remaining_width > 0:
        footer = extend_device_footer(footer, remaining_width)
    lines.append(footer)
    return "\n".join(lines)


def color_device_base_row(row: str, color: str) -> str:
    if not COLOR_ENABLED:
        return row
    if len(row) < 79:
        return colorize(row, color)
    return (
        row[0]
        + colorize(row[1:32], color)
        + row[32]
        + colorize(row[33:55], color)
        + row[55]
        + colorize(row[56:78], color)
        + row[78:]
    )


def extend_device_rule(line: str, remaining_width: int, *, top: bool) -> str:
    if remaining_width >= 44:
        left_width = (remaining_width - 6 + 1) // 2 - 1
        right_width = (remaining_width - 6) // 2 + 1
        if top:
            return line[:-1] + "╪" + "═" * (left_width + 2) + "╤" + "═" * (right_width + 2) + "╕"
        return line[:-1] + "┼" + "─" * (left_width + 2) + "┼" + "─" * (right_width + 2) + "┤"
    if top:
        return line[:-1] + "╪" + "═" * (remaining_width - 1) + "╕"
    return line[:-1] + "┼" + "─" * (remaining_width - 1) + "┤"


def extend_device_footer(line: str, remaining_width: int) -> str:
    if remaining_width >= 44:
        left_width = (remaining_width - 6 + 1) // 2 - 1
        right_width = (remaining_width - 6) // 2 + 1
        return line[:-1] + "╧" + "═" * (left_width + 2) + "╧" + "═" * (right_width + 2) + "╛"
    return line[:-1] + "╧" + "═" * (remaining_width - 1) + "╛"


def append_device_bars(lines: list[str], row1: int, row2: int, device: DeviceSample, remaining_width: int) -> None:
    if remaining_width >= 44:
        left_width = (remaining_width - 6 + 1) // 2 - 1
        right_width = (remaining_width - 6) // 2 + 1
        mem_extra = format_mib_precise(device.memory_used_mb) if device.memory_total_mb else ""
        mem_bw = device.npu_util
        util = device.aicore_util if device.aicore_util is not None else device.npu_util
        power_percent = None
        if device.power_w is not None:
            # Ascend cards usually do not expose power cap through this minimal DCMI view.
            # Use a conservative 450W display scale to make the bar useful without changing data semantics.
            power_percent = min(100.0, device.power_w * 100.0 / 450.0)
        left_top = make_nvitop_bar_chart("MEM", device.memory_percent, left_width, extra_text=mem_extra, swap_text=True, extra_blank=" ")
        right_top = make_nvitop_bar_chart("MBW", mem_bw, right_width, extra_text="", swap_text=False, extra_blank=" ")
        left_bottom = make_nvitop_bar_chart("UTL", util, left_width, extra_text="", swap_text=False, extra_blank=" ")
        right_bottom = make_nvitop_bar_chart("PWR", power_percent, right_width, extra_text=power_text(device.power_w).strip(), swap_text=True, extra_blank=" ")
        lines[row1] += (
            " "
            + colorize(left_top, color_for_percent(device.memory_percent, "memory"))
            + " │ "
            + colorize(right_top, color_for_percent(mem_bw, "memory"))
            + " │"
        )
        lines[row2] += (
            " "
            + colorize(left_bottom, color_for_percent(util, "gpu"))
            + " │ "
            + colorize(right_bottom, color_for_percent(power_percent, "gpu"))
            + " │"
        )
    else:
        bar_width = remaining_width - 3
        lines[row1] += " " + colorize(
            make_nvitop_bar_chart("MEM", device.memory_percent, bar_width, extra_text=format_mib_precise(device.memory_used_mb), swap_text=True),
            color_for_percent(device.memory_percent, "memory"),
        ) + " │"
        lines[row2] += " " + colorize(
            make_nvitop_bar_chart("UTL", device.aicore_util, bar_width),
            color_for_percent(device.aicore_util, "gpu"),
        ) + " │"


def render_host() -> str:
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()
    cpu = psutil.cpu_percent(interval=None)
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0)
    width = max(79, min(180, shutil.get_terminal_size((160, 30)).columns))
    right = f"( Load Average: {load[0]:5.2f} {load[1]:5.2f} {load[2]:5.2f} )"
    left_width = max(20, width - len(right) - 4)
    cpu_line = "[ " + make_nvitop_bar_chart("CPU", cpu, left_width - 4, extra_text=f"UPTIME: {host_uptime_human()}", extra_blank=" ") + " ]"
    mem_line = "[ " + make_nvitop_bar_chart("MEM", vm.percent, left_width - 4, extra_text=f"USED: {bytes_to_gib(vm.used)}", extra_blank=" ") + " ]"
    swp_line = "[ " + make_nvitop_bar_chart("SWP", swap.percent, len(right) - 4) + " ]"
    return "\n".join(
        [
            f"{colorize(cpu_line, 'cyan', ('bold',))}  {colorize(right, None, ('bold',))}",
            f"{colorize(mem_line, 'magenta', ('bold',))}  {colorize(swp_line, 'blue', ('bold',))}",
        ]
    )


def render_processes(processes: list[ProcessSample]) -> str:
    width = max(79, min(180, shutil.get_terminal_size((120, 30)).columns))
    header_tail = "%CPU  %MEM  TIME      COMMAND"
    lines = [
        "╒" + "═" * (width - 2) + "╕",
        "│ " + "Processes:".ljust(width - 4) + " │",
        "│ " + f"{'NPU':>3} {'PID':>7} {'USER':>7} {'NPU-MEM':>8} {'%SM':>3} {'%HMBW':>5}  {header_tail}".ljust(width - 4) + " │",
        "╞" + "═" * (width - 2) + "╡",
    ]

    if not processes:
        lines.extend(
            [
                "│ " + " No running NPU processes found ".ljust(width - 4) + " │",
                "╘" + "═" * (width - 2) + "╛",
            ]
        )
        return "\n".join(lines)

    prev_npu = None
    for proc in sorted(processes, key=lambda item: (item.npu_id, item.pid or 0)):
        prev_npu = proc.npu_id
        command = proc.command
        if proc.container_pid is not None and command == "-":
            command = f"container-pid:{proc.container_pid}"
        fixed = (
            f"{proc.npu_id:>4} "
            f"{str(proc.pid) if proc.pid is not None else '-':>7.7} "
            f"{truncate_user(proc.user):>7} "
            f"{format_mib(proc.memory_mb):>8} "
            f"{'-':>3} "
            f"{'-':>5}  "
            f"{format_percent(proc.cpu_percent):>5} "
            f"{format_percent(proc.memory_percent):>5} "
            f"{proc.running_time:>8}  "
        )
        command_width = max(1, width - 4 - len(fixed))
        lines.append("│ " + fixed + truncate_text(command, command_width).ljust(command_width) + " │")
    lines.append("╘" + "═" * (width - 2) + "╛")
    return "\n".join(lines)


def format_mib(value: int) -> str:
    if value >= 1024:
        return f"{value // 1024}GiB"
    return f"{value}MiB"


def truncate_user(value: str) -> str:
    if not value or value == "-":
        return "-"
    return value[:6] + "+" if len(value) > 7 else value


def truncate_text(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    if width <= 2:
        return value[:width]
    return value[: width - 2] + ".."


def format_mib_precise(value: int) -> str:
    if value >= 1024:
        gib = value / 1024.0
        if gib >= 10:
            return f"{gib:.1f}GiB"
        return f"{gib:.2f}GiB"
    if value >= 100:
        return f"{value:.0f}MiB"
    return f"{value:.1f}MiB"


def bytes_to_gib(value: int) -> str:
    return f"{value / (1024 ** 3):.2f}GiB"


def host_uptime_human() -> str:
    try:
        seconds = time.time() - psutil.boot_time()
    except Exception:
        seconds = 0
    days = seconds / 86400
    if days >= 1:
        return f"{days:.1f} days"
    hours = seconds / 3600
    if hours >= 1:
        return f"{hours:.1f} hours"
    return f"{seconds / 60:.1f} min"


def format_percent(value: float | None) -> str:
    if value is None:
        return "N/A"
    if value < 1000:
        return f"{value:.1f}%"
    return "999+%"


def get_backend(prefer: str):
    errors: list[str] = []
    if prefer in {"auto", "dcmi"}:
        try:
            return DcmiBackend(), []
        except Exception as exc:
            errors.append(f"dcmi: {exc}")
            if prefer == "dcmi":
                raise
    if prefer in {"auto", "npu-smi"}:
        return NpuSmiBackend(), errors
    raise ValueError(f"unknown backend: {prefer}")


def run_once(args: argparse.Namespace) -> int:
    global COLOR_ENABLED
    COLOR_ENABLED = not args.no_color
    try:
        backend, errors = get_backend(args.backend)
        snapshot = backend.snapshot()
    except Exception as exc:
        snapshot = Snapshot(source=args.backend, error=str(exc))
        errors = []

    if errors and not snapshot.error:
        snapshot.error = "; ".join(errors) if not snapshot.devices else None
    sys.stdout.write(render(snapshot, args.interval) + "\n")
    sys.stdout.flush()
    return 1 if snapshot.error else 0


def run_live(args: argparse.Namespace) -> int:
    global COLOR_ENABLED
    COLOR_ENABLED = not args.no_color
    backend, errors = get_backend(args.backend)
    use_alt = not args.no_alt_screen
    if use_alt:
        sys.stdout.write("\033[?1049h")
    try:
        while True:
            try:
                snapshot = backend.snapshot()
                if errors and not snapshot.devices:
                    snapshot.error = "; ".join(errors)
            except Exception as exc:
                snapshot = Snapshot(source=args.backend, error=str(exc))
            sys.stdout.write("\033[H\033[2J")
            sys.stdout.write(render(snapshot, args.interval))
            sys.stdout.write("\n")
            sys.stdout.flush()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        if use_alt:
            sys.stdout.write("\033[?1049l")
            sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="nvitop-like monitor for Ascend NPUs")
    parser.add_argument("-i", "--interval", type=float, default=1.0, help="refresh interval in seconds")
    parser.add_argument(
        "--backend",
        choices=["auto", "dcmi", "npu-smi"],
        default=os.environ.get("ASCENDTOP_BACKEND", "auto"),
        help="data backend",
    )
    parser.add_argument("--once", action="store_true", help="print one snapshot and exit")
    parser.add_argument("--no-alt-screen", action="store_true", help="do not use terminal alternate screen")
    parser.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.interval <= 0:
        print("interval must be > 0", file=sys.stderr)
        return 2
    try:
        if args.once:
            return run_once(args)
        return run_live(args)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"ascendtop: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
