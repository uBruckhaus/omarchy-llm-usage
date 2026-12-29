#!/usr/bin/env python3
"""LLM Monitor collector: stream local-LLM usage as one JSON line per interval (stdlib only).

Runtimes are identified by executable path and systemd cgroup, not by process
name: LM Studio's engine is also called `llama-server`.

- llama.cpp router  llama-server.service (or any other llama-server), plus the
                    one-shot llama.cpp tools (llama-tts, llama-cli, ...) that load a
                    model for a single run, e.g. Simple Reader's Qwen voices
- Ollama            ollama serve / ollama runner
- LM Studio         the lm-studio daemon and its bundled engines (~/.lmstudio)
- vLLM              `vllm serve` / vllm.entrypoints and its VLLM::* engine processes
- Strata            `serve.server` and its `strata` / `strata-*` `--serve` engine processes

Per-process GPU memory comes from DRM fdinfo (drm-memory-vram), deduplicated by
drm-client-id, on AMD GPUs, or from NVML (libnvidia-ml.so.1, loaded in-process
via ctypes) on NVIDIA GPUs, so the monitor shows which runtime actually holds VRAM.
Model details come from the runtimes' local HTTP APIs, which are only queried
while the runtime is running (no API call ever starts a service).
"""
import atexit
import ctypes
import glob
import http.client
import importlib.util
import io
import json
import math
import os
import re
import select
import shutil
import socket
import sys
import time
import urllib.parse

MIN_INTERVAL, MAX_INTERVAL = 1.0, 300.0
DEFAULT_INTERVAL = 5.0
MIN_LIST_INTERVAL, MAX_LIST_INTERVAL = 5.0, 3600.0
DEFAULT_LIST_INTERVAL = 60.0


def parse_interval(text, default=DEFAULT_INTERVAL):
    """Seconds between snapshots from a setting or a command, kept in 1..300 s;
    `default` for anything that is not a finite number."""
    try:
        value = float(str(text).strip()[:16])
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return min(MAX_INTERVAL, max(MIN_INTERVAL, value))


def parse_list_interval(text, default=DEFAULT_LIST_INTERVAL):
    """Seconds between cached runtime model-list requests (5..3600 s), or 0.0
    when runtime HTTP API polling is disabled; `default` for anything else."""
    cleaned = str(text).strip().lower()[:16]
    if cleaned in ("0", "0.0", "off", "false", "none"):
        return 0.0
    try:
        value = float(cleaned)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value < 0:
        return default
    if value == 0:
        return 0.0
    return min(MAX_LIST_INTERVAL, max(MIN_LIST_INTERVAL, value))


# Seconds between snapshots. The bar passes the user's "Refresh interval" with
# --interval and a shorter one on stdin while its panel is open (see main()).
INTERVAL = parse_interval(os.environ.get("LLM_USAGE_INTERVAL", DEFAULT_INTERVAL))
PAGE = os.sysconf("SC_PAGE_SIZE")
TICKS = os.sysconf("SC_CLK_TCK")
CPUS = os.cpu_count() or 1
PORTS = {"llamacpp": 8080, "ollama": 11434, "lmstudio": 1234, "vllm": 8000, "strata": 8080}  # vllm, strata: --port wins
NAMES = {"llamacpp": "llama.cpp", "ollama": "Ollama", "lmstudio": "LM Studio", "vllm": "vLLM", "strata": "Strata"}
RUNTIMES = ("llamacpp", "ollama", "lmstudio", "vllm", "strata")


def read(path, default=""):
    """Text of a /proc or sysfs file. Process names and command lines are chosen by
    the process's owner, any local user, so bytes that are not UTF-8 are replaced
    instead of raising."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except (OSError, ValueError):
        return default


# Whoever listens on a runtime's port answers, not necessarily the runtime:
# replies are capped in size and in total time, headers included, so they can
# neither exhaust memory nor stall the collector. The request is capped too
# (model ids in its query come from the same port) and sending it counts
# against the same deadline.
HTTP_LIMIT = 4 * 2**20
HTTP_DEADLINE = 2.0
HTTP_PATH_LIMIT = 4096
# Longest model id from llama.cpp's /models that is sent back in ?model=;
# longer, non-text or not UTF-8 ids get no follow-up requests (a percent-encoded
# id of MODEL_ID_LIMIT characters still fits HTTP_PATH_LIMIT).
MODEL_ID_LIMIT = 256
PATH_RE = re.compile(r"/[\x21-\x7e]*")


class _DeadlineReader(io.RawIOBase):
    """Socket reads that fail once `deadline` passes, however slowly bytes arrive."""

    def __init__(self, sock, deadline, timeout):
        self.sock, self.deadline, self.timeout = sock, deadline, timeout

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP deadline exceeded")
        self.sock.settimeout(min(self.timeout, remaining))
        return self.sock.recv_into(buffer)


def _send_before(sock, data, deadline, timeout):
    """sock.sendall(data) that fails once `deadline` passes, however slowly the
    peer takes the bytes."""
    view = memoryview(data)
    while view:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP deadline exceeded")
        sock.settimeout(min(timeout, remaining))
        sent = sock.send(view)
        if not sent:
            raise OSError("connection closed while sending")
        view = view[sent:]


class _DeadlineSocket:
    def __init__(self, sock, deadline, timeout):
        self.reader = _DeadlineReader(sock, deadline, timeout)

    def makefile(self, *args, **kwargs):
        return io.BufferedReader(self.reader)


# A runtime whose process runs but whose port does not answer (still starting,
# HTTP server switched off, hung) is not asked every snapshot: after a failed
# connection the port waits 2, 4, 8 … snapshot intervals, at most BACKOFF_MAX
# seconds. A successful connection, a change of the runtime's processes or the
# panel opening (refresh) clears it.
BACKOFF_MAX = 300.0
_down = {}  # port -> (failed connections in a row, monotonic time of the next try)


# Snapshots come INTERVAL seconds apart, give or take the time the requests before
# took; a wait that ends within this much of the next snapshot counts as over.
TIMING_GRACE = 0.5


def port_waiting(port, now=None):
    entry = _down.get(port)
    return entry is not None and (time.monotonic() if now is None else now) + TIMING_GRACE < entry[1]


def port_failed(port, now=None):
    now = time.monotonic() if now is None else now
    failures = min(_down.get(port, (0, 0.0))[0] + 1, 16)
    _down[port] = (failures, now + min(BACKOFF_MAX, INTERVAL * 2 ** failures))


def port_answered(port):
    _down.pop(port, None)


def http_get(port, path, timeout=0.6):
    """Body of a local GET, or None when HTTP polling is disabled, it fails,
    exceeds HTTP_LIMIT or HTTP_DEADLINE, `path` is longer than HTTP_PATH_LIMIT
    or holds anything but printable ASCII (or the port is backing off)."""
    if LIST_EVERY <= 0:
        return None
    if not isinstance(path, str) or len(path) > HTTP_PATH_LIMIT or not PATH_RE.fullmatch(path):
        return None
    start = time.monotonic()
    if port_waiting(port, start):
        return None
    deadline = start + HTTP_DEADLINE
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    except OSError:
        port_failed(port, start)
        return None
    port_answered(port)
    try:
        with sock:
            _send_before(sock, f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                         "Accept: application/json, text/plain\r\nConnection: close\r\n\r\n".encode(),
                         deadline, timeout)
            response = http.client.HTTPResponse(_DeadlineSocket(sock, deadline, timeout), method="GET")
            try:
                response.begin()
                if not 200 <= response.status < 300:
                    return None
                if int(response.headers.get("Content-Length") or 0) > HTTP_LIMIT:
                    return None
                body = bytearray()
                while chunk := response.read1(65536):
                    body += chunk
                    if len(body) > HTTP_LIMIT:
                        return None
                return bytes(body)
            finally:
                response.close()
    except (OSError, ValueError, http.client.HTTPException):
        return None


def _no_constant(name):
    raise ValueError(f"{name} is not a number JSON.parse accepts")


def _finite_float(text):
    """A JSON number as float; valid JSON such as 1e999 overflows to infinity."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text[:20]} does not fit a float")
    return value


def http_json(port, path, timeout=0.6):
    """Parsed JSON of a local GET; replies with NaN, Infinity or a number that
    overflows (1e999) count as no reply."""
    body = http_get(port, path, timeout)
    try:
        return json.loads(body, parse_constant=_no_constant, parse_float=_finite_float) if body is not None else None
    except (ValueError, RecursionError):
        return None


# Token counts, context sizes and byte sizes from a runtime: larger values are
# not real (2**53 is also where JavaScript numbers stop being exact).
MAX_QUANTITY = 2**53


