"""NVIDIA NVML (libnvidia-ml.so.1) GPU detection, stats and per-process VRAM tests."""
import ctypes
import importlib.util
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "llm-monitor.py")
spec = importlib.util.spec_from_file_location("llm_monitor_nvml", SCRIPT)
mon = importlib.util.module_from_spec(spec)
sys.modules["llm_monitor_nvml"] = mon
spec.loader.exec_module(mon)


def _deref(ptr):
    """Unwrap a ctypes.byref() argument (CArgObject) to its underlying ctypes object."""
    return ptr._obj


class FakeNvmlLib:
    """Minimal in-memory fake for libnvidia-ml.so.1."""

    def __init__(self, devices, init_ret=0, grow_once=False):
        self.devices = devices
        self.init_ret = init_ret
        self.grow_once = grow_once
        self.shutdown_calls = 0
        self._compute_calls = 0

    def nvmlInit_v2(self):
        return self.init_ret

    def nvmlShutdown(self):
        self.shutdown_calls += 1
        return mon.NVML_SUCCESS

    def nvmlDeviceGetCount_v2(self, count_ptr):
        _deref(count_ptr).value = len(self.devices)
        return mon.NVML_SUCCESS

    def nvmlDeviceGetHandleByIndex_v2(self, index, handle_ptr):
        if index < 0 or index >= len(self.devices):
            return 3  # NVML_ERROR_INVALID_ARGUMENT
        _deref(handle_ptr).value = index + 100
        return mon.NVML_SUCCESS

    def _dev(self, handle):
        idx = (handle.value if isinstance(handle, ctypes.c_void_p) else int(handle)) - 100
        return self.devices[idx]

    def nvmlDeviceGetMemoryInfo(self, handle, mem_ptr):
        dev = self._dev(handle)
        mem = _deref(mem_ptr)
        mem.total = dev["total"]
        mem.used = dev["used"]
        mem.free = max(0, dev["total"] - dev["used"])
        return mon.NVML_SUCCESS

    def nvmlDeviceGetUtilizationRates(self, handle, util_ptr):
        dev = self._dev(handle)
        if "gpu" not in dev:
            return 3
        util = _deref(util_ptr)
        util.gpu = dev["gpu"]
        util.memory = dev.get("mem_util", 0)
        return mon.NVML_SUCCESS

    def nvmlDeviceGetTemperature(self, handle, sensor, temp_ptr):
        if sensor != mon.NVML_TEMPERATURE_GPU:
            return 3
        dev = self._dev(handle)
        if "temp" not in dev:
            return 3
        _deref(temp_ptr).value = dev["temp"]
        return mon.NVML_SUCCESS

    def nvmlDeviceGetPowerUsage(self, handle, mw_ptr):
        dev = self._dev(handle)
        if "power_mw" not in dev:
            return 3
        _deref(mw_ptr).value = dev["power_mw"]
        return mon.NVML_SUCCESS

    def nvmlDeviceGetPciInfo_v3(self, handle, pci_ptr):
        dev = self._dev(handle)
        pci = _deref(pci_ptr)
        pci.busId = dev.get("bus_id", b"")
        pci.busIdLegacy = dev.get("bus_id_legacy", b"")
        return mon.NVML_SUCCESS

    def _fill_procs(self, rows, count_ptr, buf):
        count = _deref(count_ptr)
        if buf is None or count.value < len(rows):
            count.value = len(rows)
            return mon.NVML_ERROR_INSUFFICIENT_SIZE if rows else mon.NVML_SUCCESS
        for i, (pid, mem) in enumerate(rows):
            buf[i].pid = pid
            buf[i].usedGpuMemory = mem
            buf[i].gpuInstanceId = 0xFFFFFFFF
            buf[i].computeInstanceId = 0xFFFFFFFF
        count.value = len(rows)
        return mon.NVML_SUCCESS

    def nvmlDeviceGetComputeRunningProcesses_v3(self, handle, count_ptr, buf):
        self._compute_calls += 1
        rows = list(self._dev(handle).get("compute", []))
        if self.grow_once and buf is not None and self._compute_calls == 2:
            rows.append((9999, 64 * 2**20))
            _deref(count_ptr).value = len(rows)
            return mon.NVML_ERROR_INSUFFICIENT_SIZE
        if self.grow_once and buf is not None and self._compute_calls >= 3:
            rows.append((9999, 64 * 2**20))
        return self._fill_procs(rows, count_ptr, buf)

    def nvmlDeviceGetGraphicsRunningProcesses_v3(self, handle, count_ptr, buf):
        rows = list(self._dev(handle).get("graphics", []))
        return self._fill_procs(rows, count_ptr, buf)


