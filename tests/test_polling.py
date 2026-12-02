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
        mon.INTERVAL = 5.0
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
                mock.patch.object(mon, "install_exit_handlers", lambda: None), \
                mock.patch("builtins.print"):
            self.assertEqual(mon.main(["--interval", "30", "--once"]), 0)
        self.assertEqual(mon.INTERVAL, 30.0)


class SnapshotTest(Base):
    """Through snapshot(): ten snapshots of a running LM Studio ask its list once."""

    def test_snapshots_reuse_the_list(self):
        patches = [mock.patch.object(mon, name, value) for name, value in (
            ("process_table", lambda: {"lmstudio": [(999999999, "lm-studio", "lm-studio")]}),
            ("clients_by_port", lambda: {}), ("tool_clients", lambda _p: []),
            ("gpu_stats", lambda: {}), ("other_gpu_apps", lambda _pids: []),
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


if __name__ == "__main__":
    unittest.main()