def finite(value):
    """`value` if it is a finite int or float, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if isinstance(value, int) or math.isfinite(value) else None


def quantity(value):
    """A count or size from a runtime's reply as an int in 0..MAX_QUANTITY, else None
    (text, lists, booleans, negative, NaN, infinite or absurdly large numbers)."""
    value = finite(value)
    if value is None or not 0 <= value <= MAX_QUANTITY:
        return None
    return int(value)


def port_open(port):
    """Whether something listens on a local port (a TCP connect, no request);
    False without trying while HTTP polling is disabled or the port is backing off."""
    if LIST_EVERY <= 0:
        return False
    now = time.monotonic()
    if port_waiting(port, now):
        return False
    with socket.socket() as probe:
        probe.settimeout(0.2)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            port_answered(port)
            return True
    port_failed(port, now)
    return False


# Model lists change only when a model is loaded or unloaded, so they are asked at
# most every LIST_EVERY seconds (0 disables all runtime HTTP API polling), and
# right away when the runtime's processes change (a server or runner started or
# ended) or its VRAM moves by LIST_VRAM_STEP (a model loaded, unloaded or went to
# sleep), and when the panel opens. LM Studio and Ollama log every request; asking
# them every snapshot filled their logs (issue #1). A list that could not be read
# is asked again after 2, 4, 8 … intervals, at most BACKOFF_MAX seconds.
LIST_EVERY = parse_list_interval(os.environ.get("LLM_USAGE_LIST_INTERVAL", DEFAULT_LIST_INTERVAL))
LIST_VRAM_STEP = 512 * 2**20
_lists = {}  # (runtime, port, path) -> {"value", "next", "pids", "vram", "failures"}
_refresh = {"due": False, "last": None}  # the panel asked for fresh figures (main())


def _still_loading(value):
    """A llama.cpp router list with a model still loading: asked again next snapshot,
    since "loaded" may not move the processes or the VRAM any further."""
    rows = value.get("data") if isinstance(value, dict) else None
    # All rows, as llamacpp_server_models() filters before it takes MAX_MODELS
    # (a router lists unloaded models too); the reply is capped at HTTP_LIMIT.
    return isinstance(rows, list) and any(
        isinstance(row, dict) and isinstance(row.get("status"), dict) and row["status"].get("value") == "loading"
        for row in rows)


def list_json(runtime, port, path, pids, vram, probe=False, now=None):
    """A runtime's model list from the cache or, when it is due, from `path`.

    `pids` (sorted tuple) and `vram` (bytes) describe the runtime's processes at
    this snapshot; `probe` checks the port with a plain connect first (LM Studio's
    daemon may run without its HTTP server). A change of processes or VRAM asks at
    once, also past a port's backoff; a list that is merely due waits for it.
    Returns None without contacting the port when LIST_EVERY is 0 (disabled)."""
    if LIST_EVERY <= 0:
        return None
    clock = time.monotonic() if now is None else now
    key = (runtime, port, path)
    entry = _lists.get(key)
    changed = entry is None or entry["pids"] != pids or abs(vram - entry["vram"]) >= LIST_VRAM_STEP
    if not changed and clock + TIMING_GRACE < entry["next"]:
        return entry["value"]
    if changed:
        port_answered(port)  # a server that just started or loaded a model: try it now
    elif port_waiting(port, clock):
        # Due, but the port is backing off: keep the list and wait for the port,
        # without counting a failure that was never tried.
        entry["next"] = max(entry["next"], _down[port][1])
        return entry["value"]
    value = http_json(port, path) if not probe or port_open(port) else None
    if value is not None:
        # A model still loading: asked again at the very next snapshot.
        failures, delay = 0, (0.0 if _still_loading(value) else LIST_EVERY)
    else:
        # A fresh change starts the count again, like the port's backoff it cleared.
        failures = min((0 if changed else entry["failures"]) + 1, 16)
        delay = min(BACKOFF_MAX, INTERVAL * 2 ** failures)
    next_try = clock + delay  # from before the request, so its own duration adds no drift
    if value is None and port in _down:
        next_try = max(next_try, _down[port][1])
    _lists[key] = {"value": value, "next": next_try, "pids": pids, "vram": vram, "failures": failures}
    return value


def forget_lists(running, ports):
    """Drop cached lists of runtimes that stopped, and backoff state of ports no
    runtime uses any more, so neither grows."""
    for key in [key for key in _lists if key[0] not in running or key[1] != ports.get(key[0])]:
        del _lists[key]
    for port in [port for port in _down if port not in ports.values()]:
        del _down[port]


def take_refresh():
    """Forget every cached list and backoff once when the panel asked for it."""
    if _refresh["due"]:
        _refresh["due"] = False
        _lists.clear()
        _down.clear()


# --- GPU and system -----------------------------------------------------------

NVML_SUCCESS = 0
NVML_ERROR_INSUFFICIENT_SIZE = 7
NVML_TEMPERATURE_GPU = 0
NVML_VALUE_NOT_AVAILABLE = (1 << 64) - 1
NVML_MAX_DEVICES = 32
NVML_MAX_PROCESSES = 2048
NVML_MAX_VRAM = 1 << 50  # 1 PiB sanity cap against driver sentinels


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_uint64),
        ("free", ctypes.c_uint64),
        ("used", ctypes.c_uint64),
    ]


class _NvmlUtilization(ctypes.Structure):
    _fields_ = [
        ("gpu", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
    ]


class _NvmlPciInfo(ctypes.Structure):
    _fields_ = [
        ("busIdLegacy", ctypes.c_char * 16),
        ("domain", ctypes.c_uint32),
        ("bus", ctypes.c_uint32),
        ("device", ctypes.c_uint32),
        ("pciDeviceId", ctypes.c_uint32),
        ("pciSubSystemId", ctypes.c_uint32),
        ("busId", ctypes.c_char * 32),
    ]


class _NvmlProcessInfo(ctypes.Structure):
    _fields_ = [
        ("pid", ctypes.c_uint32),
        ("usedGpuMemory", ctypes.c_uint64),
        ("gpuInstanceId", ctypes.c_uint32),
        ("computeInstanceId", ctypes.c_uint32),
    ]


def _nvml_fn(lib, names, argtypes, restype=ctypes.c_uint):
    for name in names:
        fn = getattr(lib, name, None)
        if fn is not None:
            if hasattr(fn, "argtypes"):
                fn.argtypes = argtypes
                fn.restype = restype
            return fn
    return None


def _normalize_pci_slot(raw):
    text = raw.decode("ascii", "ignore").strip().lower()
    if re.fullmatch(r"0000[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]+", text):
        text = text[4:]
    return "".join(ch for ch in text if ch.isprintable() and ch not in "<>&")[:32]


class _NvmlGpu:
    """In-process NVML reader (libnvidia-ml.so.1) for NVIDIA GPUs."""

    def __init__(self, lib, handle, funcs, slot=""):
        self._lib = lib
        self._handle = handle
        self._funcs = funcs
        self._slot = slot
        self._closed = False

    def _suspended(self):
        return bool(self._slot) and read(f"/sys/bus/pci/devices/{self._slot}/power/runtime_status").strip() == "suspended"

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._funcs["shutdown"]()
        except Exception:
            pass

    def stats(self):
        if self._closed or self._suspended():
            return None
        mem = _NvmlMemory()
        try:
            if self._funcs["memory"](self._handle, ctypes.byref(mem)) != NVML_SUCCESS:
                return None
        except Exception:
            return None
        vram_total = int(mem.total) if 0 < mem.total <= NVML_MAX_VRAM else 0
        vram_used = int(mem.used) if mem.used < NVML_VALUE_NOT_AVAILABLE and mem.used <= NVML_MAX_VRAM else 0
        if vram_total:
            vram_used = min(vram_used, vram_total)
        busy = temp = power = None
        util_fn = self._funcs["utilization"]
        if util_fn is not None:
            util = _NvmlUtilization()
            try:
                if util_fn(self._handle, ctypes.byref(util)) == NVML_SUCCESS and util.gpu <= 100:
                    busy = float(util.gpu)
            except Exception:
                pass
        temp_fn = self._funcs["temperature"]
        if temp_fn is not None:
            value = ctypes.c_uint32(0)
            try:
                if temp_fn(self._handle, NVML_TEMPERATURE_GPU, ctypes.byref(value)) == NVML_SUCCESS and value.value < 250:
                    temp = float(value.value)
            except Exception:
                pass
        power_fn = self._funcs["power"]
        if power_fn is not None:
            mw = ctypes.c_uint32(0)
            try:
                if power_fn(self._handle, ctypes.byref(mw)) == NVML_SUCCESS and mw.value < 10_000_000:
                    power = round(mw.value / 1000.0, 2)
            except Exception:
                pass
        slot = self._slot
        if not slot:
            pci_fn = self._funcs["pci"]
            if pci_fn is not None:
                pci = _NvmlPciInfo()
                try:
                    if pci_fn(self._handle, ctypes.byref(pci)) == NVML_SUCCESS:
                        slot = _normalize_pci_slot(pci.busId or pci.busIdLegacy)
                        self._slot = slot
                except Exception:
                    pass
        return {
            "vram_used": vram_used,
            "vram_total": vram_total,
            "busy": busy,
            "temp": temp,
            "power": power,
            "slot": slot,
        }

    def _query_processes(self, fn):
        if fn is None or self._closed or self._suspended():
            return None
        count = ctypes.c_uint32(0)
        try:
            ret = fn(self._handle, ctypes.byref(count), None)
        except Exception:
            return None
        if ret == NVML_SUCCESS:
            return []
        if ret != NVML_ERROR_INSUFFICIENT_SIZE:
            return None
        if count.value == 0:
            return []
        for _ in range(3):
            cap = min(int(count.value), NVML_MAX_PROCESSES)
            if cap <= 0:
                return []
            buf = (_NvmlProcessInfo * cap)()
            actual = ctypes.c_uint32(cap)
            try:
                ret = fn(self._handle, ctypes.byref(actual), buf)
            except Exception:
                return None
            if ret == NVML_SUCCESS:
                n = min(int(actual.value), cap)
                return [(str(buf[i].pid), int(buf[i].usedGpuMemory)) for i in range(n) if buf[i].pid > 0]
            if ret == NVML_ERROR_INSUFFICIENT_SIZE and cap < NVML_MAX_PROCESSES:
                count = ctypes.c_uint32(min(max(int(actual.value), cap) + 16, NVML_MAX_PROCESSES))
                continue
            return None
        return None

    def process_vram(self):
        """Per-PID VRAM bytes across compute and graphics contexts (deduplicated per PID)."""
        usage = {}
        ok = False
        for key in ("compute_procs", "graphics_procs"):
            rows = self._query_processes(self._funcs[key])
            if rows is None:
                continue
            ok = True
            for pid, mem in rows:
                if mem >= NVML_VALUE_NOT_AVAILABLE or mem > NVML_MAX_VRAM:
                    mem = 0
                if mem > usage.get(pid, 0):
                    usage[pid] = mem
                else:
                    usage.setdefault(pid, 0)
        return usage if ok else None


def _open_nvml(loader=None):
    """Return (vram_total, _NvmlGpu) for the largest NVIDIA GPU, or None."""
    try:
        lib = (loader or ctypes.CDLL)("libnvidia-ml.so.1")
    except OSError:
        return None
    init = _nvml_fn(lib, ("nvmlInit_v2", "nvmlInit"), [])
    shutdown = _nvml_fn(lib, ("nvmlShutdown",), [])
    get_count = _nvml_fn(lib, ("nvmlDeviceGetCount_v2", "nvmlDeviceGetCount"), [ctypes.POINTER(ctypes.c_uint32)])
    get_handle = _nvml_fn(lib, ("nvmlDeviceGetHandleByIndex_v2", "nvmlDeviceGetHandleByIndex"),
                          [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)])
    get_memory = _nvml_fn(lib, ("nvmlDeviceGetMemoryInfo",), [ctypes.c_void_p, ctypes.POINTER(_NvmlMemory)])
    if not all((init, shutdown, get_count, get_handle, get_memory)):
        return None
    try:
        if init() != NVML_SUCCESS:
            return None
    except Exception:
        return None
    funcs = {
        "shutdown": shutdown,
        "memory": get_memory,
        "utilization": _nvml_fn(lib, ("nvmlDeviceGetUtilizationRates",),
                                [ctypes.c_void_p, ctypes.POINTER(_NvmlUtilization)]),
        "temperature": _nvml_fn(lib, ("nvmlDeviceGetTemperature",),
                                [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]),
        "power": _nvml_fn(lib, ("nvmlDeviceGetPowerUsage",), [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]),
        "pci": _nvml_fn(lib, ("nvmlDeviceGetPciInfo_v3",), [ctypes.c_void_p, ctypes.POINTER(_NvmlPciInfo)]),
        "compute_procs": _nvml_fn(lib, ("nvmlDeviceGetComputeRunningProcesses_v3",),
                                  [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(_NvmlProcessInfo)]),
        "graphics_procs": _nvml_fn(lib, ("nvmlDeviceGetGraphicsRunningProcesses_v3",),
                                   [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(_NvmlProcessInfo)]),
    }
    count = ctypes.c_uint32(0)
    try:
        if get_count(ctypes.byref(count)) != NVML_SUCCESS or count.value == 0:
            shutdown()
            return None
    except Exception:
        try:
            shutdown()
        except Exception:
            pass
        return None
    best = None
    for idx in range(min(int(count.value), NVML_MAX_DEVICES)):
        handle = ctypes.c_void_p()
        mem = _NvmlMemory()
        try:
            if get_handle(idx, ctypes.byref(handle)) != NVML_SUCCESS:
                continue
            if get_memory(handle, ctypes.byref(mem)) != NVML_SUCCESS:
                continue
        except Exception:
            continue
        size = int(mem.total) if 0 < mem.total <= NVML_MAX_VRAM else 0
        if size > 0 and (not best or size > best[0]):
            best = (size, handle)
    if not best:
        try:
            shutdown()
        except Exception:
            pass
        return None
    slot = ""
    pci_fn = funcs["pci"]
    if pci_fn is not None:
        pci = _NvmlPciInfo()
        try:
            if pci_fn(best[1], ctypes.byref(pci)) == NVML_SUCCESS:
                slot = _normalize_pci_slot(pci.busId or pci.busIdLegacy)
        except Exception:
            pass
    return best[0], _NvmlGpu(lib, best[1], funcs, slot=slot)


def _amd_gpu():
    """Return (vram_total, sysfs_dir) for the AMD card with the largest VRAM, or None."""
    best = None
    for total in glob.glob("/sys/class/drm/card*/device/mem_info_vram_total"):
        try:
            size = int(read(total, "0"))
        except ValueError:
            continue
        if size > 0 and (not best or size > best[0]):
            best = (size, os.path.dirname(total))
    return best


def select_gpu(amd_probe=_amd_gpu, nvml_probe=_open_nvml):
    """Pick the GPU with the largest VRAM across AMD sysfs and NVIDIA NVML."""
    amd = amd_probe()
    nvml = nvml_probe()
    if nvml and (not amd or nvml[0] > amd[0]):
        return None, nvml[1]
    if nvml:
        nvml[1].close()
    return (amd[1] if amd else None), None


GPU_DIR, NVML_GPU = select_gpu()
if NVML_GPU is not None:
    atexit.register(NVML_GPU.close)
GPU_SLOT = (re.search(r"PCI_SLOT_NAME=(\S+)", read(f"{GPU_DIR}/uevent")) or [None, ""])[1] if GPU_DIR else ""
HWMON = (glob.glob(f"{GPU_DIR}/hwmon/hwmon*") or [None])[0] if GPU_DIR else None


def gpu_stats():
    if NVML_GPU is not None:
        return NVML_GPU.stats()
    if not GPU_DIR:
        return None
    def number(path, scale=1.0):
        try:
            value = float(read(path).strip()) / scale
        except ValueError:
            return None
        return value if math.isfinite(value) else None
    uevent = read(f"{GPU_DIR}/uevent")
    match = re.search(r"PCI_SLOT_NAME=(\S+)", uevent)
    return {
        "vram_used": int(number(f"{GPU_DIR}/mem_info_vram_used") or 0),
        "vram_total": int(number(f"{GPU_DIR}/mem_info_vram_total") or 0),
        "busy": number(f"{GPU_DIR}/gpu_busy_percent"),
        "temp": number(f"{HWMON}/temp1_input", 1000) if HWMON else None,
        "power": number(f"{HWMON}/power1_average", 1e6) if HWMON else None,
        "slot": match.group(1) if match else "",
    }


_last_cpu = None


def system_stats():
    global _last_cpu
    fields = [int(value) for value in read("/proc/stat").splitlines()[0].split()[1:]]
    idle, total = fields[3] + fields[4], sum(fields[:8])
    cpu = None
    if _last_cpu:
        busy = (total - _last_cpu[1]) - (idle - _last_cpu[0])
        cpu = round(100.0 * busy / max(1, total - _last_cpu[1]), 1)
    _last_cpu = (idle, total)
    info = {}
    for line in read("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        info[key] = int(rest.split()[0]) * 1024 if rest.split() else 0
    return {"cpu": cpu, "mem_used": info.get("MemTotal", 0) - info.get("MemAvailable", 0), "mem_total": info.get("MemTotal", 0)}


# --- Processes ----------------------------------------------------------------

def clean(text, limit=120):
    """Names from runtime APIs and /proc, safe to show in any Qt label.

    Without "<" and ">" Qt never treats the text as rich text, so a model
    or process name cannot carry markup such as remote images.
    """
    text = "".join(ch for ch in str(text or "") if ch.isprintable() and ch not in "<>&")
    return text.strip()[:limit]


def trusted(pid):
    """Our own processes, or system services, which only root can start.

    Another local account's processes would let that account choose the
    names, model names and API answers this widget shows.
    """
    try:
        if os.stat(f"/proc/{pid}").st_uid == os.getuid():
            return True
    except OSError:
        return False
    return any(line.split(":", 2)[-1].startswith("/system.slice/")
               for line in read(f"/proc/{pid}/cgroup").splitlines())


# One-shot llama.cpp programs: they load a model on the GPU for one run and serve
# no HTTP API, so they report VRAM, CPU and RAM but no context or output buffers.
# (/proc/<pid>/comm is cut to 15 characters.)
LLAMACPP_TOOLS = ("llama-tts", "llama-cli", "llama-mtmd-cli", "llama-run", "llama-simple")


def _proc_exe(pid):
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def classify(pid, comm, cmdline):
    # Several runtimes ship an engine called llama-server (Ollama 0.3x, LM Studio),
    # so the owning systemd unit and the executable path decide, not the name.
    cgroup = read(f"/proc/{pid}/cgroup")
    if "ollama.service" in cgroup or comm == "ollama" or "/ollama/" in cmdline or "/blobs/sha256-" in cmdline:
        return "ollama"
    if ".lmstudio" in cmdline or "lm-studio" in cmdline or comm.startswith("lm-studio"):
        return "lmstudio"
    if "llama-server.service" in cgroup or comm == "llama-server" or comm in LLAMACPP_TOOLS:
        return "llamacpp"
    # vLLM renames its engine and worker processes to VLLM::EngineCore, VLLM::Worker...
    if comm.lower().startswith("vllm") or re.search(r"\bvllm(\s+serve\b|\.entrypoints)", cmdline):
        return "vllm"
    # Strata engine binaries (`strata`, `strata-hy4`, `strata-ling32`, ...; comm is cut to 15 chars).
    # Require --serve or the components folder so /usr/bin/strata (file manager) and CLI commands stay excluded.
    if comm == "strata" or comm.startswith("strata-"):
        if (re.search(r"(?:^|\s)--serve(?:\s|$)", cmdline)
                or "/strata/components/" in cmdline
                or "/strata/components/" in _proc_exe(pid)):
            return "strata"
    # Strata HTTP server (`python -m serve.server` or `serve/server.py`).
    # Require explicit Strata evidence (path or argument), never a bare `--engine` flag.
    if comm.startswith("python") and re.search(r"(?:^|\s)(?:-m\s+serve\.server|[^\s]*serve/server\.py)(?:\s|$)", cmdline):
        if "strata" in cmdline.lower() or "/strata/" in _proc_exe(pid).lower():
            return "strata"
    return None


def process_table():
    """Runtime processes, grouped by runtime id."""
    groups = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = entry.name
        comm = read(f"/proc/{pid}/comm").strip()
        maybe_vllm = comm.lower().startswith("vllm") or comm.startswith("python")
        maybe_strata = comm == "strata" or comm.startswith("strata-")
        if (comm not in ("llama-server", "ollama") + LLAMACPP_TOOLS
                and not comm.startswith("lm-studio") and not maybe_vllm and not maybe_strata):
            continue
        if not trusted(pid):
            continue
        cmdline = read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()
        if (comm.startswith("python") and "vllm" not in cmdline
                and "serve.server" not in cmdline and "serve/server.py" not in cmdline):
            continue
        runtime = classify(pid, comm, cmdline)
        if runtime:
            groups.setdefault(runtime, []).append((pid, comm, cmdline))
    return groups


def proc_ticks(pid):
    stat = read(f"/proc/{pid}/stat")
    fields = stat[stat.rfind(")") + 2:].split()
    try:
        return int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return 0


def proc_pss(pid):
    for line in read(f"/proc/{pid}/smaps_rollup").splitlines():
        if line.startswith("Pss:"):
            return int(line.split()[1]) * 1024
    for line in read(f"/proc/{pid}/status").splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return 0


def _kib(info, *keys):
    for key in keys:
        match = re.search(rf"^{key}:\s*(\d+)\s*KiB", info, re.M)
        if match:
            return int(match.group(1)) * 1024
    return 0


def proc_vram(pid):
    """(resident, requested) GPU memory of a process, from DRM fdinfo, one entry per DRM client.

    `drm-memory-vram` / `amd-requested-vram` include buffers the driver evicted to
    system RAM when VRAM ran full; only `drm-resident-vram` is really on the GPU.
    """
    clients = {}
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return 0, 0
    for fd in fds:
        try:
            if not os.readlink(f"/proc/{pid}/fd/{fd}").startswith("/dev/dri/"):
                continue
        except OSError:
            continue
        info = read(f"/proc/{pid}/fdinfo/{fd}")
        client = re.search(r"drm-client-id:\s*(\d+)", info)
        if not client or (GPU_SLOT and f"drm-pdev:\t{GPU_SLOT}" not in info and "drm-pdev:" in info):
            continue  # other GPU (e.g. the iGPU) or no DRM client
        resident = _kib(info, "drm-resident-vram", "drm-memory-vram")
        requested = max(resident, _kib(info, "amd-requested-vram", "drm-total-vram", "drm-memory-vram"))
        clients[client.group(1)] = (resident, requested)
    return sum(value[0] for value in clients.values()), sum(value[1] for value in clients.values())


_last_ticks = {}
_last_time = None
_seen_pids = {}  # runtime -> sorted pids at the last snapshot (a change re-asks its port)


def model_from_cmdline(cmdline):
    match = re.search(r"(?:--model|-m)\s+(\S+)", cmdline)
    if not match:
        return ""
    name = os.path.basename(match.group(1))
    return clean(re.sub(r"\.gguf$", "", name))


# --- Clients: who is talking to a runtime right now ----------------------------

def socket_owners():
    owners = {}
    for fd_dir in glob.glob("/proc/[0-9]*/fd"):
        pid = fd_dir.split("/")[2]
        try:
            for fd in os.listdir(fd_dir):
                try:
                    target = os.readlink(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if target.startswith("socket:["):
                    owners.setdefault(target[8:-1], set()).add(pid)
        except OSError:
            continue
    return owners


def client_label(pid):
    cmdline = read(f"/proc/{pid}/cmdline").replace("\0", " ")
    comm = read(f"/proc/{pid}/comm").strip()
    if "app.native" in cmdline or "simple-recipes" in cmdline:
        return "Simple Recipes"
    if "/pi/" in cmdline or comm == "pi":
        return "pi"
    if "opencode" in cmdline:
        return "opencode"
    if "kindle-reader" in cmdline or "KindleReader" in cmdline or "simple-reader" in cmdline:
        return "Simple Reader"
    if "lm-studio" in cmdline:
        return None
    return clean(comm, 40) or None


def _has_strata_server(processes):
    return any("serve.server" in cmdline or "serve/server.py" in cmdline for _, _, cmdline in processes)


def _port_listened_by(port, pids):
    """True when a LISTEN socket on `port` belongs to one of `pids`."""
    if not pids:
        return False
    hex_port = f"{int(port):04X}"
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in read(table).splitlines()[1:]:
            parts = line.split()
            if len(parts) < 10 or parts[3] != "0A":  # LISTEN
                continue
            if parts[1].rsplit(":", 1)[-1].upper() == hex_port:
                inodes.add(parts[9])
    if not inodes:
        return False
    owners = socket_owners()
    for inode in inodes:
        held = owners.get(inode)
        if not held:
            continue
        held_pids = {held} if isinstance(held, str) else set(held)
        if held_pids & pids:
            return True
    return False


def clients_by_port(running=None):
    wanted = {}
    for runtime, port in PORTS.items():
        if running is not None and runtime not in running:
            continue
        if runtime == "strata" and isinstance(running, dict) and running.get("strata") and not _has_strata_server(running["strata"]):
            continue
        if port in wanted and isinstance(running, dict) and running.get(runtime):
            if _port_listened_by(port, {pid for pid, _, _ in running[runtime]}):
                wanted[port] = runtime
        else:
            wanted[port] = runtime
    inodes = {}
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in read(table).splitlines()[1:]:
            parts = line.split()
            if len(parts) < 10 or parts[3] != "01":  # ESTABLISHED
                continue
            remote_port = int(parts[2].rsplit(":", 1)[1], 16)
            if remote_port in wanted:
                inodes[parts[9]] = wanted[remote_port]
    if not inodes:
        return {}
    owners = socket_owners()
    found = {}
    for inode, runtime in inodes.items():
        held = owners.get(inode)
        if not held:
            continue
        for pid in ([held] if isinstance(held, str) else sorted(held)):
            label = client_label(pid) if pid and trusted(pid) else None
            if label and label not in found.setdefault(runtime, []):
                found[runtime].append(label)
    return found


# --- Runtime model details -------------------------------------------------------

MAX_TRACKED = 16   # entries per cache below: models come and go, the oldest are dropped


def remember(cache, key, value):
    """Store in a cache that never holds more than MAX_TRACKED entries (oldest out first)."""
    cache.pop(key, None)
    cache[key] = value
    while len(cache) > MAX_TRACKED:
        cache.pop(next(iter(cache)))
    return value


_last_output = {}
_speed = {}


def speed_state(key):
    """Generation-speed bookkeeping per runtime and model while the model is listed
    (forget_models); at most MAX_TRACKED of them."""
    state = _speed.get(key) or {"rates": [], "tokens": 0.0, "seconds": 0.0,
                                "counters": None, "live": None, "now": None, "server_avg": None}
    return remember(_speed, key, state)


def forget_models(runtime, listed):
    """Drop the speed and last-reply state of models the runtime no longer lists:
    model ids come from an unauthenticated localhost API, so what is kept for
    them must not grow with every new id."""
    for key in [k for k in _speed if k[0] == runtime and k[1] not in listed]:
        del _speed[key]
    if runtime == "llamacpp":
        for key in [k for k in _last_output if k not in listed]:
            del _last_output[key]


# llama.cpp's --sleep-idle-seconds frees the card only when no request comes in:
# /slots and /metrics count as requests (router mode passes them on to the model),
# so asking every INTERVAL kept an idle model loaded for good. The model's process
# says whether it works: its CPU time grows while it computes (measured on ROCm:
# ~190 ticks a second while generating, 0 when idle) and it writes to its sockets
# while a reply streams out. Asked only then, and once right after (the counters
# of a reply that just ended); the last figures are shown meanwhile. What our own
# request makes it do is not counted: the baseline is read again after asking.
BUSY_TICKS = 5  # clock ticks (1/100 s) between two looks: more is working
_ticks = {}     # pid -> (CPU ticks, bytes written) at the last look
_looked = set()  # pids looked at in this snapshot
_quiet = {}     # model name -> last figures, (was busy at the last look, slots)


def cpu_ticks(pid):
    """utime + stime of a process, None when it cannot be read."""
    stat = read(f"/proc/{pid}/stat")
    try:
        fields = stat[stat.rfind(")") + 2:].split()
        return int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return None


def written(pid):
    """Bytes a process wrote (files and sockets: a streamed reply), None when its
    io file cannot be read (another user's service)."""
    for line in read(f"/proc/{pid}/io").splitlines():
        if line.startswith("wchar:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def activity(pid):
    """(CPU ticks, bytes written) of a process, None when either cannot be read:
    then it is asked every time, as before, so no reply is missed."""
    ticks = cpu_ticks(pid) if pid else None
    wrote = written(pid) if ticks is not None else None
    return None if wrote is None else (ticks, wrote)


def model_busy(pid):
    """Whether the model process worked since the last look (True when unknown)."""
    now = activity(pid)
    if now is None:
        return True
    _looked.add(pid)
    previous = _ticks.get(pid)
    _ticks[pid] = now
    return previous is None or now[0] - previous[0] > BUSY_TICKS or now[1] > previous[1]


def quiet_slots(name, pid, ask):
    """The model's slots, asked only while it works (or just stopped): an idle
    model is left alone so llama.cpp can put it to sleep."""
    busy = model_busy(pid)
    was_busy, last = _quiet.get(name, (True, None))
    if busy or was_busy or last is None:
        last = ask()
        if pid in _ticks:  # what answering us cost it is not work
            _ticks[pid] = activity(pid) or _ticks[pid]
    else:
        last = dict(last, generating=False)
    _quiet[name] = (busy, last)
    return last


def speed_add(state, tokens, seconds):
    rate = finite(tokens / seconds) if tokens > 0 and seconds > 0 else None
    if rate is not None:
        state["rates"] = (state["rates"] + [rate])[-500:]
        state["tokens"] += tokens
        state["seconds"] += seconds


def speed_report(state):
    """now / min / avg / max tokens per second; avg is weighted by tokens.

    The average prefers the runtime's own totals since the model was loaded, so
    it is there right after the monitor starts; min and max need finished replies.
    """
    rates = state["rates"]
    avg = finite(state["server_avg"] or (state["tokens"] / state["seconds"] if state["seconds"] else None))
    now = finite(state["now"])
    if not rates and now is None and avg is None:
        return None
    return {"now": now, "count": len(rates), "avg": avg,
            "min": min(rates) if rates else None, "max": max(rates) if rates else None}


def model_query(model):
    """`?model=<id>` for a llama.cpp request, "" without a model, None for an id
    that is not text, longer than MODEL_ID_LIMIT or not valid UTF-8 (a lone
    surrogate from an escaped JSON string; no request is made then)."""
    if model is None or model == "":
        return ""
    if not isinstance(model, str) or len(model) > MODEL_ID_LIMIT:
        return None
    try:
        return "?model=" + urllib.parse.quote(model, safe="")
    except UnicodeEncodeError:
        return None


def llamacpp_speed(model, state):
    """Speed of finished replies from llama.cpp's /metrics counters.

    tokens_predicted_total / tokens_predicted_seconds_total grow when a reply
    ends and count decode time only (no prompt processing), so each increase is
    the generation speed of the replies that just finished. Needs --metrics.
    """
    query = model_query(model)
    if query is None:
        return
    path = "/metrics" + query
    metrics = prometheus(PORTS["llamacpp"], path, "llamacpp:")
    tokens = sum(value for _, value in metrics.get("llamacpp:tokens_predicted_total", []))
    seconds = sum(value for _, value in metrics.get("llamacpp:tokens_predicted_seconds_total", []))
    if not metrics:
        return
    previous = state["counters"]
    if previous and tokens >= previous[0]:
        speed_add(state, tokens - previous[0], seconds - previous[1])
    elif previous:  # counters went back: the model was reloaded
        state.update(rates=[], tokens=0.0, seconds=0.0)
    state["counters"] = (tokens, seconds)
    state["server_avg"] = finite(tokens / seconds) if tokens > 0 and seconds > 0 else None


def number(value, default=0):
    """An int from a runtime's reply, or `default` for anything else (text, NaN,
    infinity, a list, more than MAX_QUANTITY either way)."""
    try:
        value = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return value if -MAX_QUANTITY <= value <= MAX_QUANTITY else default


def llamacpp_slots(model=None, unified=True):
    """Context and output fill over the server's slots.

    context: with a unified KV cache all slots share one pool and each reports
    all of it as its n_ctx; otherwise each slot has its own part and the parts
    add up. context_used: tokens in the slots (n_prompt_tokens counts generated
    ones too). output_used / output_limit: tokens generated for the reply in
    progress and the most it may produce (n_predict, or what is left of the
    context). The last reply's figures stay visible after it ends, marked as
    not generating.
    """
    query = model_query(model)
    if query is None:
        return {}
    path = "/slots" + query
    slots = http_json(PORTS["llamacpp"], path)
    slots = [slot for slot in slots if isinstance(slot, dict)] if isinstance(slots, list) else []
    if not slots:
        return {}
    used = sum(max(0, number(slot.get("n_prompt_tokens"))) for slot in slots)
    sizes = [max(0, number(slot.get("n_ctx"))) for slot in slots]
    size = max(sizes) if unified else sum(sizes)
    output = {"output_used": 0, "output_limit": 0, "generating": False}
    # Which replies are in progress, kept as one fixed-size value between looks
    # (the ids come from the port and could be anything).
    tasks = hash(tuple(sorted(number(slot.get("id_task"), -1) for slot in slots if slot.get("is_processing"))))
    unlimited = False
    for slot in slots:
        if not slot.get("is_processing"):
            continue
        tokens = slot.get("next_token") if isinstance(slot.get("next_token"), list) else []
        decoded = sum(max(0, number(token.get("n_decoded"))) for token in tokens if isinstance(token, dict))
        params = slot.get("params") if isinstance(slot.get("params"), dict) else {}
        limit = number(params.get("n_predict"), -1)
        if limit <= 0:  # unlimited: the reply can grow until the context is full
            unlimited = True
            limit = max(decoded, max(0, number(slot.get("n_ctx"))) - max(0, number(slot.get("n_prompt_tokens"))) + decoded)
        output["output_used"] += decoded
        output["output_limit"] += limit
        output["generating"] = True
    if unified and unlimited:
        # Replies in a shared pool grow into the same free space: count it once.
        output["output_limit"] = min(output["output_limit"], output["output_used"] + max(0, size - used))
    key = clean(model) if model else ""
    state = speed_state(("llamacpp", key))
    now, live = time.monotonic(), state["live"]
    state["now"] = None
    if output["generating"]:
        if live and live[0] == tasks and output["output_used"] > live[1]:
            state["now"] = (output["output_used"] - live[1]) / max(0.001, now - live[2])
        elif live and live[0] == tasks:
            state["now"] = live[3]  # no new token since the last look: keep the last value
        state["live"] = (tasks, output["output_used"], now, state["now"])
    else:
        state["live"] = None
    llamacpp_speed(model, state)
    if output["generating"]:
        remember(_last_output, key, output)
    else:
        output = dict(_last_output.get(key) or output, generating=False)
    output.update(output_used=min(MAX_QUANTITY, output["output_used"]), output_limit=min(MAX_QUANTITY, output["output_limit"]))
    return {"context_used": min(MAX_QUANTITY, used), "context": min(MAX_QUANTITY, size) or None,
            **output, "speed": speed_report(state)}


def tool_clients(processes):
    """The programs that started one-shot llama.cpp tools (they have no socket to trace)."""
    found = []
    for pid, comm, _ in processes:
        if comm not in LLAMACPP_TOOLS:
            continue
        stat = read(f"/proc/{pid}/stat")
        try:
            parent = stat[stat.rfind(")") + 2:].split()[1]
        except IndexError:
            continue
        label = client_label(parent) if trusted(parent) else None
        if label and label not in found:
            found.append(label)
    return found


def llamacpp_models(processes, fetch_models=None, poll_http=True):
    tools = [(pid, cmdline) for pid, comm, cmdline in processes if comm in LLAMACPP_TOOLS]
    processes = [process for process in processes if process[1] not in LLAMACPP_TOOLS]
    models = [] if not processes else llamacpp_server_models(processes, fetch_models, poll_http=poll_http)
    for _, cmdline in tools:
        name = model_from_cmdline(cmdline)
        if name and all(model["name"] != name for model in models):
            models.append({"name": name, "state": "loaded", "context": None})
    return models


# A router lists every model it knows and each loaded one costs a /slots request:
# only the first MAX_MODELS active rows are looked at, and the follow-ups stop once
# FOLLOW_UP_BUDGET seconds have passed, so a squatter on the port listing
# thousands of slow models delays one snapshot by seconds, not hours.
MAX_MODELS = 8
FOLLOW_UP_BUDGET = 4.0


def listed(data, key):
    """The dict rows of a JSON list field (other shapes give none)."""
    rows = data.get(key) if isinstance(data, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


ENV_TRUE = ("1", "true", "on", "yes", "enabled")
ENV_FALSE = ("0", "false", "off", "no", "disabled")


def argv_list(args):
    """A runtime API's argument list as strings (anything else gives none)."""
    return [arg for arg in args if isinstance(arg, str)] if isinstance(args, list) else []


def server_settings(args, env=None):
    """(requested context or None, unified KV cache) of a llama-server.

    Read like llama.cpp does: arguments in order (the last one wins), then its
    LLAMA_ARG_* environment for what the arguments leave out. The cache is
    unified unless set otherwise or the number of slots is given (-np > 0).
    """
    env = env or {}
    ctx = parallel = unified = None
    for index, arg in enumerate(args):
        value = args[index + 1] if index + 1 < len(args) else None
        if arg in ("-c", "--ctx-size"):
            ctx = number(value, None)
        elif arg in ("-np", "--parallel"):
            parallel = number(value, None)
        elif arg in ("-kvu", "--kv-unified"):
            unified = True
        elif arg in ("-no-kvu", "--no-kv-unified"):
            unified = False
    if ctx is None:
        ctx = number(env.get("LLAMA_ARG_CTX_SIZE"), None)
    if parallel is None:
        parallel = number(env.get("LLAMA_ARG_N_PARALLEL"), None)
    if unified is None:
        flag = str(env.get("LLAMA_ARG_KV_UNIFIED", "")).lower()
        unified = True if flag in ENV_TRUE else False if flag in ENV_FALSE else None
    if unified is None:
        unified = parallel is None or parallel <= 0
    return (ctx if ctx and ctx > 0 else None), unified


def proc_env(pid):
    """The environment of one of our own (or a system) process, else empty."""
    if not trusted(pid):
        return {}
    pairs = (item.partition("=") for item in read(f"/proc/{pid}/environ").split("\0") if item)
    return {key: value for key, _, value in pairs if key.startswith("LLAMA_ARG_")}


# What names a llama-server's model on its command line; one without any is a router.
MODEL_FLAGS = ("-m", "--model")
HF_FLAGS = ("-hf", "-hfr", "--hf-repo")
URL_FLAGS = ("-mu", "--model-url")


def server_argv(pid):
    """A process's arguments as it got them (spaces inside a path kept)."""
    return [arg for arg in read(f"/proc/{pid}/cmdline").split("\0") if arg]


def model_of_argv(argv):
    """The model a llama-server runs, from its arguments (the last one wins), '' if none."""
    name = ""
    for index, arg in enumerate(argv[:-1]):
        value = argv[index + 1]
        if arg in URL_FLAGS:
            # Only the path: a query or fragment (a token) is never shown.
            value = urllib.parse.urlsplit(value).path
        if arg in MODEL_FLAGS or arg in URL_FLAGS:
            name = re.sub(r"\.gguf$", "", os.path.basename(value.rstrip("/")))
        elif arg in HF_FLAGS:
            name = value.split(":")[0].rstrip("/").split("/")[-1]
    return clean(name) if name else ""


def llamacpp_server_models(processes, fetch_models=None, poll_http=True):
    models = []
    if not poll_http:
        for pid, _, _ in processes:
            argv = server_argv(pid)
            name = model_of_argv(argv)
            if name:
                ctx, _ = server_settings(argv[1:], proc_env(pid))
                models.append({"name": name, "state": "loaded", "context": ctx})
        forget_models("llamacpp", {model["name"] for model in models})
        return models
    # A router runs without a model of its own and answers /models itself; a
    # single-model server would count /models as a request and never sleep, so
    # it is not asked (its model comes from its command line below).
    router = not processes or any(not model_of_argv(server_argv(pid)) for pid, _, _ in processes)
    # fetch_models: the cached list from the snapshot (list_json); direct otherwise.
    data = ((fetch_models or (lambda: http_json(PORTS["llamacpp"], "/models")))()) if router else None
    stop = time.monotonic() + FOLLOW_UP_BUDGET
    rows = [row for row in listed(data, "data") if isinstance(row.get("status"), dict)
            and row["status"].get("value") in ("loaded", "loading", "sleeping")]
    for row in rows[:MAX_MODELS]:
        state = row["status"]["value"]
        args = argv_list(row["status"].get("args"))
        pid = server_for(processes, args)
        ctx, unified = server_settings(args[1:], proc_env(pid) if pid else None)
        model = {"name": clean(row.get("id")), "state": state, "context": ctx}
        if state == "loaded" and time.monotonic() < stop:
            # The slots report the context as allocated (llama.cpp rounds -c up).
            raw_id = row.get("id")
            # The id goes back into ?model= only when it is text of a sane length
            # (model_query); any other id gets no follow-up requests.
            usable = model_query(raw_id) is not None
            slots = quiet_slots(model["name"], pid,
                                lambda: llamacpp_slots(raw_id, unified)) if usable else {}
            model.update(slots, context=slots.get("context") or ctx)
        models.append(model)
    forget_models("llamacpp", {model["name"] for model in models} | ({""} if not models else set()))
    if not models:
        for pid, _, _ in processes:
            argv = server_argv(pid)
            name = model_of_argv(argv)
            if name:
                ctx, unified = server_settings(argv[1:], proc_env(pid))
                slots = quiet_slots(name, pid, lambda: llamacpp_slots(unified=unified))
                models.append({"name": name, "state": "loaded", **slots,
                               "context": slots.get("context") or ctx})
    # Only what is loaded now is remembered (model ids come from the port).
    for key in [k for k in _quiet if k not in {model["name"] for model in models}]:
        del _quiet[key]
    for gone in [p for p in _ticks if p not in _looked]:
        del _ticks[gone]
    _looked.clear()
    return models


def server_for(processes, args):
    """The trusted llama-server process running the model the API describes with `args`.

    Router mode starts one child per model; the API only says which one, the
    child's own /proc entry supplies everything that is acted on.
    """
    def model_path(argv):
        for flag in ("-m", "--model"):
            if flag in argv[:-1]:
                return argv[argv.index(flag) + 1]
        return None
    wanted = model_path(args[1:])
    for pid, comm, _ in processes:
        if comm != "llama-server":
            continue
        argv = [arg for arg in read(f"/proc/{pid}/cmdline").split("\0") if arg]
        if argv[1:] == list(args[1:]) or (wanted and model_path(argv[1:]) == wanted):
            return pid
    return None


def ollama_models(fetch=None):
    data = fetch() if fetch else http_json(PORTS["ollama"], "/api/ps")
    return [{"name": clean(str(row.get("name") or "").removesuffix(":latest")), "state": "loaded",
             "context": quantity(row.get("context_length")), "vram": quantity(row.get("size_vram"))}
            for row in listed(data, "models")[:MAX_MODELS]]


def lmstudio_models(processes, fetch=None):
    models = []
    if fetch:
        data = fetch()
    else:
        data = http_json(PORTS["lmstudio"], "/api/v1/models") if port_open(PORTS["lmstudio"]) else None
    loaded = [(row, instance) for row in listed(data, "models") for instance in listed(row, "loaded_instances")]
    for row, instance in loaded[:MAX_MODELS]:
        config = instance.get("config") if isinstance(instance.get("config"), dict) else {}
        models.append({"name": clean(row.get("key")), "state": "loaded", "context": quantity(config.get("context_length"))})
    if not models:
        # The daemon may run without its HTTP server; the engine's cmdline still names the model.
        for _, comm, cmdline in processes:
            name = model_from_cmdline(cmdline) if comm == "llama-server" else ""
            if name:
                models.append({"name": name, "state": "loaded", "context": None})
    return models


def vllm_port(processes):
    """The API port from the `vllm serve` command line (default 8000)."""
    for _, _, cmdline in processes:
        ports = [int(match.group(1)) for match in re.finditer(r"--port[=\s]+(\d{1,5})(?!\d)", cmdline[:65536])]
        ports = [port for port in ports if 1 <= port <= 65535]
        if ports:
            return ports[-1]  # the last --port wins, as in vLLM's own argument parser
    return 8000


MAX_METRIC_LINE = 4096     # longer exposition lines are skipped unread
MAX_METRIC_SAMPLES = 2000  # samples kept per scrape; vLLM and llama.cpp export a few hundred
MAX_METRIC_VALUE = 1e15    # larger samples are not real; sums of 2,000 of them stay finite
LABEL_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\]|\\.)*)"(,?)')


