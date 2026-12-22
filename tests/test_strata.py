"""Tests for Strata local inference runtime support in llm-monitor.py."""
import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
COLLECTOR = os.path.join(HERE, "..", "scripts", "llm-monitor.py")


def load_collector():
    spec = importlib.util.spec_from_file_location("llm_monitor_strata_test", COLLECTOR)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StrataSupportTests(unittest.TestCase):
    def setUp(self):
        self.mon = load_collector()
        self.mon.LIST_EVERY = 60.0
        self.mon.PORTS["strata"] = 8080
        self.mon.PORTS["llamacpp"] = 8080

    def test_classify_strata_engines_and_servers(self):
        mon = self.mon
        with mock.patch.object(mon, "read", return_value=""), \
                mock.patch.object(mon, "_proc_exe", return_value="/usr/bin/strata"):
            self.assertIsNone(mon.classify("10", "strata", "/usr/bin/strata"))
            self.assertIsNone(mon.classify("11", "strata", "strata status"))
            self.assertIsNone(mon.classify("12", "strata", "strata monitor"))
            self.assertEqual(mon.classify("13", "strata", "/opt/strata --serve --model foo.gguf"), "strata")
            self.assertEqual(mon.classify("14", "strata-hy4", "strata-hy4 --serve"), "strata")
            self.assertEqual(mon.classify("15", "strata-ling32", "strata-ling32 --serve"), "strata")
            self.assertEqual(mon.classify("16", "strata-nemochon", "strata-nemochon --serve"), "strata")
            self.assertEqual(
                mon.classify("17", "python3", "python3 -m serve.server --engine strata --port 8080"),
                "strata",
            )
            self.assertEqual(
                mon.classify("18", "python3", "python3 terminal/serve/server.py --config strata-q2_0.json"),
                "strata",
            )
            self.assertIsNone(
                mon.classify("18b", "python3", "python3 -m serve.server --engine other --port 8080")
            )
            self.assertIsNone(mon.classify("19", "python3", "python3 -m http.server 8080"))

        with mock.patch.object(mon, "read", return_value=""), \
                mock.patch.object(
                    mon, "_proc_exe",
                    return_value="/home/u/.local/share/strata/components/strata-engine/strata",
                ):
            self.assertEqual(mon.classify("20", "strata", "strata"), "strata")

        with mock.patch.object(mon, "read", return_value=""), \
                mock.patch.object(
                    mon, "_proc_exe",
                    return_value="/home/u/.local/share/strata/terminal/0.2.38/bin/python3",
                ):
            self.assertEqual(mon.classify("21", "python3", "python3 -m serve.server --port 8095"), "strata")

    def test_strata_port_resolution_and_reset(self):
        mon = self.mon
        procs = [
            ("1", "strata", "strata --serve --port 99999"),
            ("2", "python3", "python3 -m serve.server --engine strata --port 8081 --port=8082"),
        ]
        self.assertEqual(mon.strata_port(procs), 8082)
        self.assertEqual(mon.strata_port([("1", "strata", "strata --serve --port 0")]), 8080)
        self.assertEqual(mon.strata_port([("1", "strata", "strata --serve --port 99999")]), 8080)
        self.assertEqual(mon.strata_port([("1", "strata", "strata --serve")]), 8080)
        # Server omitting --port must use default 8080 rather than an engine's --port.
        self.assertEqual(
            mon.strata_port([
                ("1", "strata", "strata --serve --port 9999"),
                ("2", "python3", "python3 -m serve.server --engine strata"),
            ]),
            8080,
        )

        mon.PORTS["strata"] = 9099
        with mock.patch.object(mon, "process_table", return_value={}), \
                mock.patch.object(mon, "installed_runtimes", return_value={}), \
                mock.patch.object(mon, "gpu_stats", return_value=None), \
                mock.patch.object(mon, "system_stats", return_value={"cpu": 0.0, "mem_used": 0, "mem_total": 1}), \
                mock.patch.object(mon, "other_gpu_apps", return_value=[]):
            mon.snapshot()
        self.assertEqual(mon.PORTS["strata"], 8080)

    def test_clients_by_port_disambiguates_shared_8080(self):
        mon = self.mon
        tcp_table = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            "   0: 0100007F:9999 0100007F:1F90 01 00000000:00000000 00:00000000 00000000  1000        0 424242\n"
        )
        with mock.patch.object(mon, "read", side_effect=lambda p, d="": tcp_table if "/proc/net/tcp" in p else d), \
                mock.patch.object(mon, "socket_owners", return_value={"424242": "999"}), \
                mock.patch.object(mon, "trusted", return_value=True), \
                mock.patch.object(mon, "client_label", return_value="pi"):
            self.assertEqual(mon.clients_by_port({"llamacpp": []}), {"llamacpp": ["pi"]})
            self.assertEqual(
                mon.clients_by_port({"strata": [("2", "python3", "python3 -m serve.server --engine strata")]}),
                {"strata": ["pi"]},
            )
            # Both running, but Strata has no server process: port 8080 belongs to llama.cpp.
            self.assertEqual(
                mon.clients_by_port({
                    "llamacpp": [("1", "llama-server", "llama-server --port 8080")],
                    "strata": [("2", "strata", "strata --serve")],
                }),
                {"llamacpp": ["pi"]},
            )

    def test_telemetry_batch_mode_and_deduped_recent_speeds(self):
        mon = self.mon
        tel = {
            "schema_version": 1,
            "instance": {"id": "inst-1", "boot_time": 1000},
            "model": {"id": "qwen3.8-flash-next-q2_0", "loaded": True, "context": 65536},
            "work": {
                "active": 1,
                "slots": [
                    {"slot": 0, "state": "decoding", "prompt_tokens": 1200, "generated": 300, "held_tokens": 1500},
                    {"slot": 1, "state": "idle", "held_tokens": 500},
                ],
            },
            "rates": {"answer_tok_s": 82.5, "output_tokens_server_counter": 500},
            "recent": [
                {"id": "req-1", "time": 100, "output_tokens": 100, "decode_ms": 2000.0},
                {"id": "req-2", "time": 110, "output_tokens": 200, "decode_ms": 2000.0},
            ],
        }
        calls = []

        def fake_http(port, path, timeout=0.6):
            calls.append((port, path))
            return tel if path == "/v1/telemetry" else None

        with mock.patch.object(mon, "http_json", side_effect=fake_http):
            m1 = mon.strata_models([])[0]
            # Repeat same snapshot: recent[] must be deduplicated, not doubled.
            m2 = mon.strata_models([])[0]

        self.assertEqual(m1["name"], "qwen3.8-flash-next-q2_0")
        self.assertEqual(m1["state"], "loaded")
        self.assertEqual(m1["context"], 65536)
        self.assertEqual(m1["context_used"], 1500)
        self.assertTrue(m1["generating"])
        self.assertEqual(m1["speed"]["now"], 82.5)
        self.assertEqual(m2["speed"]["count"], 2)
        self.assertAlmostEqual(m2["speed"]["min"], 50.0)
        self.assertAlmostEqual(m2["speed"]["max"], 100.0)
        self.assertAlmostEqual(m2["speed"]["avg"], 75.0)
        # Batch mode already has work.slots, so /slots is not queried.
        self.assertNotIn((8080, "/slots"), calls)

        # Instance change resets speed history.
        tel2 = dict(tel, instance={"id": "inst-2", "boot_time": 2000},
                    recent=[{"id": "req-3", "time": 200, "output_tokens": 120, "decode_ms": 1000.0}])
        with mock.patch.object(mon, "http_json", return_value=tel2):
            m3 = mon.strata_models([])[0]
        self.assertEqual(m3["speed"]["count"], 1)
        self.assertAlmostEqual(m3["speed"]["avg"], 120.0)

    def test_telemetry_solo_mode_reads_slots(self):
        mon = self.mon
        tel = {
            "model": {"id": "coder-iq2", "loaded": True, "context": 32768},
            "work": {"active": 0, "slots": []},
            "rates": {"answer_tok_s": None, "output_tokens_server_counter": 100},
            "recent": [],
        }
        slots = [{"id": 0, "n_ctx": 32768, "is_processing": True, "n_prompt_tokens": 4096}]

        def fake_http(port, path, timeout=0.6):
            if path == "/v1/telemetry":
                return tel
            if path == "/slots":
                return slots
            return None

        with mock.patch.object(mon, "http_json", side_effect=fake_http):
            m = mon.strata_models([])[0]

        self.assertEqual(m["name"], "coder-iq2")
        self.assertEqual(m["context"], 32768)
        self.assertEqual(m["context_used"], 4096)
        self.assertTrue(m["generating"])

    def test_telemetry_idle_unloaded_and_counter_speed(self):
        mon = self.mon
        tel_unloaded = {
            "model": {"id": "qwen-q2_0", "loaded": False, "context": 65536},
            "work": {"active": 0, "slots": []},
            "rates": {"answer_tok_s": None, "output_tokens_server_counter": 0},
        }
        calls = []

        def fake_unloaded(port, path, timeout=0.6):
            calls.append(path)
            return tel_unloaded if path == "/v1/telemetry" else None

        with mock.patch.object(mon, "http_json", side_effect=fake_unloaded):
            m = mon.strata_models([])[0]
        self.assertEqual(m["state"], "sleeping")
        self.assertNotIn("context_used", m)
        self.assertEqual(calls, ["/v1/telemetry"])

        # Counter fallback speed when answer_tok_s is null and output_tokens_server_counter advances.
        tel_a = {
            "instance": {"id": "inst-c"},
            "model": {"id": "qwen-counter", "loaded": True, "context": 8192},
            "work": {"active": 1, "slots": [{"slot": 0, "state": "decoding", "prompt_tokens": 100, "generated": 10}]},
            "rates": {"answer_tok_s": None, "output_tokens_server_counter": 100},
        }
        tel_b = dict(tel_a, rates={"answer_tok_s": None, "output_tokens_server_counter": 150})
        with mock.patch.object(mon.time, "monotonic", side_effect=[10.0, 12.0]), \
                mock.patch.object(mon, "http_json", side_effect=[tel_a, tel_b]):
            mon.strata_models([])
            m2 = mon.strata_models([])[0]
        self.assertAlmostEqual(m2["speed"]["now"], 25.0)

    def test_legacy_v1_models_fallback(self):
        mon = self.mon
        models_reply = {
            "object": "list",
            "data": [
                {"id": "qwen-main", "limit": {"context": 32768},
                 "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}},
                {"id": "qwen-alias", "alias_of": "qwen-main", "limit": {"context": 32768}},
                {"id": "qwen-image", "architecture": {"input_modalities": ["text"], "output_modalities": ["image"]}},
            ],
        }
        slots = [{"id": 0, "n_ctx": 32768, "is_processing": True, "n_prompt_tokens": 2048}]

        def fake_http(port, path, timeout=0.6):
            if path == "/v1/telemetry":
                return None
            if path == "/slots":
                return slots
            return None

        with mock.patch.object(mon, "http_json", side_effect=fake_http):
            models = mon.strata_models([], fetch_models=lambda: models_reply)
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]["name"], "qwen-main")
        self.assertEqual(models[0]["context"], 32768)
        self.assertEqual(models[0]["context_used"], 2048)
        self.assertTrue(models[0]["generating"])

    def test_api_off_uses_cmdline_only_when_engine_present(self):
        mon = self.mon
        mon.LIST_EVERY = 0.0
        with mock.patch.object(mon.socket, "create_connection", side_effect=AssertionError("HTTP must not be called")):
            # Server alone: no model claimed.
            self.assertEqual(mon.strata_models([("1", "python3", "python3 -m serve.server --config /x/strata-q2_0.json")]), [])
            # Engine running: model extracted from --config.
            models = mon.strata_models([
                ("1", "python3", "python3 -m serve.server --config /x/strata-qwen3-q2_0.json"),
                ("2", "strata", "strata --serve"),
            ])
            self.assertEqual(models, [{"name": "qwen3-q2_0", "state": "loaded", "context": None}])
            # Engine with --model fallback.
            models2 = mon.strata_models([("2", "strata", "strata --serve --model /m/foo.gguf")])
            self.assertEqual(models2, [{"name": "foo", "state": "loaded", "context": None}])

    def test_hostile_and_bounded_inputs(self):
        mon = self.mon
        tel = {
            "model": {"id": "<img src=http://evil/x>qwen", "loaded": True, "context": -5},
            "work": {
                "active": True,
                "slots": [
                    {"slot": i, "state": "decoding", "prompt_tokens": 10**30, "generated": float("nan")}
                    for i in range(100)
                ],
            },
            "rates": {"answer_tok_s": float("inf"), "output_tokens_server_counter": True},
            "recent": [
                {"id": f"r{i}", "time": i, "output_tokens": 10, "decode_ms": 100.0}
                for i in range(200)
            ],
        }
        with mock.patch.object(mon, "http_json", return_value=tel):
            models = mon.strata_models([])
        encoded = mon.encode({"models": models})
        parsed = json.loads(encoded)
        self.assertNotIn("<", parsed["models"][0]["name"])
        self.assertNotIn(">", parsed["models"][0]["name"])
        self.assertIsNone(parsed["models"][0]["context"])
        # Bounded seen[] list.
        state = mon._speed[("strata", parsed["models"][0]["name"])]
        self.assertLessEqual(len(state["seen"]), 128)

    def test_installed_runtimes_checks_xdg_not_path(self):
        mon = self.mon
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = os.path.join(tmp, "bin")
            os.makedirs(fake_bin)
            strata_fm = os.path.join(fake_bin, "strata")
            with open(strata_fm, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(strata_fm, 0o755)
            empty_xdg = os.path.join(tmp, "xdg")
            os.makedirs(empty_xdg)
            with mock.patch.dict(os.environ, {"PATH": fake_bin, "XDG_DATA_HOME": empty_xdg, "HOME": tmp}), \
                    mock.patch.object(mon, "UNIT_DIRS", ()), \
                    mock.patch.dict(mon._installed, {"next": None, "found": {}}):
                self.assertFalse(mon.installed_runtimes()["strata"])
            os.makedirs(os.path.join(empty_xdg, "strata", "terminal"))
            with mock.patch.dict(os.environ, {"PATH": fake_bin, "XDG_DATA_HOME": empty_xdg, "HOME": tmp}), \
                    mock.patch.object(mon, "UNIT_DIRS", ()), \
                    mock.patch.dict(mon._installed, {"next": None, "found": {}}):
                self.assertTrue(mon.installed_runtimes()["strata"])

    def test_bare_engine_skips_http_and_ignores_python_module_flag(self):
        mon = self.mon
        with mock.patch.object(mon.socket, "create_connection", side_effect=AssertionError("HTTP must not be called")):
            models = mon.strata_models([("2", "strata", "strata --serve --model /m/bare.gguf")])
        self.assertEqual(models, [{"name": "bare", "state": "loaded", "context": None}])

        # python3 -m serve.server before engine must never produce "serve.server" as model name.
        procs = [
            ("1", "python3", "python3 -m serve.server --engine strata"),
            ("2", "strata", "strata --serve --model /m/real.gguf"),
        ]
        self.assertEqual(mon.strata_model_from_cmdline(procs), "real")

    def test_unnamed_strata_model_keeps_speed_history(self):
        mon = self.mon
        tel1 = {
            "instance": {"id": "inst-u"},
            "model": {"id": "", "loaded": True, "context": 8192},
            "work": {"active": 1, "slots": [{"slot": 0, "state": "decoding", "prompt_tokens": 100, "generated": 10}]},
            "rates": {"answer_tok_s": None, "output_tokens_server_counter": 100},
            "recent": [{"id": "u1", "time": 100, "output_tokens": 100, "decode_ms": 2000.0}],
        }
        tel2 = dict(tel1, rates={"answer_tok_s": None, "output_tokens_server_counter": 160})
        with mock.patch.object(mon.time, "monotonic", side_effect=[10.0, 12.0]), \
                mock.patch.object(mon, "http_json", side_effect=[tel1, tel2]):
            mon.strata_models([])
            m2 = mon.strata_models([])[0]
        self.assertEqual(m2["speed"]["count"], 1)
        self.assertAlmostEqual(m2["speed"]["avg"], 50.0)
        self.assertAlmostEqual(m2["speed"]["now"], 30.0)

    def test_snapshot_skips_strata_http_when_llamacpp_owns_port_8080(self):
        mon = self.mon
        groups = {
            "llamacpp": [("1", "llama-server", "llama-server --port 8080")],
            "strata": [("2", "python3", "python3 -m serve.server --engine strata --port 8080")],
        }
        seen_poll_flags = []

        def fake_strata_models(procs, fetch_models=None, poll_http=True):
            seen_poll_flags.append(poll_http)
            return []

        with mock.patch.object(mon, "process_table", return_value=groups), \
                mock.patch.object(mon, "_port_listened_by", return_value=False), \
                mock.patch.object(mon, "llamacpp_models", return_value=[]), \
                mock.patch.object(mon, "strata_models", side_effect=fake_strata_models), \
                mock.patch.object(mon, "clients_by_port", return_value={}), \
                mock.patch.object(mon, "installed_runtimes", return_value={}), \
                mock.patch.object(mon, "gpu_stats", return_value=None), \
                mock.patch.object(mon, "system_stats", return_value={"cpu": 0.0, "mem_used": 0, "mem_total": 1}), \
                mock.patch.object(mon, "other_gpu_apps", return_value=[]), \
                mock.patch.object(mon, "proc_ticks", return_value=0), \
                mock.patch.object(mon, "proc_pss", return_value=0), \
                mock.patch.object(mon, "proc_vram", return_value=(0, 0)):
            mon.snapshot()
        self.assertEqual(seen_poll_flags, [False])

    def test_snapshot_skips_llamacpp_http_when_strata_owns_port_8080(self):
        mon = self.mon
        groups = {
            "llamacpp": [("1", "llama-server", "llama-server --port 8080")],
            "strata": [("2", "python3", "python3 -m serve.server --engine strata --port 8080")],
        }
        llama_poll_flags = []

        def fake_llama_models(procs, fetch_models=None, poll_http=True):
            llama_poll_flags.append(poll_http)
            return []

        with mock.patch.object(mon, "process_table", return_value=groups), \
                mock.patch.object(mon, "_port_listened_by", side_effect=lambda port, pids: "2" in pids), \
                mock.patch.object(mon, "llamacpp_models", side_effect=fake_llama_models), \
                mock.patch.object(mon, "strata_models", return_value=[]), \
                mock.patch.object(mon, "clients_by_port", return_value={}), \
                mock.patch.object(mon, "installed_runtimes", return_value={}), \
                mock.patch.object(mon, "gpu_stats", return_value=None), \
                mock.patch.object(mon, "system_stats", return_value={"cpu": 0.0, "mem_used": 0, "mem_total": 1}), \
                mock.patch.object(mon, "other_gpu_apps", return_value=[]), \
                mock.patch.object(mon, "proc_ticks", return_value=0), \
                mock.patch.object(mon, "proc_pss", return_value=0), \
                mock.patch.object(mon, "proc_vram", return_value=(0, 0)):
            mon.snapshot()
        self.assertEqual(llama_poll_flags, [False])

    def test_counter_reset_keeps_new_recent_replies(self):
        mon = self.mon
        tel1 = {
            "instance": {"id": "same-inst"},
            "model": {"id": "qwen-rst", "loaded": True, "context": 8192},
            "work": {"active": 0, "slots": [{"slot": 0, "state": "idle", "held_tokens": 10}]},
            "rates": {"answer_tok_s": None, "output_tokens_server_counter": 500},
            "recent": [{"id": "old", "time": 10, "output_tokens": 50, "decode_ms": 1000.0}],
        }
        tel2 = {
            "instance": {"id": "same-inst"},
            "model": {"id": "qwen-rst", "loaded": True, "context": 8192},
            "work": {"active": 0, "slots": [{"slot": 0, "state": "idle", "held_tokens": 10}]},
            "rates": {"answer_tok_s": None, "output_tokens_server_counter": 40},
            "recent": [{"id": "new", "time": 20, "output_tokens": 40, "decode_ms": 500.0}],
        }
        with mock.patch.object(mon, "http_json", side_effect=[tel1, tel2]):
            mon.strata_models([])
            m2 = mon.strata_models([])[0]
        self.assertEqual(m2["speed"]["count"], 1)
        self.assertAlmostEqual(m2["speed"]["avg"], 80.0)

    def test_solo_path_context_uses_active_request_and_recent_fallback(self):
        mon = self.mon
        active_tel = {
            "model": {"id": "coder-iq1_m", "loaded": True, "context": 131072},
            "work": {
                "active": 1,
                "slots": [{"slot": 0, "state": "idle", "held_tokens": 0},
                          {"slot": 1, "state": "idle", "held_tokens": 0}],
                "requests": [{"id": "r1", "state": "reading", "prompt_tokens": 500, "generated": None}],
            },
            "rates": {"answer_tok_s": 89.4, "output_tokens_server_counter": 847},
            "totals": {"output_tokens": 789},
        }
        with mock.patch.object(mon, "http_json", return_value=active_tel):
            m1 = mon.strata_models([])[0]
        self.assertEqual(m1["context_used"], 558)
        self.assertTrue(m1["generating"])

        idle_tel = {
            "model": {"id": "coder-iq1_m", "loaded": True, "context": 131072},
            "work": {
                "active": 0,
                "slots": [{"slot": 0, "state": "idle", "held_tokens": 0}],
                "requests": [],
            },
            "rates": {"answer_tok_s": None, "output_tokens_server_counter": 789},
            "recent": [{"id": "r1", "prompt_tokens": 7438, "output_tokens": 381, "decode_ms": 4594.3}],
        }
        with mock.patch.object(mon, "http_json", return_value=idle_tel):
            m2 = mon.strata_models([])[0]
        self.assertEqual(m2["context_used"], 7819)
        self.assertFalse(m2["generating"])

    def test_shared_socket_inode_retains_all_pids(self):
        mon = self.mon
        tcp = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n" \
              "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 55555\n"
        with mock.patch.object(mon, "read", side_effect=lambda p: tcp if p == "/proc/net/tcp" else ""), \
             mock.patch.object(mon, "socket_owners", return_value={"55555": {"100", "200"}}):
            self.assertTrue(mon._port_listened_by(8080, {"100"}))
            self.assertTrue(mon._port_listened_by(8080, {"200"}))
            self.assertFalse(mon._port_listened_by(8080, {"300"}))


if __name__ == "__main__":
    unittest.main()
