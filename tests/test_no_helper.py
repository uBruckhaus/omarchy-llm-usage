"""The collector never starts another program (marketplace review #16511).

Up to 0.7.3 it ran llama-fit-params from the directory of the monitored
llama-server's executable to project the context's VRAM. That directory is
chosen by whoever started the server, so since 0.7.4 the projection is gone
and the collector only reads /proc, sysfs and the runtimes' local HTTP APIs.
"""
import ast
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "llm-monitor.py")
spec = importlib.util.spec_from_file_location("llm_monitor_no_helper", SCRIPT)
mon = importlib.util.module_from_spec(spec)
sys.modules["llm_monitor_no_helper"] = mon
spec.loader.exec_module(mon)

# Every way the standard library offers to start a program.
STARTERS = {"system", "popen", "fork", "forkpty", "posix_spawn", "posix_spawnp",
            "execv", "execve", "execl", "execle", "execlp", "execlpe", "execvp", "execvpe",
            "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe"}


class NoProgramIsStarted(unittest.TestCase):
    def test_source_has_no_way_to_start_a_program(self):
        with open(SCRIPT, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                names = {(node.module or "").split(".")[0]} | {alias.name for alias in node.names}
            else:
                names = set()
            self.assertFalse(names & {"subprocess", "pty", "multiprocessing", "asyncio"}, names)
            self.assertFalse(names & STARTERS, names)
            if isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, STARTERS, f"line {node.lineno}: .{node.attr}")
        for gone in ("context_memory", "run_helper", "helper_argv"):
            self.assertFalse(hasattr(mon, gone), gone)

    def test_a_program_next_to_the_server_is_never_run(self):
        """A trusted llama-server whose directory holds an executable
        llama-fit-params: a full llama.cpp look neither runs it nor tries to."""
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "ran")
            for name in ("llama-server", "llama-fit-params"):
                path = os.path.join(tmp, name)
                with open(path, "w") as handle:
                    handle.write(f'#!/bin/sh\ntouch "{marker}"\n')
                os.chmod(path, 0o755)
            real_readlink = os.readlink

            def readlink(path, *args, **kwargs):
                if path == "/proc/4242/exe":
                    return os.path.join(tmp, "llama-server")
                return real_readlink(path, *args, **kwargs)

            def refuse(*_a, **_k):
                raise AssertionError("the collector started a program")

            rows = [{"id": "gemma", "status": {"value": "loaded",
                                               "args": ["llama-server", "-m", "/m/gemma.gguf", "-c", "4096"]}}]

            def http_json(_port, path, *_a, **_k):
                if path.startswith("/models"):
                    return {"data": rows}
                return [{"n_ctx": 4096, "n_prompt_tokens": 100, "is_processing": False}]

            patches = [mock.patch.object(mon, "http_json", http_json),
                       mock.patch.object(mon, "prometheus", lambda *_a, **_k: {}),
                       mock.patch.object(mon, "server_for", lambda _p, _a: 4242),
                       mock.patch.object(mon, "trusted", lambda _pid: True),
                       mock.patch.object(mon, "cpu_ticks", lambda _pid: 1),
                       mock.patch.object(mon, "written", lambda _pid: 0),
                       mock.patch.object(os, "readlink", readlink),
                       mock.patch.object(subprocess, "Popen", refuse)]
            patches += [mock.patch.object(os, name, refuse) for name in STARTERS if hasattr(os, name)]
            for patch in patches:
                patch.start()
            try:
                models = mon.llamacpp_server_models([(4242, "llama-server", "llama-server")])
            finally:
                for patch in reversed(patches):
                    patch.stop()
            self.assertEqual(models[0]["context"], 4096)
            self.assertNotIn("context_memory", models[0])
            self.assertFalse(os.path.exists(marker))


if __name__ == "__main__":
    unittest.main()