def metric_labels(text):
    """{name: value} of a sample's label set, e.g. 'a="1",b="2"'; None if it is malformed.

    Each label is matched once at the position where the previous one ended (no
    scanning for a later start), so the work is linear in the line's length."""
    labels, pos = {}, 0
    while pos < len(text):
        match = LABEL_RE.match(text, pos)
        if not match or (not match.group(3) and match.end() != len(text)):
            return None
        labels[match.group(1)] = match.group(2)
        pos = match.end()
    return labels


def prometheus(port, path="/metrics", prefix="vllm:"):
    """Prometheus samples from a runtime's metrics endpoint as {name: [(labels, value)]}."""
    body = http_get(port, path)
    if body is None:
        return {}
    text = body.decode("utf-8", "replace")
    samples, count = {}, 0
    for line in text.splitlines():
        if count >= MAX_METRIC_SAMPLES:
            break
        if len(line) > MAX_METRIC_LINE or not line.startswith(prefix):
            continue
        match = re.match(rf"({re.escape(prefix)}[A-Za-z0-9_:]+)(?:\{{([^}}]*)\}})?[ \t]+([^ \t]+)", line)
        if not match:
            continue
        labels = metric_labels(match.group(2) or "")
        if labels is None:
            continue
        try:
            value = float(match.group(3))
        except ValueError:
            continue
        # NaN, +Inf or huge values would break the sums and the JSON output.
        if math.isfinite(value) and abs(value) <= MAX_METRIC_VALUE:
            samples.setdefault(match.group(1), []).append((labels, value))
            count += 1
    return samples