class NvmlStructLayoutTest(unittest.TestCase):
    def test_abi_struct_sizes(self):
        self.assertEqual(ctypes.sizeof(mon._NvmlMemory), 24)
        self.assertEqual(ctypes.sizeof(mon._NvmlUtilization), 8)
        self.assertEqual(ctypes.sizeof(mon._NvmlPciInfo), 68)
        self.assertEqual(ctypes.sizeof(mon._NvmlProcessInfo), 24)


class NvmlSelectionTest(unittest.TestCase):
    def test_missing_library_returns_none(self):
        def missing(_name):
            raise OSError("libnvidia-ml.so.1: cannot open shared object file")
        self.assertIsNone(mon._open_nvml(loader=missing))

    def test_picks_largest_nvidia_device(self):
        fake = FakeNvmlLib([
            {"total": 8 * 2**30, "used": 1 * 2**30, "bus_id": b"00000000:02:00.0"},
            {"total": 24 * 2**30, "used": 10 * 2**30, "gpu": 73, "temp": 64, "power_mw": 285400,
             "bus_id": b"00000000:01:00.0"},
        ])
        opened = mon._open_nvml(loader=lambda _name: fake)
        self.assertIsNotNone(opened)
        total, gpu = opened
        self.assertEqual(total, 24 * 2**30)
        stats = gpu.stats()
        self.assertEqual(stats, {
            "vram_used": 10 * 2**30,
            "vram_total": 24 * 2**30,
            "busy": 73.0,
            "temp": 64.0,
            "power": 285.4,
            "slot": "0000:01:00.0",
        })
        gpu.close()
        gpu.close()  # idempotent
        self.assertEqual(fake.shutdown_calls, 1)

    def test_zero_devices_shuts_down_nvml(self):
        fake = FakeNvmlLib([])
        self.assertIsNone(mon._open_nvml(loader=lambda _name: fake))
        self.assertEqual(fake.shutdown_calls, 1)

    def test_hybrid_amd_igpu_and_nvidia_dgpu_picks_nvidia(self):
        fake = FakeNvmlLib([{"total": 16 * 2**30, "used": 0}])
        gpu_dir, nvml_gpu = mon.select_gpu(
            amd_probe=lambda: (512 * 2**20, "/sys/class/drm/card1/device"),
            nvml_probe=lambda: mon._open_nvml(loader=lambda _name: fake),
        )
        self.assertIsNone(gpu_dir)
        self.assertIsNotNone(nvml_gpu)
        nvml_gpu.close()

    def test_larger_amd_dgpu_wins_and_closes_nvml(self):
        fake = FakeNvmlLib([{"total": 8 * 2**30, "used": 0}])
        gpu_dir, nvml_gpu = mon.select_gpu(
            amd_probe=lambda: (24 * 2**30, "/sys/class/drm/card0/device"),
            nvml_probe=lambda: mon._open_nvml(loader=lambda _name: fake),
        )
        self.assertEqual(gpu_dir, "/sys/class/drm/card0/device")
        self.assertIsNone(nvml_gpu)
        self.assertEqual(fake.shutdown_calls, 1)


