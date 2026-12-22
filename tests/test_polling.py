"""Issue #1: LM Studio's (and Ollama's) log filled up because the collector asked
for the model list every snapshot. Model lists are now cached (at most once a
minute, again at once when the runtime's processes or VRAM change), ports that do
not answer back off, and the interval comes from the bar's setting / stdin."""
import importlib.util
import os
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("llm_monitor_polling", os.path.join(HERE, "..", "scripts", "llm-monitor.py"))
mon = importlib.util.module_from_spec(spec)
sys.modules["llm_monitor_polling"] = mon
spec.loader.exec_module(mon)

GIB = 2**30


class Base(unittest.TestCase):
    def setUp(self):
        mon._lists.clear()
        mon._down.clear()
        mon._refresh.update(due=False, last=None)
        self.interval = mon.INTERVAL
        self.list_every = mon.LIST_EVERY
        mon.INTERVAL = 5.0
        mon.LIST_EVERY = 60.0
        self.requests = []
        self.saved = (mon.http_json, mon.port_open)

        def fake_http_json(port, path):
            self.requests.append((port, path))
            return {"models": [{"key": "qwen", "loaded_instances": [{"config": {"context_length": 8192}}]}]}
        mon.http_json = fake_http_json
        mon.port_open = lambda _port: True

    def tearDown(self):
        mon.http_json, mon.port_open = self.saved
        mon.INTERVAL = self.interval
        mon.LIST_EVERY = self.list_every
        mon._lists.clear()
        mon._down.clear()


class ModelListCacheTest(Base):
    def ask(self, now, pids=(10,), vram=4 * GIB):
        return mon.list_json("lmstudio", 1234, "/api/v1/models", pids, vram, probe=True, now=now)

    def test_the_list_is_asked_once_a_minute_not_every_snapshot(self):
        for second in range(0, 59, 2):  # 30 snapshots at 2 s
            self.assertIsNotNone(self.ask(1000.0 + second))
        self.assertEqual(len(self.requests), 1)
        self.ask(1000.0 + mon.LIST_EVERY)
        self.assertEqual(len(self.requests), 2)

    def test_a_process_change_or_a_vram_move_asks_at_once(self):
        self.ask(1000.0)
        self.ask(1002.0, pids=(10, 11))            # an engine process started
        self.assertEqual(len(self.requests), 2)
        self.ask(1004.0, pids=(10, 11), vram=4 * GIB + 100 * 2**20)  # noise: no request
        self.assertEqual(len(self.requests), 2)
        self.ask(1006.0, pids=(10, 11), vram=9 * GIB)  # a model loaded
        self.assertEqual(len(self.requests), 3)

    def test_a_failing_list_backs_off_exponentially(self):
        mon.http_json = lambda port, path: self.requests.append((port, path))  # always None
        times = [1000.0 + second for second in range(0, 400)]
        for now in times:
            self.ask(now)
        asked = len(self.requests)
        # 400 s at one snapshot a second: 10, 20, 40, 80, 160, 300 … s apart, not 400 requests.
        self.assertLessEqual(asked, 8)
        self.assertGreaterEqual(asked, 4)

    def test_refresh_drops_the_cache_once(self):
        self.ask(1000.0)
        self.assertTrue(mon.apply_command("refresh", now=1001.0))
        mon.take_refresh()
        self.ask(1002.0)
        self.assertEqual(len(self.requests), 2)
        # A second refresh within REFRESH_GAP is ignored.
        self.assertFalse(mon.apply_command("refresh", now=1003.0))
        mon.take_refresh()
        self.ask(1004.0)
        self.assertEqual(len(self.requests), 2)

    def test_stopped_runtimes_and_unused_ports_are_forgotten(self):
        self.ask(1000.0)
        mon._down[9999] = (3, 2000.0)
        mon.forget_lists(set(), dict(mon.PORTS))
        self.assertEqual(mon._lists, {})
        self.assertNotIn(9999, mon._down)

    def test_lmstudio_and_ollama_read_through_the_cache(self):
        fetch = lambda: self.ask(1000.0)  # noqa: E731
        for _ in range(5):
            models = mon.lmstudio_models([], fetch)
        self.assertEqual(models[0]["name"], "qwen")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(mon.ollama_models(lambda: {"models": [{"name": "m:latest"}]})[0]["name"], "m")