def vllm_models(processes, fetch_models=None):
    """Model, KV-cache fill and activity of a vLLM server.

    vLLM keeps one KV-cache pool for all requests (num_gpu_blocks x block_size
    tokens), reserved at start-up; kv_cache_usage_perc (gpu_cache_usage_perc
    before v0.10) is how full that pool is, which is what "Context buffer" shows.
    """
    port = PORTS["vllm"]
    data = fetch_models() if fetch_models else http_json(port, "/v1/models")
    metrics = prometheus(port)
    # One pool per engine (data parallel): match usage and size by the engine label.
    pools = {}
    for labels, _ in metrics.get("vllm:cache_config_info", []):
        size = min(MAX_QUANTITY, max(0, number(labels.get("num_gpu_blocks"))) * max(0, number(labels.get("block_size"))))
        if size:
            pools[labels.get("engine", "")] = size
    capacity, usage_samples = min(MAX_QUANTITY, sum(pools.values())), metrics.get("vllm:kv_cache_usage_perc") or metrics.get("vllm:gpu_cache_usage_perc") or []
    used = None
    for labels, value in usage_samples:
        pool = pools.get(labels.get("engine", "")) or (next(iter(pools.values())) if len(pools) == 1 else 0)
        used = (used or 0) + min(1.0, max(0.0, value)) * pool
    running = sum(value for _, value in metrics.get("vllm:num_requests_running", []))
    generated = sum(value for _, value in metrics.get("vllm:generation_tokens_total", []))
    state, now = speed_state(("vllm", port)), time.monotonic()
    previous, state["now"] = state["counters"], None
    if previous and generated >= previous[0] and running > 0:
        state["now"] = (generated - previous[0]) / max(0.001, now - previous[1])
        speed_add(state, generated - previous[0], now - previous[1])
    elif previous and generated < previous[0]:  # server restarted
        state.update(rates=[], tokens=0.0, seconds=0.0)
    if metrics:
        state["counters"] = (generated, now)
    models = []
    for row in [row for row in listed(data, "data") if not row.get("parent")][:MAX_MODELS]:  # skip LoRA adapters
        model = {"name": clean(row.get("id")), "state": "loaded", "context": quantity(row.get("max_model_len")),
                 "generating": running > 0, "speed": speed_report(state)}
        if capacity and used is not None:
            model.update(context=capacity, context_used=min(capacity, round(used)))
        models.append(model)
    return models


