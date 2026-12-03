"""Model ids from llama.cpp's /models come from whoever answers on the port. They
are sent back in ?model= only when they are text of at most MODEL_ID_LIMIT
characters, percent-encoded with nothing left unescaped; the request path is
capped in http_get (length, printable ASCII only) and sending it counts against
HTTP_DEADLINE."""
import importlib.util
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("llm_monitor_ids", os.path.join(HERE, "..", "scripts", "llm-monitor.py"))
mon = importlib.util.module_from_spec(spec)
sys.modules["llm_monitor_ids"] = mon
spec.loader.exec_module(mon)


class ModelIds(unittest.TestCase):
    def setUp(self):
        mon._quiet.clear()
        mon._ticks.clear()
        mon._looked.clear()
        self.paths = []

    def look(self, ids):
        """llamacpp_server_models over a router listing `ids`; the paths it asked."""
        rows = [{"id": raw, "status": {"value": "loaded", "args": ["llama-server", "-m", f"/m/{n}.gguf"]}}
                for n, raw in enumerate(ids)]

        def http_get(_port, path, *_a, **_k):
            self.paths.append(path)
            if path.startswith("/models"):
                return mon.json.dumps({"data": rows}).encode()
            if path.startswith("/slots"):
                return b'[{"n_ctx": 4096, "n_prompt_tokens": 100, "is_processing": false}]'
            return b""
        with mock.patch.object(mon, "http_get", http_get), \
                mock.patch.object(mon, "server_for", lambda _p, _a: None):
            return mon.llamacpp_server_models([])

    def test_oversized_multibyte_id_gets_no_follow_up(self):
        huge = "é" * 1_500_000   # ~9 MB once percent-encoded
        models = self.look([huge])
        self.assertEqual(len(models), 1)
        self.assertLessEqual(len(models[0]["name"]), 120)
        self.assertEqual(self.paths, ["/models"])

    def test_non_string_ids_get_no_follow_up_and_keep_the_others(self):
        models = self.look([123, ["a"], {"x": 1}, True, "gemma"])
        self.assertEqual(len(models), 5)
        follow_ups = [path for path in self.paths if path != "/models"]
        self.assertTrue(follow_ups)
        self.assertTrue(all(path.endswith("?model=gemma") for path in follow_ups), follow_ups)

    def test_longest_usable_id_is_quoted_and_fits_the_path_limit(self):
        longest = "\U0001F600" * (mon.MODEL_ID_LIMIT - 4) + "a/b?"
        self.look([longest])
        slots = [path for path in self.paths if path.startswith("/slots")]
        self.assertEqual(len(slots), 1)
        self.assertTrue(slots[0].endswith("a%2Fb%3F"))
        self.assertLessEqual(len(slots[0]), mon.HTTP_PATH_LIMIT)
        self.assertEqual(mon.model_query(longest + "x"), None)

    def test_model_query(self):
        self.assertEqual(mon.model_query(None), "")
        self.assertEqual(mon.model_query("a b/c&d"), "?model=a%20b%2Fc%26d")
        for bad in (1, ["a"], {"a": 1}, "x" * (mon.MODEL_ID_LIMIT + 1)):
            self.assertIsNone(mon.model_query(bad), bad)
            self.assertEqual(mon.llamacpp_slots(bad), {})

    def test_http_get_refuses_long_path_without_connecting(self):
        def refuse(*_a, **_k):
            raise AssertionError("connected")
        with mock.patch.object(mon.socket, "create_connection", refuse):
            self.assertIsNone(mon.http_get(8080, "/slots?model=" + "a" * mon.HTTP_PATH_LIMIT))
            self.assertIsNone(mon.http_get(8080, None))

    def test_send_stops_at_the_deadline(self):
        """A peer that takes one byte per call never stalls the send past the deadline."""
        clock = [100.0]

        class Slow:
            def settimeout(self, value):
                assert 0 < value <= 0.6

            def send(self, data):
                clock[0] += 0.5
                return 1
        with mock.patch.object(mon.time, "monotonic", lambda: clock[0]):
            with self.assertRaises(TimeoutError):
                mon._send_before(Slow(), b"x" * 1000, 101.0, 0.6)
        self.assertLess(clock[0], 102.0)

    def test_send_before_sends_everything(self):
        sent = bytearray()

        class Fast:
            def settimeout(self, _value):
                pass

            def send(self, data):
                sent.extend(bytes(data[:7]))
                return min(7, len(data))
        mon._send_before(Fast(), b"GET / HTTP/1.1\r\n\r\n", mon.time.monotonic() + 5, 0.6)
        self.assertEqual(bytes(sent), b"GET / HTTP/1.1\r\n\r\n")

    def test_lone_surrogate_id_gets_no_follow_up_and_keeps_the_others(self):
        """An escaped lone surrogate ("\\ud800") is text but not UTF-8: it is shown
        (cleaned) without follow-up requests instead of dropping every model."""
        models = self.look(["\ud800", "gemma"])
        self.assertEqual(len(models), 2)
        follow_ups = [path for path in self.paths if path != "/models"]
        self.assertTrue(follow_ups)
        self.assertTrue(all(path.endswith("?model=gemma") for path in follow_ups), follow_ups)
        self.assertIsNone(mon.model_query("a\udfffb"))

    def test_http_get_refuses_control_characters_without_connecting(self):
        def refuse(*_a, **_k):
            raise AssertionError("connected")
        with mock.patch.object(mon.socket, "create_connection", refuse):
            for bad in ("/a b", "/slots\r\nX: y", "/a\tb", "/\x7f", "/é", "slots", ""):
                self.assertIsNone(mon.http_get(8080, bad), repr(bad))

    def test_send_fails_when_the_peer_takes_nothing(self):
        class Closed:
            def settimeout(self, _value):
                pass

            def send(self, _data):
                return 0
        with self.assertRaises(OSError):
            mon._send_before(Closed(), b"GET / HTTP/1.1\r\n\r\n", mon.time.monotonic() + 5, 0.6)

    def test_busy_slot_ids_are_kept_as_one_small_value(self):
        """id_task from the port may be a huge string or structure: what is kept
        between looks to tell replies apart stays a fixed-size number."""
        slots = [{"id_task": "x" * 1_000_000, "n_ctx": 4096, "n_prompt_tokens": 10, "is_processing": True,
                  "next_token": [{"n_decoded": 5}], "params": {"n_predict": 100}},
                 {"id_task": {"a": [1, 2, 3]}, "n_ctx": 4096, "n_prompt_tokens": 10, "is_processing": True,
                  "next_token": [{"n_decoded": 5}], "params": {"n_predict": 100}}]
        mon._speed.clear()
        with mock.patch.object(mon, "http_json", lambda _port, _path: slots), \
                mock.patch.object(mon, "prometheus", lambda *_a, **_k: {}):
            first = mon.llamacpp_slots("m")
            mon.llamacpp_slots("m")
        self.assertTrue(first["generating"])
        live = mon._speed[("llamacpp", "m")]["live"]
        self.assertIsInstance(live[0], int)

    def test_vllm_port_is_checked_and_reset_when_vllm_stops(self):
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port 99999")]), 8000)
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port 0")]), 8000)
        self.assertEqual(mon.vllm_port([(1, "vllm", "vllm serve m --port 99999 --port 8123")]), 8123)
        mon.PORTS["vllm"] = 9123
        with mock.patch.object(mon, "process_table", lambda: {}):
            mon.snapshot()
        self.assertEqual(mon.PORTS["vllm"], 8000)


if __name__ == "__main__":
    unittest.main()