class PortBackoffTest(Base):
    def setUp(self):
        super().setUp()
        mon.http_json, mon.port_open = self.saved  # the real ones

    def test_a_closed_port_is_not_tried_every_snapshot(self):
        tries = []
        real = mon.socket.create_connection

        def refuse(*_a, **_k):
            tries.append(1)
            raise ConnectionRefusedError()
        with mock.patch.object(mon.socket, "create_connection", refuse):
            start = time.monotonic()
            with mock.patch.object(mon.time, "monotonic", side_effect=[start + s for s in range(0, 200, 1) for _ in (0, 1)]):
                for _ in range(100):
                    self.assertIsNone(mon.http_get(1, "/x"))
        self.assertLess(len(tries), 8)
        self.assertIs(mon.socket.create_connection, real)

    def test_backoff_is_capped(self):
        for _ in range(40):
            mon.port_failed(7, now=0.0)
        failures, next_try = mon._down[7]
        self.assertLessEqual(next_try, mon.BACKOFF_MAX)
        self.assertLessEqual(failures, 16)
        mon.port_answered(7)
        self.assertFalse(mon.port_waiting(7, now=1.0))


class IntervalAndCommandsTest(Base):
    def test_interval_values_are_clamped_and_checked(self):
        self.assertEqual(mon.parse_interval("5"), 5.0)
        self.assertEqual(mon.parse_interval("0"), mon.MIN_INTERVAL)
        self.assertEqual(mon.parse_interval("99999"), mon.MAX_INTERVAL)
        for bad in ("nan", "inf", "-inf", "abc", "", None, "1e999", "\x00"):
            self.assertEqual(mon.parse_interval(bad, 7.0), 7.0)
        self.assertEqual(mon.parse_interval("9" * 400, 7.0), mon.MAX_INTERVAL)

    def test_interval_command(self):
        self.assertFalse(mon.apply_command("interval 2"))
        self.assertEqual(mon.INTERVAL, 2.0)
        mon.apply_command("interval nan")
        self.assertEqual(mon.INTERVAL, 2.0)
        mon.apply_command("interval 1 2")
        mon.apply_command("rm -rf /")
        mon.apply_command("")
        self.assertEqual(mon.INTERVAL, 2.0)

    def test_stdin_lines_are_short_and_split(self):
        read, write = os.pipe()
        try:
            os.set_blocking(read, False)
            commands = mon.Commands(read)
            os.write(write, b"interval 10\nrefr")
            self.assertEqual(commands.lines(), ["interval 10"])
            os.write(write, b"esh\n" + b"x" * 5000 + b"\ninterval 3\n")
            self.assertEqual(commands.lines(), ["refresh", "interval 3"])
            self.assertEqual(commands.lines(), [])  # nothing waiting
            os.close(write)
            write = None
            self.assertIsNone(commands.lines())  # end of input
            self.assertIsNone(commands.fd)
        finally:
            os.close(read)
            if write is not None:
                os.close(write)

    def test_a_long_line_split_over_reads_is_dropped_whole(self):
        read, write = os.pipe()
        try:
            os.set_blocking(read, False)
            commands = mon.Commands(read)
            os.write(write, b"interval 9" + b"9" * 100)
            self.assertEqual(commands.lines(), [])
            os.write(write, b"99\ninterval 4\n")
            self.assertEqual(commands.lines(), ["interval 4"])
        finally:
            os.close(read)
            os.close(write)

    def test_refresh_on_stdin_ends_the_wait_early(self):
        read, write = os.pipe()
        try:
            os.set_blocking(read, False)
            mon.INTERVAL = 60.0
            os.write(write, b"refresh\n")
            start = time.monotonic()
            mon.wait_until_next(mon.Commands(read), start)
            self.assertLess(time.monotonic() - start, 2.0)
            self.assertTrue(mon._refresh["due"])
        finally:
            os.close(read)
            os.close(write)

    def test_a_shorter_interval_counts_from_the_last_snapshot(self):
        read, write = os.pipe()
        try:
            os.set_blocking(read, False)
            mon.INTERVAL = 60.0
            os.write(write, b"interval 1\n")
            start = time.monotonic()
            mon.wait_until_next(mon.Commands(read), start - 5.0)  # last snapshot 5 s ago
            self.assertLess(time.monotonic() - start, 1.0)
        finally:
            os.close(read)
            os.close(write)

    def test_closed_stdin_keeps_the_interval(self):
        read, write = os.pipe()
        os.close(write)
        try:
            os.set_blocking(read, False)
            mon.INTERVAL = 1.0
            start = time.monotonic()
            mon.wait_until_next(mon.Commands(read), start)
            self.assertGreaterEqual(time.monotonic() - start, 0.9)
        finally:
            os.close(read)

    def test_interval_argument(self):
        with mock.patch.object(mon, "snapshot", lambda: {"ok": True}), \
                mock.patch.object(mon.time, "sleep", lambda _s: None), \
                mock.patch("builtins.print"):
            self.assertEqual(mon.main(["--interval", "30", "--once"]), 0)
        self.assertEqual(mon.INTERVAL, 30.0)