def strata_port(processes):
    """The API port from Strata's serve.server command line (default 8080)."""
    def find(procs):
        for _, _, cmdline in procs:
            ports = [int(match.group(1)) for match in re.finditer(r"--port[=\s]+(\d{1,5})(?!\d)", cmdline[:65536])]
            ports = [port for port in ports if 1 <= port <= 65535]
            if ports:
                return ports[-1]
        return None
    servers = [p for p in processes if "serve.server" in p[2] or "serve/server.py" in p[2]]
    if servers:
        return find(servers) or 8080
    return find(processes) or 8080


def strata_model_from_cmdline(processes):
    """Fallback model name from Strata's command line (pure string, no file I/O).

    Only returned when a Strata engine process is running so a bare server with
    no loaded model does not falsely claim one when Runtime API polling is off.
    """
    engines = [(pid, comm, cmdline) for pid, comm, cmdline in processes
               if comm == "strata" or comm.startswith("strata-")]
    if not engines:
        return ""
    for _, _, cmdline in processes:
        match = re.search(r"--config[=\s]+(\S+)", cmdline[:65536])
        if match:
            base = os.path.basename(match.group(1))
            name = re.sub(r"\.json$", "", re.sub(r"^strata-", "", base))
            cleaned = clean(name)
            if cleaned:
                return cleaned
    # Only scan engine processes for -m/--model so Python's `-m serve.server` is never mistaken for a model.
    for _, _, cmdline in engines:
        name = model_from_cmdline(cmdline[:65536])
        if name:
            return name
    return ""


