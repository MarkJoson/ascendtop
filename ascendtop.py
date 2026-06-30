#!/usr/bin/env python3
"""nvitop-like terminal monitor for Ascend NPUs."""

from __future__ import annotations

import argparse
import ctypes
import getpass
import math
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import termios
import time
import tty
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

import psutil


__version__ = "0.2.0"

MAX_CARD_NUM = 64
MAX_CHIP_NAME_LEN = 32
MAX_PROCESSES = 512

DCMI_UTILIZATION_RATE_AICORE = 2
DCMI_UTILIZATION_RATE_NPU = 13

ANSI_COLORS = {
    "text": "38;2;214;222;235",
    "muted": "38;2;130;146;170",
    "subtle": "38;2;89;105;132",
    "border": "38;2;79;126;166",
    "border_dim": "38;2;54;79;105",
    "title": "38;2;139;213;202",
    "accent": "38;2;129;161;193",
    "good": "38;2;166;218;149",
    "warn": "38;2;238;212;159",
    "bad": "38;2;235;160;172",
    "memory": "38;2;198;160;246",
    "process": "38;2;196;207;222",
}
ANSI_ATTRS = {
    "bold": 1,
    "dim": 2,
    "italic": 3,
    "underline": 4,
}
COLOR_ENABLED = True
BASE_DEVICE_WIDTH = 79
MAX_RENDER_WIDTH = 180
EXTENDED_DEVICE_MIN_WIDTH = 100
COMPACT_BAR_MIN_WIDTH = 38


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
        codes.append(ANSI_COLORS[color])
    for attr in attrs:
        if attr in ANSI_ATTRS:
            codes.append(str(ANSI_ATTRS[attr]))
    if not codes:
        return result
    return f"\033[{';'.join(codes)}m{result}\033[0m"


def color_for_percent(value: float | None, kind: str = "memory") -> str:
    if value is None:
        return "warn"
    low, high = (10, 80) if kind == "memory" else (10, 75)
    if value >= high:
        return "bad"
    if value >= low:
        return "warn"
    return "good"