class SnapshotTest(Base):
    """Through snapshot(): ten snapshots of a running LM Studio ask its list once."""

    def test_snapshots_reuse_the_list(self):
        patches = [mock.patch.object(mon, name, value) for name, value in (
            ("process_table", lambda: {"lmstudio": [(999999999, "lm-studio", "lm-studio")]}),
            ("clients_by_port", lambda *_a: {}), ("tool_clients", lambda _p: []),
            ("NVML_GPU", None),
            ("gpu_stats", lambda: {}), ("other_gpu_apps", lambda _pids, nvml_procs=None: []),
            ("installed_runtimes", lambda: {}), ("system_stats", lambda: {}))]
        for patch in patches:
            patch.start()
        try:
            mon._seen_pids.clear()
            for _ in range(10):
                data = mon.snapshot()
            lmstudio = next(r for r in data["runtimes"] if r["id"] == "lmstudio")
            self.assertEqual(lmstudio["models"][0]["name"], "qwen")
            self.assertEqual([path for _, path in self.requests], ["/api/v1/models"])
            mon.apply_command("refresh", now=time.monotonic() + 100)
            mon.snapshot()
            self.assertEqual(len(self.requests), 2)
        finally:
            for patch in patches:
                patch.stop()


class ReviewRoundOneTest(Base):
    """agy round 1: every stdin line counts, list and port backoff agree, loading lists."""

    def ask(self, now, pids=(10,), vram=4 * GIB):
        return mon.list_json("lmstudio", 1234, "/api/v1/models", pids, vram, probe=True, now=now)

    def test_refresh_and_interval_in_one_read_both_apply(self):
        read, write = os.pipe()
        try:
            os.set_blocking(read, False)
            mon.INTERVAL = 60.0
            os.write(write, b"refresh\ninterval 2\n")
            mon.wait_until_next(mon.Commands(read), time.monotonic())
            self.assertEqual(mon.INTERVAL, 2.0)
            self.assertTrue(mon._refresh["due"])
        finally:
            os.close(read)
            os.close(write)

    def test_a_vram_change_asks_past_the_port_backoff(self):
        mon._down[1234] = (5, 10_000.0)          # the port is backing off
        self.ask(1000.0)                          # first look: asked anyway (new entry)
        self.assertEqual(len(self.requests), 1)
        mon._down[1234] = (5, 10_000.0)
        self.ask(1002.0, vram=9 * GIB)            # a model loaded: asked at once
        self.assertEqual(len(self.requests), 2)

    def test_a_due_list_waits_for_the_port_without_counting_a_failure(self):
        self.ask(1000.0)
        mon._down[1234] = (3, 1000.0 + mon.LIST_EVERY + 40)
        self.assertIsNotNone(self.ask(1000.0 + mon.LIST_EVERY + 1))   # due, port waiting: cached
        entry = mon._lists[("lmstudio", 1234, "/api/v1/models")]
        self.assertEqual(entry["failures"], 0)
        self.assertGreaterEqual(entry["next"], 1000.0 + mon.LIST_EVERY + 40)
        self.assertEqual(len(self.requests), 1)

    def test_a_loading_model_is_asked_again_next_snapshot(self):
        mon.http_json = lambda port, path: (self.requests.append(path) or
                                            {"data": [{"id": "m", "status": {"value": "loading"}}]})
        mon.list_json("llamacpp", 8080, "/models", (1,), 0, now=1000.0)
        mon.list_json("llamacpp", 8080, "/models", (1,), 0, now=1000.0 + mon.INTERVAL)
        self.assertEqual(len(self.requests), 2)

    def test_vllm_port_out_of_range_falls_back(self):
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port 99999")]), 8000)
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port 0")]), 8000)
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port " + "9" * 50)]), 8000)
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port=8123")]), 8123)

    def test_commands_after_the_end_stay_ended(self):
        read, write = os.pipe()
        os.write(write, b"interval 3\n")
        os.close(write)
        try:
            os.set_blocking(read, False)
            commands = mon.Commands(read)
            self.assertEqual(commands.lines(), ["interval 3"])
            self.assertIsNone(commands.fd)            # data and end in one look
            self.assertIsNone(commands.lines())
        finally:
            os.close(read)

    def test_a_router_row_with_a_strange_id_is_shown_without_slots(self):
        asked = []
        saved = (mon.http_json, mon.server_for, mon.cpu_ticks, mon.written)
        try:
            mon.http_json = lambda _port, path: (asked.append(path) or
                                                 ({"data": [{"id": {"x": 1}, "status": {"value": "loaded", "args": []}},
                                                            {"id": "y" * 5000, "status": {"value": "loaded", "args": []}}]}
                                                  if path.startswith("/models") else []))
            mon.server_for = lambda _p, _a: None
            mon.cpu_ticks = lambda _pid: None
            mon.written = lambda _pid: None
            models = mon.llamacpp_server_models([(1, "llama-server", "llama-server")])
            self.assertEqual(len(models), 2)
            self.assertEqual([p for p in asked if not p.startswith("/models")], [])
        finally:
            (mon.http_json, mon.server_for, mon.cpu_ticks, mon.written) = saved