def _strata_slots(port):
    """Context fill and activity from Strata's llama.cpp-compatible /slots endpoint."""
    raw = http_json(port, "/slots")
    slots = [slot for slot in raw[:64] if isinstance(slot, dict)] if isinstance(raw, list) else []
    if not slots:
        return {}
    used = max((quantity(slot.get("n_prompt_tokens")) or 0) for slot in slots)
    sizes = [quantity(slot.get("n_ctx")) or 0 for slot in slots]
    size = max(sizes) or None
    generating = any(bool(slot.get("is_processing")) for slot in slots)
    out = {"context_used": min(MAX_QUANTITY, used), "generating": generating}
    if size:
        out["context"] = min(MAX_QUANTITY, size)
    return out


def _strata_recent_speeds(state, recent):
    """Accumulate finished-request decode speeds from /v1/telemetry recent[], deduplicated."""
    if not isinstance(recent, list):
        return
    seen = state.setdefault("seen", [])
    rows = [row for row in recent[:50] if isinstance(row, dict)]
    for row in reversed(rows):
        out_toks = quantity(row.get("output_tokens"))
        dec_ms = finite(row.get("decode_ms"))
        if not out_toks or dec_ms is None or not 0.001 <= dec_ms <= 86_400_000:
            continue
        rid = clean(row.get("id"), 64)
        rtime = finite(row.get("time"))
        dedupe = ("id", rid) if rid else ("row", rtime, out_toks, round(dec_ms, 3))
        if dedupe in seen:
            continue
        seen.append(dedupe)
        if len(seen) > 128:
            del seen[:-128]
        speed_add(state, out_toks, dec_ms / 1000.0)