def device_color(device: DeviceSample) -> str:
    severity = {
        "good": 0,
        "warn": 1,
        "bad": 2,
    }
    return max(
        (color_for_percent(device.memory_percent, "memory"), color_for_percent(device.aicore_util, "gpu")),
        key=lambda color: severity.get(color, 0),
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
    width = max(0, width)
    if width == 0:
        return ""

    label = f"{prefix}: "
    if percent is not None and not (isinstance(percent, float) and not math.isfinite(percent)):
        if isinstance(percent, str) and percent.endswith("%"):
            percent = percent.replace("%", "")
            percent = float(percent) if "." in percent else int(percent)
        percent_value = float(percent)
        percentage = max(0.0, min(percent_value / 100.0, 1.0))
        text = f"{percent_value:.1f}%" if isinstance(percent, float) and width >= len(label) + 8 else f"{min(round(percent_value), 100):d}%".replace("100%", "MAX")
    else:
        percent_value = None
        percentage = None
        text = "N/A"
        if extra_text and "N/A" not in extra_text.upper() and swap_text and width >= len(label) + len(extra_text):
            text, extra_text = extra_text, ""

    if width <= len(label) + len(text):
        return truncate_text(f"{label}{text}", width).ljust(width)

    bar_width = max(0, width - len(label) - len(text) - 1)
    if percentage is None:
        bar = "░" * bar_width
    else:
        percentage = max(0.0, min(float(percent) / 100.0, 1.0))
        quotient, remainder = divmod(max(0, round(8 * bar_width * percentage)), 8)
        bar = "█" * min(quotient, bar_width)
        if remainder > 0:
            bar += " ▏▎▍▌▋▊▉"[remainder]
        bar = bar[:bar_width].ljust(bar_width)

    bar_chart = f"{label}{bar}"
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
    return truncate_text(f"{bar_chart} {text}", width).ljust(width)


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
    width, height = terminal_dimensions()
    if snapshot.error:
        lines = [
            render_title(snapshot, interval, width),
            border_line("╒", "═", "╕", width),
            frame_line("Error", width),
            border_line("╞", "═", "╡", width),
            frame_line(snapshot.error, width),
            border_line("╘", "═", "╛", width),
        ]
        return "\n".join(lines[:height])

    title_lines = [render_title(snapshot, interval, width)]
    device_lines = render_devices(snapshot.devices, snapshot.source, width).splitlines()
    host_lines = render_host(width).splitlines()
    fixed_lines = title_lines + device_lines + host_lines
    spacer_lines = [""] if len(fixed_lines) + 1 < height else []
    process_budget = max(0, height - len(fixed_lines) - len(spacer_lines))
    process_lines = render_processes(snapshot.processes, width, process_budget).splitlines() if process_budget else []
    lines = fixed_lines + spacer_lines + process_lines
    return "\n".join(lines[:height])


def render_title(snapshot: Snapshot, interval: float, width: int) -> str:
    del snapshot, interval
    timestamp = datetime.now().strftime("%a %b %d %H:%M:%S %Y")
    hint = "q:quit"
    plain = align_left_right(timestamp, hint, width) if width >= len(timestamp) + len(hint) + 1 else truncate_text(timestamp, width)
    if not COLOR_ENABLED:
        return plain
    if plain.endswith(hint) and len(plain) >= len(timestamp) + len(hint):
        return colorize(plain[: len(timestamp)], "title", ("bold",)) + plain[len(timestamp) : -len(hint)] + colorize(hint, "muted")
    return colorize(plain, "title", ("bold",))


def render_devices(devices: list[DeviceSample], source: str, width: int) -> str:
    width = clamp_render_width(width)
    if width < BASE_DEVICE_WIDTH:
        return render_devices_compact(devices, source, width)

    remaining_width = width - BASE_DEVICE_WIDTH if width >= EXTENDED_DEVICE_MIN_WIDTH else 0
    version = f"ASCENDTOP {__version__:<8} Driver/API Source: {source:<8} Ascend Monitor"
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
        return "\n".join(style_box_lines(lines))

    lines.extend(
        [
            "├───────────────────────────────┬──────────────────────┬──────────────────────┤",
            "│ NPU  Name        Health       │ Bus-Id        Device │ Chip                 │",
            "│ Fan  Temp  AIC  Pwr:Usage/Cap│         HBM-Usage    │ HBM-Util  Compute M.  │",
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
        hbm_usage = f"{format_mib(device.memory_used_mb)} / {format_mib_precise(device.memory_total_mb)}" if device.memory_total_mb else "N/A"
        left_row = (
            f"│ {device.index:>3}  {device.name:<19.19} {device.health:>4.4} "
            f"│ {device.bus_id:<16.16} {device.device_id if device.device_id is not None else '-':>3} │ {chip:>20.20} │"
        )
        color = device_color(device)
        lines.append(color_device_base_row(left_row, color))
        row1 = len(lines) - 1
        power_status = f"{power_text(device.power_w).strip()} / N/A"
        left_row = (
            f"│ {'N/A':>3}  {temp_text(device.temp_c):>4} {percent_text(device.aicore_util, 5)} {power_status:>13.13}"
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
    return "\n".join(style_box_lines(lines))


def render_devices_compact(devices: list[DeviceSample], source: str, width: int) -> str:
    version = f"ASCENDTOP {__version__}  source={source}"
    lines = [
        border_line("╒", "═", "╕", width),
        frame_line(version, width),
    ]
    if not devices:
        lines.extend(
            [
                border_line("╞", "═", "╡", width),
                frame_line("No visible devices found", width),
                border_line("╘", "═", "╛", width),
            ]
        )
        return "\n".join(style_box_lines(lines))

    lines.append(border_line("╞", "═", "╡", width))
    inner_width = max(0, width - 4)
    for index, device in enumerate(sorted(devices, key=lambda item: item.index)):
        if index:
            lines.append(border_line("├", "─", "┤", width))
        heading = f"NPU {device.index} {device.name} {device.health}"
        memory = f"{format_mib(device.memory_used_mb)} / {format_mib_precise(device.memory_total_mb)}" if device.memory_total_mb else "N/A"
        detail = (
            f"{temp_text(device.temp_c)}  AIC {percent_text(device.aicore_util).strip()}  "
            f"HBM {memory}  PWR {power_text(device.power_w).strip()}"
        )
        lines.append(frame_line(heading, width))
        lines.append(frame_line(detail, width))
        if width >= COMPACT_BAR_MIN_WIDTH:
            util = device.aicore_util if device.aicore_util is not None else device.npu_util
            lines.append(style_metric_line(frame_line(make_nvitop_bar_chart("MEM", device.memory_percent, inner_width), width), device.memory_percent, "memory"))
            lines.append(style_metric_line(frame_line(make_nvitop_bar_chart("UTL", util, inner_width), width), util, "gpu"))
    lines.append(border_line("╘", "═", "╛", width))
    return "\n".join(style_box_lines(lines))


def color_device_base_row(row: str, color: str) -> str:
    if not COLOR_ENABLED:
        return row
    if len(row) < 79:
        return colorize(row, "text")
    return (
        row[0]
        + colorize(row[1:6], "title", ("bold",))
        + colorize(row[6:32], "text")
        + row[32]
        + colorize(row[33:55], "text")
        + row[55]
        + colorize(row[56:68], "text")
        + colorize(row[68:78], color, ("bold",))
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
        mem_extra = format_mib(device.memory_used_mb) if device.memory_total_mb else ""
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


def render_host(width: int) -> str:
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()
    cpu = psutil.cpu_percent(interval=None)
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0)
    width = clamp_render_width(width)
    if width < 36:
        return colorize(truncate_text(f"CPU {cpu:.1f}% MEM {vm.percent:.1f}% SWP {swap.percent:.1f}%", width), "text")
    if width < BASE_DEVICE_WIDTH:
        inner_width = max(0, width - 4)
        return "\n".join(
            [
                colorize("[ " + make_nvitop_bar_chart("CPU", cpu, inner_width, extra_text=f"UP {host_uptime_human()}") + " ]", color_for_percent(cpu, "gpu")),
                colorize("[ " + make_nvitop_bar_chart("MEM", vm.percent, inner_width, extra_text=f"USED {bytes_to_gib(vm.used)}") + " ]", "memory"),
                colorize("[ " + make_nvitop_bar_chart("SWP", swap.percent, inner_width) + " ]", "accent"),
                colorize(truncate_text(f"( Load Average: {load[0]:.2f} {load[1]:.2f} {load[2]:.2f} )", width), "muted"),
            ]
        )
    right = f"( Load Average: {load[0]:5.2f} {load[1]:5.2f} {load[2]:5.2f} )"
    left_width = max(20, width - len(right) - 4)
    cpu_line = "[ " + make_nvitop_bar_chart("CPU", cpu, left_width - 4, extra_text=f"UPTIME: {host_uptime_human()}", extra_blank=" ") + " ]"
    mem_line = "[ " + make_nvitop_bar_chart("MEM", vm.percent, left_width - 4, extra_text=f"USED: {bytes_to_gib(vm.used)}", extra_blank=" ") + " ]"
    swp_line = "[ " + make_nvitop_bar_chart("SWP", swap.percent, len(right) - 4) + " ]"
    return "\n".join(
        [
            f"{colorize(cpu_line, color_for_percent(cpu, 'gpu'))}  {colorize(right, 'muted')}",
            f"{colorize(mem_line, 'memory')}  {colorize(swp_line, 'accent')}",
        ]
    )


def render_processes(processes: list[ProcessSample], width: int, max_lines: int | None = None) -> str:
    if max_lines is not None and max_lines <= 0:
        return ""
    width = clamp_render_width(width)
    if width < BASE_DEVICE_WIDTH:
        return render_processes_compact(processes, width, max_lines)

    header_tail = "%CPU  %MEM  TIME      COMMAND"
    title = align_left_right("Processes:", host_identity(), width - 4)
    header = [
        style_border("╒" + "═" * (width - 2) + "╕"),
        style_heading("│ " + title + " │"),
        style_heading("│ " + f"{'NPU':>3} {'PID':>7} {'USER':>7} {'NPU-MEM':>8} {'%SM':>3} {'%HMBW':>5}  {header_tail}".ljust(width - 4) + " │"),
        style_border("╞" + "═" * (width - 2) + "╡"),
    ]

    if not processes:
        lines = header + [
            "│ " + " No running NPU processes found ".ljust(width - 4) + " │",
            style_border("╘" + "═" * (width - 2) + "╛"),
        ]
        return "\n".join(limit_box_lines(lines, width, max_lines))

    rows = []
    for proc in sorted(processes, key=lambda item: (item.npu_id, item.pid or 0)):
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
        row = "│ " + fixed + truncate_text(command, command_width).ljust(command_width) + " │"
        rows.append(style_process_row(row, proc))
    lines = header + limit_rows_with_omission(rows, width, max_lines, len(header), 1) + [style_border("╘" + "═" * (width - 2) + "╛")]
    return "\n".join(limit_box_lines(lines, width, max_lines))


def render_processes_compact(processes: list[ProcessSample], width: int, max_lines: int | None = None) -> str:
    title = align_left_right("Processes:", host_identity(), max(0, width - 4))
    header = [
        style_border(border_line("╒", "═", "╕", width)),
        style_heading(frame_line(title, width)),
        style_heading(frame_line("NPU PID      MEM     CPU  COMMAND", width)),
        style_border(border_line("╞", "═", "╡", width)),
    ]
    if not processes:
        lines = header + [frame_line("No running NPU processes found", width), style_border(border_line("╘", "═", "╛", width))]
        return "\n".join(limit_box_lines(lines, width, max_lines))

    rows = []
    for proc in sorted(processes, key=lambda item: (item.npu_id, item.pid or 0)):
        command = f"container-pid:{proc.container_pid}" if proc.container_pid is not None and proc.command == "-" else proc.command
        fixed = (
            f"{proc.npu_id:>3} "
            f"{str(proc.pid) if proc.pid is not None else '-':>7.7} "
            f"{format_mib(proc.memory_mb):>8} "
            f"{format_percent(proc.cpu_percent):>5}  "
        )
        command_width = max(1, width - 4 - len(fixed))
        rows.append(style_process_row(frame_line(fixed + truncate_text(command, command_width), width), proc))

    lines = header + limit_rows_with_omission(rows, width, max_lines, len(header), 1) + [style_border(border_line("╘", "═", "╛", width))]
    return "\n".join(limit_box_lines(lines, width, max_lines))


def limit_rows_with_omission(rows: list[str], width: int, max_lines: int | None, header_count: int, footer_count: int) -> list[str]:
    if max_lines is None:
        return rows
    available = max_lines - header_count - footer_count
    if available <= 0:
        return []
    if len(rows) <= available:
        return rows
    visible = rows[:available]
    omitted = len(rows) - available + 1
    visible[-1] = colorize(frame_line(f"... {omitted} more processes", width), "muted")
    return visible


def limit_box_lines(lines: list[str], width: int, max_lines: int | None) -> list[str]:
    if max_lines is None or len(lines) <= max_lines:
        return lines
    if max_lines <= 0:
        return []
    if max_lines == 1:
        return [truncate_text(lines[0], width)]
    return lines[: max_lines - 1] + [style_border(border_line("╘", "═", "╛", width))]


def terminal_dimensions() -> tuple[int, int]:
    size = shutil.get_terminal_size((120, 30))
    return clamp_render_width(size.columns), max(1, size.lines)


def clamp_render_width(width: int) -> int:
    return max(1, min(MAX_RENDER_WIDTH, width))


def border_line(left: str, fill: str, right: str, width: int) -> str:
    width = clamp_render_width(width)
    if width <= 1:
        return left[:width]
    if width == 2:
        return left + right
    return left + fill * (width - 2) + right


def frame_line(content: object, width: int) -> str:
    width = clamp_render_width(width)
    text = str(content)
    if width < 4:
        return truncate_text(text, width)
    return "│ " + truncate_text(text, width - 4).ljust(width - 4) + " │"


def style_box_lines(lines: list[str]) -> list[str]:
    if not COLOR_ENABLED:
        return lines
    styled = []
    for index, line in enumerate(lines):
        if has_ansi_color(line):
            styled.append(line)
        elif is_rule_line(line):
            styled.append(style_border(line))
        elif index == 1 or "NPU  Name" in line or "Fan  Temp" in line or "Processes:" in line:
            styled.append(style_heading(line))
        elif line.startswith("│ NPU "):
            styled.append(colorize(line, "title", ("bold",)))
        else:
            styled.append(colorize(line, "text"))
    return styled


def is_rule_line(line: str) -> bool:
    return bool(line) and all(char in "╒╕╞╡╘╛├┤┬┴┼╪╤╧─═│╥╨╫" for char in line)


def has_ansi_color(line: str) -> bool:
    return "\033[" in line


def style_border(line: str) -> str:
    return colorize(line, "border")


def style_heading(line: str) -> str:
    return colorize(line, "title", ("bold",))


def style_metric_line(line: str, value: float | None, kind: str) -> str:
    return colorize(line, color_for_percent(value, kind))


def style_process_row(line: str, proc: ProcessSample) -> str:
    if proc.cpu_percent is not None and proc.cpu_percent >= 50:
        return colorize(line, "warn")
    if proc.memory_mb >= 1024:
        return colorize(line, "memory")
    return colorize(line, "process")


def format_mib(value: int) -> str:
    if value >= 10 * 1024:
        return f"{value / 1024.0:.1f}GiB"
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
        if gib >= 100:
            return f"{gib:.1f}GiB"
        return f"{gib:.2f}GiB"
    if value >= 100:
        return f"{value:.0f}MiB"
    return f"{value:.1f}MiB"


def align_left_right(left: str, right: str, width: int) -> str:
    if not right:
        return left[:width].ljust(width)
    if len(left) + len(right) + 1 > width:
        return truncate_text(f"{left} {right}", width).ljust(width)
    return left + " " * (width - len(left) - len(right)) + right


def host_identity() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USER", "-")
    try:
        host = socket.gethostname().split(".", 1)[0]
    except Exception:
        host = "-"
    return f"{user}@{host}"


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
    key_reader = KeyReader()
    if use_alt:
        sys.stdout.write("\033[?1049h")
    key_reader.__enter__()
    try:
        while True:
            if key_reader.read_quit(0.0):
                return 0
            try:
                snapshot = backend.snapshot()
                if errors and not snapshot.devices:
                    snapshot.error = "; ".join(errors)
            except Exception as exc:
                snapshot = Snapshot(source=args.backend, error=str(exc))
            sys.stdout.write("\033[H\033[2J")
            sys.stdout.write(render(snapshot, args.interval))
            sys.stdout.flush()
            if key_reader.wait_for_quit(args.interval):
                return 0
    except KeyboardInterrupt:
        return 0
    finally:
        key_reader.__exit__(None, None, None)
        if use_alt:
            sys.stdout.write("\033[?1049l")
            sys.stdout.flush()


class KeyReader:
    def __init__(self) -> None:
        self.enabled = False
        self.fd: int | None = None
        self.old_settings: list[object] | None = None

    def __enter__(self) -> "KeyReader":
        if not sys.stdin.isatty():
            return self
        self.fd = sys.stdin.fileno()
        try:
            self.old_settings = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
            self.enabled = True
        except termios.error:
            self.fd = None
            self.old_settings = None
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self.enabled and self.fd is not None and self.old_settings is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_settings)
        self.enabled = False

    def wait_for_quit(self, seconds: float) -> bool:
        deadline = time.time() + max(0.0, seconds)
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return False
            if self.read_quit(timeout=min(remaining, 0.1)):
                return True

    def read_quit(self, timeout: float = 0.0) -> bool:
        if not self.enabled:
            time.sleep(timeout)
            return False
        if self.fd is None:
            time.sleep(timeout)
            return False
        readable, _, _ = select.select([self.fd], [], [], timeout)
        if not readable:
            return False
        try:
            data = os.read(self.fd, 32)
        except OSError:
            return False
        return b"q" in data or b"Q" in data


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