class NvmlProcessAndSnapshotTest(unittest.TestCase):
    def test_compute_and_graphics_deduplicated_and_sentinel_filtered(self):
        fake = FakeNvmlLib([{
            "total": 24 * 2**30,
            "used": 12 * 2**30,
            "compute": [
                (1001, 10 * 2**30),
                (1002, mon.NVML_VALUE_NOT_AVAILABLE),
            ],
            "graphics": [
                (1001, 10 * 2**30),  # C+G process: must not double-count
                (1002, 256 * 2**20),  # valid reading wins over NOT_AVAILABLE
                (2001, 300 * 2**20),
            ],
        }])
        _, gpu = mon._open_nvml(loader=lambda _name: fake)
        try:
            procs = gpu.process_vram()
            self.assertEqual(procs, {
                "1001": 10 * 2**30,
                "1002": 256 * 2**20,
                "2001": 300 * 2**20,
            })
        finally:
            gpu.close()

    def test_retries_when_process_list_grows(self):
        fake = FakeNvmlLib([{
            "total": 24 * 2**30,
            "used": 2 * 2**30,
            "compute": [(1001, 1 * 2**30)],
        }], grow_once=True)
        _, gpu = mon._open_nvml(loader=lambda _name: fake)
        try:
            procs = gpu.process_vram()
            self.assertEqual(procs, {"1001": 1 * 2**30, "9999": 64 * 2**20})
        finally:
            gpu.close()

    def test_huge_process_count_is_bounded(self):
        class HugeCountLib(FakeNvmlLib):
            def nvmlDeviceGetComputeRunningProcesses_v3(self, handle, count_ptr, buf):
                if buf is None:
                    _deref(count_ptr).value = 10_000_000
                    return mon.NVML_ERROR_INSUFFICIENT_SIZE
                self.seen_cap = _deref(count_ptr).value
                _deref(count_ptr).value = 0
                return mon.NVML_SUCCESS

        fake = HugeCountLib([{"total": 24 * 2**30, "used": 0}])
        _, gpu = mon._open_nvml(loader=lambda _name: fake)
        try:
            self.assertEqual(gpu.process_vram(), {})
            self.assertEqual(fake.seen_cap, mon.NVML_MAX_PROCESSES)
        finally:
            gpu.close()

    def test_snapshot_and_other_apps_use_nvml_and_respect_trust(self):
        fake = FakeNvmlLib([{
            "total": 24 * 2**30,
            "used": 14 * 2**30,
            "gpu": 82,
            "temp": 68,
            "power_mw": 310000,
            "bus_id": b"00000000:01:00.0",
            "compute": [(4242, 12 * 2**30)],
            "graphics": [
                (5001, 512 * 2**20),  # trusted desktop app
                (5002, 900 * 2**20),  # untrusted other user's app -> must be excluded
            ],
        }])
        _, gpu = mon._open_nvml(loader=lambda _name: fake)
        orig_cache = dict(mon._other_cache)
        try:
            if "next" in mon._other_cache:
                mon._other_cache["next"] = None
            if "tick" in mon._other_cache:
                mon._other_cache["tick"] = 0
            with mock.patch.object(mon, "NVML_GPU", gpu), \
                 mock.patch.object(mon, "GPU_DIR", None), \
                 mock.patch.object(mon, "process_table", return_value={"llamacpp": [("4242", "llama-server", "llama-server -m /m/qwen.gguf")]}), \
                 mock.patch.object(mon, "clients_by_port", return_value={}), \
                 mock.patch.object(mon, "tool_clients", return_value=[]), \
                 mock.patch.object(mon, "installed_runtimes", return_value={"llamacpp": True}), \
                 mock.patch.object(mon, "llamacpp_models", return_value=[{"name": "qwen", "state": "loaded"}]), \
                 mock.patch.object(mon, "proc_ticks", return_value=10), \
                 mock.patch.object(mon, "proc_pss", return_value=500 * 2**20), \
                 mock.patch.object(mon, "trusted", side_effect=lambda pid: pid != "5002"), \
                 mock.patch.object(mon, "read", side_effect=lambda path, default="": "firefox\n" if path == "/proc/5001/comm" else default), \
                 mock.patch.object(mon, "system_stats", return_value={"cpu": 10.0, "mem_used": 1, "mem_total": 2}):
                snap = mon.snapshot()
            self.assertTrue(snap["active"])
            self.assertTrue(snap["busy"])
            self.assertEqual(snap["gpu"]["vram_total"], 24 * 2**30)
            self.assertEqual(snap["gpu"]["vram_used"], 14 * 2**30)
            self.assertEqual(snap["llm_vram"], 12 * 2**30)
            self.assertEqual(snap["other_vram"], 2 * 2**30)
            self.assertEqual(snap["other_apps"], [{"name": "firefox", "vram": 512 * 2**20}])
        finally:
            mon._other_cache.clear()
            mon._other_cache.update(orig_cache)
            gpu.close()


    def test_permission_error_returns_none_not_empty_dict(self):
        class DeniedLib(FakeNvmlLib):
            def nvmlDeviceGetComputeRunningProcesses_v3(self, handle, count_ptr, buf):
                return 4  # NVML_ERROR_NO_PERMISSION (leaves count_ptr at 0)

            def nvmlDeviceGetGraphicsRunningProcesses_v3(self, handle, count_ptr, buf):
                return 4

        fake = DeniedLib([{"total": 24 * 2**30, "used": 10 * 2**30}])
        _, gpu = mon._open_nvml(loader=lambda _name: fake)
        try:
            self.assertIsNotNone(gpu.stats())
            self.assertIsNone(gpu.process_vram())
        finally:
            gpu.close()

    def test_suspended_gpu_skips_nvml_polling(self):
        calls = []

        class CountingLib(FakeNvmlLib):
            def nvmlDeviceGetMemoryInfo(self, handle, mem_ptr):
                calls.append("mem")
                return super().nvmlDeviceGetMemoryInfo(handle, mem_ptr)

            def nvmlDeviceGetComputeRunningProcesses_v3(self, handle, count_ptr, buf):
                calls.append("procs")
                return super().nvmlDeviceGetComputeRunningProcesses_v3(handle, count_ptr, buf)

        fake = CountingLib([{"total": 24 * 2**30, "used": 0, "bus_id": b"00000000:01:00.0"}])
        _, gpu = mon._open_nvml(loader=lambda _name: fake)
        calls.clear()
        try:
            with mock.patch.object(mon, "read", return_value="suspended\n"):
                self.assertIsNone(gpu.stats())
                self.assertIsNone(gpu.process_vram())
            self.assertEqual(calls, [])
        finally:
            gpu.close()


if __name__ == "__main__":
    unittest.main()