def strata_models(processes, fetch_models=None, poll_http=True):
    """Model, context usage and generation speed of a Strata server.

    Prefers the read-only /v1/telemetry v1 endpoint, reading /slots in solo mode
    (when work.slots is empty) for context usage and busy state. Falls back to
    cached /v1/models + /slots for older Strata servers, and to the engine
    command line when Runtime API polling is disabled.
    """
    port = PORTS["strata"]
    if not poll_http or (processes and not _has_strata_server(processes)):
        name = strata_model_from_cmdline(processes)
        models = [{"name": name, "state": "loaded", "context": None}] if name else []
        forget_models("strata", {m["name"] for m in models})
        return models
    tel = http_json(port, "/v1/telemetry")
    if isinstance(tel, dict) and isinstance(tel.get("model"), dict):
        model_info = tel["model"]
        name = clean(model_info.get("id"))
        loaded = model_info.get("loaded")
        state_name = "sleeping" if loaded is False else "loaded"
        context = quantity(model_info.get("context"))
        work = tel.get("work") if isinstance(tel.get("work"), dict) else {}
        rates = tel.get("rates") if isinstance(tel.get("rates"), dict) else {}
        inst = tel.get("instance") if isinstance(tel.get("instance"), dict) else {}
        instance_key = (clean(inst.get("id"), 64), finite(inst.get("boot_time")))
        ans_rate = finite(rates.get("answer_tok_s"))
        context_used = None
        generating = False
        if loaded is not False:
            raw_slots = [slot for slot in (work.get("slots") if isinstance(work.get("slots"), list) else [])[:64]
                         if isinstance(slot, dict)]
            if raw_slots:
                active_tokens, idle_tokens = [], []
                for slot in raw_slots:
                    if slot.get("state") in ("reading", "decoding"):
                        active_tokens.append((quantity(slot.get("prompt_tokens")) or 0)
                                             + (quantity(slot.get("generated")) or 0))
                    else:
                        idle_tokens.append(quantity(slot.get("held_tokens")) or 0)
                if active_tokens:
                    generating = True
                    context_used = max(active_tokens)
                elif idle_tokens:
                    context_used = max(idle_tokens)
            else:
                slot_info = _strata_slots(port)
                if slot_info:
                    context_used = slot_info.get("context_used")
                    context = context or slot_info.get("context")
                    generating = bool(slot_info.get("generating"))
            if (quantity(work.get("active")) or 0) > 0 or (ans_rate is not None and 0 < ans_rate <= 1e6):
                generating = True
            # With --batch N, a single request takes Strata's solo path while all batch slots stay idle/0;
            # read the active request (plus counter delta) or the most recent completed request instead.
            if not context_used:
                raw_reqs = [row for row in (work.get("requests") if isinstance(work.get("requests"), list) else [])[:50]
                            if isinstance(row, dict)]
                if raw_reqs:
                    totals = tel.get("totals") if isinstance(tel.get("totals"), dict) else {}
                    totals_out = quantity(totals.get("output_tokens"))
                    counter_val = quantity(rates.get("output_tokens_server_counter"))
                    in_flight = (counter_val - totals_out) if (
                        counter_val is not None and totals_out is not None
                        and counter_val >= totals_out and len(raw_reqs) == 1
                    ) else 0
                    req_max = max(
                        ((quantity(row.get("prompt_tokens")) or 0)
                         + (quantity(row.get("generated")) if quantity(row.get("generated")) is not None else in_flight)
                         for row in raw_reqs),
                        default=0,
                    )
                    if req_max > 0:
                        context_used = req_max
                        generating = True
                elif isinstance(tel.get("recent"), list) and tel["recent"] and isinstance(tel["recent"][0], dict):
                    last_req = tel["recent"][0]
                    last_used = (quantity(last_req.get("prompt_tokens")) or 0) + (quantity(last_req.get("output_tokens")) or 0)
                    if last_used > 0:
                        context_used = last_used
            if context_used is not None:
                context_used = min(context, context_used) if context else min(MAX_QUANTITY, context_used)

        speed_key = name or str(port)
        state = speed_state(("strata", speed_key))
        prev_inst = state.get("instance")
        now_t = time.monotonic()
        counter = quantity(rates.get("output_tokens_server_counter"))
        previous = state["counters"]
        inst_changed = instance_key != ("", None) and prev_inst is not None and prev_inst != instance_key
        counter_reset = previous is not None and counter is not None and counter < previous[0]
        if inst_changed or counter_reset:
            state.update(rates=[], tokens=0.0, seconds=0.0, counters=None, seen=[], server_avg=None)
            previous = None
        if instance_key != ("", None):
            state["instance"] = instance_key

        _strata_recent_speeds(state, tel.get("recent"))

        state["now"] = None
        if generating:
            if ans_rate is not None and 0 < ans_rate <= 1e6:
                state["now"] = ans_rate
            elif previous and counter is not None and counter > previous[0] and now_t > previous[1]:
                derived = (counter - previous[0]) / max(0.001, now_t - previous[1])
                if 0 < derived <= 1e6:
                    state["now"] = derived
        if counter is not None:
            state["counters"] = (counter, now_t)

        model = {"name": name, "state": state_name, "context": context,
                 "generating": generating, "speed": speed_report(state)}
        if context_used is not None and state_name != "sleeping":
            model["context_used"] = context_used
        models = [model] if name or state_name == "loaded" else []
        forget_models("strata", {speed_key} if models else set())
        return models

    # Legacy fallback (older Strata without /v1/telemetry, auth-protected telemetry, or Runtime API off).
    data = fetch_models() if fetch_models else http_json(port, "/v1/models")
    models = []
    for row in listed(data, "data"):
        if row.get("alias_of"):
            continue
        arch = row.get("architecture") if isinstance(row.get("architecture"), dict) else {}
        out_mods = arch.get("output_modalities")
        if isinstance(out_mods, list) and "image" in out_mods and "text" not in out_mods:
            continue
        status = row.get("status") if isinstance(row.get("status"), dict) else {}
        status_val = status.get("value")
        state_name = "sleeping" if status_val == "unloaded" else "loaded"
        limit = row.get("limit") if isinstance(row.get("limit"), dict) else {}
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        context = quantity(limit.get("context")) or quantity(meta.get("n_ctx"))
        models.append({"name": clean(row.get("id")), "state": state_name, "context": context})
        if len(models) >= MAX_MODELS:
            break
    if any(model["state"] == "loaded" for model in models):
        slot_info = _strata_slots(port)
        if slot_info:
            for model in models:
                if model["state"] == "loaded":
                    ctx = model.get("context") or slot_info.get("context")
                    used = slot_info.get("context_used")
                    model.update(context=ctx, generating=bool(slot_info.get("generating")))
                    if used is not None:
                        model["context_used"] = min(ctx, used) if ctx else used
                    break
    if not models:
        name = strata_model_from_cmdline(processes)
        if name:
            models.append({"name": name, "state": "loaded", "context": None})
    forget_models("strata", {m["name"] for m in models})
    return models


UNIT_DIRS = ("~/.config/systemd/user", "/etc/systemd/user", "/usr/lib/systemd/user",
             "/etc/systemd/system", "/usr/lib/systemd/system")
INSTALL_HINTS = {
    "llamacpp": {"commands": ("llama-server",), "units": ("llama-server.service",)},
    "ollama": {"commands": ("ollama",), "units": ("ollama.service",)},
    "lmstudio": {"commands": ("lms", "lm-studio"), "paths": ("~/.lmstudio",)},
    "vllm": {"commands": ("vllm",), "units": ("vllm.service",), "module": "vllm"},
    # Never check "strata" on PATH: /usr/bin/strata can be an unrelated file manager.
    "strata": {
        "units": ("strata.service",),
        "paths": ("~/.local/share/strata/terminal", "~/.local/share/strata/components",
                  "~/.local/share/strata/install", "~/.strata"),
        "xdg_data_paths": ("strata/terminal", "strata/components", "strata/install"),
    },
}
_installed = {"next": None, "found": {}}


def installed_runtimes(every=60.0):
    """Which runtimes exist on this machine, refreshed every `every` seconds.

    Lets the panel leave out runtimes that are not installed. A runtime counts as
    installed when its command is on PATH, a systemd unit for it exists, its data
    folder exists, or (vLLM) the Python package is importable.
    """
    now = time.monotonic()
    if _installed["next"] is not None and now < _installed["next"]:
        return _installed["found"]
    _installed["next"] = now + every
    xdg_data = os.environ.get("XDG_DATA_HOME", "")
    found = {}
    for runtime, hints in INSTALL_HINTS.items():
        hit = any(shutil.which(command) for command in hints.get("commands", ()))
        hit = hit or any(os.path.exists(os.path.expanduser(f"{folder}/{unit}"))
                         for unit in hints.get("units", ()) for folder in UNIT_DIRS)
        hit = hit or any(os.path.exists(os.path.expanduser(path)) for path in hints.get("paths", ()))
        if not hit and xdg_data.startswith("/"):
            hit = any(os.path.exists(os.path.join(xdg_data, rel)) for rel in hints.get("xdg_data_paths", ()))
        if not hit and hints.get("module"):
            try:
                hit = importlib.util.find_spec(hints["module"]) is not None
            except (ImportError, ValueError):
                hit = False
        found[runtime] = hit
    _installed["found"] = found
    return found


_other_cache = {"next": None, "apps": []}


def other_gpu_apps(llm_pids, every=10.0, nvml_procs=None):
    """Non-LLM programs holding VRAM (desktop, browser, ...), refreshed every `every` seconds."""
    now = time.monotonic()
    if _other_cache["next"] is not None and now < _other_cache["next"]:
        return _other_cache["apps"]
    _other_cache["next"] = now + every
    usage = {}
    if nvml_procs is not None:
        for pid, resident in nvml_procs.items():
            if pid in llm_pids or resident < 16 * 2**20 or not trusted(pid):
                continue
            name = clean(read(f"/proc/{pid}/comm"), 40) or pid
            usage[name] = usage.get(name, 0) + resident
    else:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit() or entry.name in llm_pids or not trusted(entry.name):
                continue
            resident, _ = proc_vram(entry.name)
            if resident >= 16 * 2**20:
                name = clean(read(f"/proc/{entry.name}/comm"), 40) or entry.name
                usage[name] = usage.get(name, 0) + resident
    _other_cache["apps"] = [{"name": name, "vram": vram} for name, vram in sorted(usage.items(), key=lambda item: -item[1])[:5]]
    return _other_cache["apps"]


def primary(runtime):
    model = next((model for model in runtime["models"] if model["state"] != "sleeping"), {})
    keys = ("context", "context_used", "output_used", "output_limit", "generating", "speed")
    return {"runtime": runtime["name"], "model": model.get("name", ""), **{key: model.get(key) for key in keys}}