class ReviewRoundTwoTest(Base):
    def test_vram_steps_while_the_port_is_closed_do_not_pile_up_backoff(self):
        state = {"up": False}
        mon.http_json = lambda port, path: (self.requests.append(path) or ({"data": [{"id": "m"}]} if state["up"] else None))
        now = 1000.0
        for step in range(8):  # a vLLM server loading shards: VRAM grows, port still closed
            mon.list_json("vllm", 8000, "/v1/models", (5,), step * GIB, now=now)
            now += mon.INTERVAL
        entry = mon._lists[("vllm", 8000, "/v1/models")]
        self.assertLessEqual(entry["next"] - (now - mon.INTERVAL), 2 * mon.INTERVAL)
        state["up"] = True  # weights loaded (no further VRAM step), port opens
        found = None
        for _ in range(3):
            now += mon.INTERVAL
            found = mon.list_json("vllm", 8000, "/v1/models", (5,), 7 * GIB + 100, now=now) or found
        self.assertIsNotNone(found)

    def test_a_loading_row_after_many_unloaded_ones_still_counts(self):
        rows = [{"id": f"u{i}", "status": {"value": "unloaded"}} for i in range(20)]
        rows.append({"id": "m", "status": {"value": "loading"}})
        self.assertTrue(mon._still_loading({"data": rows}))
        self.assertFalse(mon._still_loading({"data": rows[:-1]}))
        self.assertFalse(mon._still_loading({"data": "x"}))

    def test_the_last_valid_vllm_port_wins(self):
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port 99999 --port 8123")]), 8123)
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port 8001 --port 8002")]), 8002)


class ReviewRoundThreeTest(Base):
    def test_a_late_snapshot_still_reads_a_new_interval(self):
        read, write = os.pipe()
        try:
            os.set_blocking(read, False)
            mon.INTERVAL = 2.0
            os.write(write, b"interval 4\n")   # the panel closed during a slow snapshot
            start = time.monotonic()
            mon.wait_until_next(mon.Commands(read), start - 3.0)  # 3 s late for 2 s, 1 s early for 4 s
            self.assertEqual(mon.INTERVAL, 4.0)
            self.assertGreater(time.monotonic() - start, 0.7)  # the longer interval is kept
        finally:
            os.close(read)
            os.close(write)

    def test_a_late_snapshot_with_nothing_waiting_returns_at_once(self):
        read, write = os.pipe()
        try:
            os.set_blocking(read, False)
            mon.INTERVAL = 2.0
            start = time.monotonic()
            mon.wait_until_next(mon.Commands(read), start - 3.0)
            self.assertLess(time.monotonic() - start, 0.5)
        finally:
            os.close(read)
            os.close(write)

    def test_list_times_do_not_drift_with_the_request_time(self):
        def slow(port, path):
            self.requests.append(path)
            return {"models": []}
        mon.http_json = slow
        snapshots = [1000.0 + 60.0 * n for n in range(5)]
        for start in snapshots:
            mon.list_json("ollama", 11434, "/api/ps", (3,), 0, now=start + 0.3)  # 0.3 s into each snapshot
        self.assertEqual(len(self.requests), 5)  # every minute, not every second minute