def snapshot():
    global _last_time
    now = time.monotonic()
    elapsed = (now - _last_time) if _last_time else None
    _last_time = now
    take_refresh()
    groups = process_table()
    # Back to the default once vLLM or Strata has stopped, so its old port is not traced.
    PORTS["vllm"] = vllm_port(groups["vllm"]) if groups.get("vllm") else 8000
    PORTS["strata"] = strata_port(groups["strata"]) if groups.get("strata") else 8080
    clients = clients_by_port(groups) if groups else {}
    for label in tool_clients(groups.get("llamacpp", [])):
        if label not in clients.setdefault("llamacpp", []):
            clients["llamacpp"].append(label)
    runtimes, seen = [], set()
    installed = installed_runtimes()
    nvml_procs = NVML_GPU.process_vram() if NVML_GPU is not None else None
    for runtime in RUNTIMES:
        processes = groups.get(runtime, [])
        ticks = cpu = 0.0
        pss = vram = requested = 0
        for pid, _, _ in processes:
            seen.add(pid)
            current = proc_ticks(pid)
            if elapsed and pid in _last_ticks:
                ticks += max(0, current - _last_ticks[pid])
            _last_ticks[pid] = current
            pss += proc_pss(pid)
            if NVML_GPU is not None:
                resident = wanted = (nvml_procs or {}).get(pid, 0)
            else:
                resident, wanted = proc_vram(pid)
            vram += resident
            requested += wanted
        if elapsed:
            cpu = round(100.0 * ticks / TICKS / elapsed / CPUS, 1)
        pids = tuple(sorted(pid for pid, _, _ in processes))
        if processes and pids != _seen_pids.get(runtime):
            port_answered(PORTS[runtime])  # (re)started: ask the port right away
        _seen_pids[runtime] = pids
        port = PORTS[runtime]

        def cached(path, probe=False, runtime=runtime, port=port, pids=pids, vram=vram):
            return lambda: list_json(runtime, port, path, pids, vram, probe)
        try:
            if not processes:
                models = []
            elif runtime == "llamacpp":
                poll_llama = True
                if "strata" in groups and port == PORTS["strata"] and _has_strata_server(groups["strata"]):
                    strata_owns = _port_listened_by(port, {pid for pid, _, _ in groups["strata"]})
                    llama_owns = _port_listened_by(port, {pid for pid, _, _ in processes})
                    poll_llama = llama_owns and not strata_owns
                models = llamacpp_models(processes, cached("/models"), poll_http=poll_llama)
            elif runtime == "ollama":
                models = ollama_models(cached("/api/ps"))
            elif runtime == "vllm":
                models = vllm_models(processes, cached("/v1/models"))
            elif runtime == "strata":
                poll_strata = True
                if "llamacpp" in groups and port == PORTS["llamacpp"]:
                    llama_owns = _port_listened_by(port, {pid for pid, _, _ in groups["llamacpp"]})
                    strata_owns = _port_listened_by(port, {pid for pid, _, _ in processes})
                    poll_strata = strata_owns and not llama_owns
                models = strata_models(processes, cached("/v1/models"), poll_http=poll_strata)
            else:
                models = lmstudio_models(processes, cached("/api/v1/models", probe=True))
        except Exception:  # a reply of an unexpected shape: no model details this time
            models = []
        runtimes.append({"id": runtime, "name": NAMES[runtime], "running": bool(processes),
                         "installed": bool(processes) or installed.get(runtime, True),
                         "processes": len(processes), "cpu": cpu if elapsed else None,
                         "memory": pss, "vram": vram, "models": models,
                         # Asked for VRAM but evicted to system RAM: the GPU is overcommitted.
                         "spilled": max(0, requested - vram),
                         "clients": clients.get(runtime, [])})
    for pid in list(_last_ticks):
        if pid not in seen:
            del _last_ticks[pid]
    forget_lists({runtime["id"] for runtime in runtimes if runtime["running"]}, PORTS)
    gpu = gpu_stats()
    other_apps = other_gpu_apps(seen, nvml_procs=(nvml_procs or {})) if NVML_GPU is not None else other_gpu_apps(seen)
    # "sleeping" (llama.cpp router idle-unload) keeps the model listed but frees the GPU.
    loaded = [runtime for runtime in runtimes
              if any(model["state"] in ("loaded", "loading") for model in runtime["models"]) or runtime["vram"] > 512 * 2**20]
    llm_vram = sum(runtime["vram"] for runtime in runtimes)
    if gpu and gpu.get("vram_used"):
        llm_vram = min(llm_vram, gpu["vram_used"])  # never claim more than the GPU reports
    return {
        "time": int(time.time()),
        "gpu": gpu,
        "system": system_stats(),
        "runtimes": runtimes,
        "active": bool(loaded),
        "llm_vram": llm_vram,
        "llm_spilled": sum(runtime["spilled"] for runtime in runtimes),
        # Everything else on the GPU: desktop compositor, shell, browser, driver.
        "other_vram": max(0, (gpu or {}).get("vram_used", 0) - llm_vram),
        "other_apps": other_apps,
        # Generating: a model is resident and the GPU is working.
        "busy": bool(loaded) and bool(gpu and (gpu.get("busy") or 0) >= 20),
        "primary": next((primary(runtime) for runtime in sorted(loaded, key=lambda r: -r["vram"])), None),
    }


def _finite_tree(value, depth=0):
    """A copy of a snapshot with NaN and infinities replaced by None."""
    if depth > 32:
        raise ValueError("snapshot nested too deeply")
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite_tree(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_tree(item, depth + 1) for item in value]
    return value


def encode(data):
    """One JSON line the bar's JSON.parse accepts (never NaN or Infinity), or an
    error line when the snapshot cannot be written."""
    try:
        return json.dumps(_finite_tree(data), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        return json.dumps({"error": f"snapshot not written: {type(exc).__name__}"})


# The bar steers the collector through stdin, one short line each:
#   "interval <seconds>"       the time between snapshots (1..300 s; the panel's
#                              Refresh interval, or 2 s while the panel is open)
#   "list-interval <seconds>"  the time between cached model-list requests
#                              (5..3600 s), or 0 to disable all runtime HTTP API
#                              requests and port probes
#   "refresh"                  fresh figures now: cached model lists and port
#                              backoff are dropped and a snapshot follows at once
#                              (at most every REFRESH_GAP seconds; the panel sends
#                              it on opening)
# Anything else is ignored. Lines are short; a longer one is dropped unread.
COMMAND_LIMIT = 64
REFRESH_GAP = 5.0


class Commands:
    """Lines from stdin, read without blocking the snapshots; at end of input
    (no stdin, the bar closed it) the collector just keeps its interval."""

    def __init__(self, fd):
        self.fd, self.pending, self.skipping = fd, b"", False

    def lines(self):
        """Complete lines read now; None once the input has ended."""
        if self.fd is None:
            return None
        chunk, ended = b"", False
        for _ in range(16):  # what is waiting now, at most 16 KiB per look
            try:
                part = os.read(self.fd, 1024)
            except BlockingIOError:
                break
            except OSError:
                part = b""
            if not part:
                ended = True
                break
            chunk += part
        if ended and not chunk:
            self.fd = None
            return None
        *complete, rest = (self.pending + chunk).split(b"\n")
        found = []
        for item in complete:
            if self.skipping:  # the end of a line that was too long
                self.skipping = False
                continue
            if len(item) <= COMMAND_LIMIT:
                found.append(item.decode("ascii", "replace").strip())
        if len(rest) > COMMAND_LIMIT:
            rest, self.skipping = b"", True
        self.pending = rest
        if ended:
            self.fd = None
        return found


def apply_command(line, now=None):
    """Act on one command line; True when a snapshot should follow at once."""
    global INTERVAL, LIST_EVERY
    now = time.monotonic() if now is None else now
    words = line.split()
    if len(words) == 2 and words[0] == "interval":
        INTERVAL = parse_interval(words[1], INTERVAL)
        return False
    if len(words) == 2 and words[0] == "list-interval":
        previous = LIST_EVERY
        LIST_EVERY = parse_list_interval(words[1], LIST_EVERY)
        if LIST_EVERY != previous:
            if LIST_EVERY <= 0 or previous <= 0:
                _lists.clear()
                _down.clear()
            else:
                for entry in _lists.values():
                    entry["next"] = min(entry["next"], now + LIST_EVERY)
        return False
    if words == ["refresh"]:
        last = _refresh["last"]
        if last is not None and now - last < REFRESH_GAP:
            return False
        _refresh.update(due=True, last=now)
        return True
    return False


def wait_until_next(commands, last):
    """Sleep until `last` + INTERVAL, earlier when a command asks for a snapshot;
    a new interval counts from `last`, so a shorter one may end the wait at once."""
    while True:
        remaining = last + INTERVAL - time.monotonic()
        if commands is None or commands.fd is None:
            if remaining <= 0:
                return
            time.sleep(remaining)
            continue
        # Look at stdin even when the snapshot took the whole interval, so a new
        # interval or a refresh written meanwhile is not left for one more snapshot.
        try:
            ready, _, _ = select.select([commands.fd], [], [], max(0.0, remaining))
        except (OSError, ValueError):
            commands.fd = None
            continue
        if ready:
            refresh = False
            for line in commands.lines() or ():  # every line counts, also after a refresh
                refresh = apply_command(line) or refresh
            if refresh:
                return
        if remaining <= 0 and (not ready or last + INTERVAL - time.monotonic() <= 0):
            return


def main(argv=None):
    global INTERVAL, LIST_EVERY
    argv = sys.argv[1:] if argv is None else argv
    once = "--once" in argv
    if "--interval" in argv[:-1]:
        INTERVAL = parse_interval(argv[argv.index("--interval") + 1], INTERVAL)
    if "--list-interval" in argv[:-1]:
        LIST_EVERY = parse_list_interval(argv[argv.index("--list-interval") + 1], LIST_EVERY)
    commands = None
    if not once:
        try:
            fd = sys.stdin.fileno()
            if not os.isatty(fd):  # the bar's pipe; a terminal is left as it is
                os.set_blocking(fd, False)
                commands = Commands(fd)
        except (AttributeError, OSError, ValueError):  # no usable stdin: fixed interval
            commands = None
    try:
        snapshot()  # prime CPU counters
    except Exception:  # the next snapshots report the problem
        pass
    time.sleep(0.5 if once else min(INTERVAL, 1))
    while True:
        last = time.monotonic()
        try:
            print(encode(snapshot()), flush=True)
        except BrokenPipeError:
            return 0
        except Exception as exc:  # keep streaming; the bar shows stale data otherwise
            try:
                print(encode({"error": str(exc)[:200]}), flush=True)
            except BrokenPipeError:
                return 0
        if once:
            return 0
        wait_until_next(commands, last)


if __name__ == "__main__":
    sys.exit(main())