class ApiPollingConfigTest(Base):
    def test_parse_list_interval_accepts_off_and_clamps_positive_values(self):
        for off in ("0", "0.0", "off", "OFF", "false", "none", 0):
            self.assertEqual(mon.parse_list_interval(off), 0.0)
        self.assertEqual(mon.parse_list_interval("30"), 30.0)
        self.assertEqual(mon.parse_list_interval("300"), 300.0)
        self.assertEqual(mon.parse_list_interval("1"), mon.MIN_LIST_INTERVAL)
        self.assertEqual(mon.parse_list_interval("99999"), mon.MAX_LIST_INTERVAL)
        for bad in ("-10", "nan", "inf", "-inf", "abc", ""):
            self.assertEqual(mon.parse_list_interval(bad, default=42.0), 42.0)

    def test_disabled_api_polling_blocks_all_http_and_port_probes(self):
        mon.http_json, mon.port_open = self.saved
        mon.LIST_EVERY = 0.0
        with mock.patch.object(mon.socket, "create_connection", side_effect=AssertionError("must not connect")):
            with mock.patch.object(mon.socket, "socket", side_effect=AssertionError("must not probe")):
                self.assertIsNone(mon.http_get(1234, "/api/v1/models"))
                self.assertFalse(mon.port_open(1234))
                self.assertIsNone(mon.list_json("lmstudio", 1234, "/api/v1/models", (10,), 4 * GIB, probe=True, now=1000.0))
                # Opening the panel (refresh) still makes zero HTTP requests when disabled.
                mon.apply_command("refresh", now=1010.0)
                mon.take_refresh()
                self.assertIsNone(mon.list_json("lmstudio", 1234, "/api/v1/models", (10, 11), 8 * GIB, probe=True, now=1011.0))

    def test_disabled_api_polling_keeps_lmstudio_cmdline_fallback(self):
        mon.http_json, mon.port_open = self.saved
        mon.LIST_EVERY = 0.0
        procs = [(42, "llama-server", "/home/u/.lmstudio/bin/llama-server -m /models/qwen3-8b.gguf")]
        with mock.patch.object(mon.socket, "create_connection", side_effect=AssertionError("must not connect")):
            with mock.patch.object(mon.socket, "socket", side_effect=AssertionError("must not probe")):
                models = mon.lmstudio_models(procs, lambda: mon.list_json("lmstudio", 1234, "/api/v1/models", (42,), 4 * GIB, probe=True, now=1000.0))
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]["name"], "qwen3-8b")

    def test_list_interval_command_updates_ttl_and_toggles_off_and_on(self):
        self.assertFalse(mon.apply_command("list-interval 300", now=1000.0))
        self.assertEqual(mon.LIST_EVERY, 300.0)
        mon.list_json("lmstudio", 1234, "/api/v1/models", (10,), 4 * GIB, probe=True, now=1000.0)
        self.assertEqual(len(self.requests), 1)
        # Still cached at +180 s under 300 s interval.
        mon.list_json("lmstudio", 1234, "/api/v1/models", (10,), 4 * GIB, probe=True, now=1180.0)
        self.assertEqual(len(self.requests), 1)
        # Shortening to 30 s clamps the cached deadline so it refreshes within 30 s.
        self.assertFalse(mon.apply_command("list-interval 30", now=1180.0))
        self.assertEqual(mon.LIST_EVERY, 30.0)
        mon.list_json("lmstudio", 1234, "/api/v1/models", (10,), 4 * GIB, probe=True, now=1210.0)
        self.assertEqual(len(self.requests), 2)
        # Turning off clears cached lists and port backoff and stops requests.
        mon._down[1234] = (2, 2000.0)
        self.assertFalse(mon.apply_command("list-interval 0", now=1220.0))
        self.assertEqual(mon.LIST_EVERY, 0.0)
        self.assertEqual(mon._lists, {})
        self.assertEqual(mon._down, {})
        self.assertIsNone(mon.list_json("lmstudio", 1234, "/api/v1/models", (10,), 4 * GIB, probe=True, now=1225.0))
        self.assertEqual(len(self.requests), 2)
        # Re-enabling works immediately on the next snapshot.
        self.assertFalse(mon.apply_command("list-interval 60", now=1230.0))
        self.assertEqual(mon.LIST_EVERY, 60.0)
        self.assertIsNotNone(mon.list_json("lmstudio", 1234, "/api/v1/models", (10,), 4 * GIB, probe=True, now=1235.0))
        self.assertEqual(len(self.requests), 3)


if __name__ == "__main__":
    unittest.main()
