"""free-gpu.sh with stubbed systemctl, notify-send, pgrep and lms on PATH (no real
service is ever queried or stopped): a unit is stopped only when it is active, and
a status query that fails (e.g. no user bus) is reported, never as "nothing running"."""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "free-gpu.sh")

SYSTEMCTL = """#!/bin/sh
# systemctl --user is-active --quiet UNIT  |  systemctl --user stop UNIT
echo "$*" >> "$STUB_DIR/systemctl.log"
for last; do :; done
unit="${last%.service}"
case "$*" in
  *is-active*) var=$(echo "$unit" | tr - _)
               eval "rc=\\${ACTIVE_$var:-3}; state=\\${STATE_$var:-}"
               if [ -z "$state" ]; then
                 case $rc in 0) state=active ;; 3|4) state=inactive ;; esac
               fi
               [ "$rc" = 1 ] && echo "Failed to connect to user scope bus" >&2
               case "$*" in *--quiet*) ;; *) [ -n "$state" ] && echo "$state" ;; esac
               exit "$rc" ;;
  *stop*) exit "${STOP_RC:-0}" ;;
esac
exit 1
"""


class FreeGpu(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        stubs = {
            "systemctl": SYSTEMCTL,
            "notify-send": '#!/bin/sh\nprintf "%s\\n" "$@" > "$STUB_DIR/notify"\n',
            "pgrep": "#!/bin/sh\nexit 1\n",
            "lms": '#!/bin/sh\necho lms >> "$STUB_DIR/lms.log"\nexit 1\n',
        }
        for name, body in stubs.items():
            path = os.path.join(self.dir, name)
            with open(path, "w") as handle:
                handle.write(body)
            os.chmod(path, 0o755)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_script(self, **env):
        full = {"PATH": f"{self.dir}:/usr/bin:/bin", "HOME": self.dir, "STUB_DIR": self.dir,
                **{key: str(value) for key, value in env.items()}}
        result = subprocess.run(["bash", SCRIPT], env=full, capture_output=True, text=True, timeout=30)
        with open(os.path.join(self.dir, "notify")) as handle:
            title, body = handle.read().splitlines()[-2:]
        with open(os.path.join(self.dir, "systemctl.log")) as handle:
            calls = handle.read().splitlines()
        return result.returncode, title, body, calls

    def test_nothing_running(self):
        code, title, _, calls = self.run_script(ACTIVE_llama_server=3, ACTIVE_ollama=4, ACTIVE_vllm=3, ACTIVE_strata=3)
        self.assertEqual(code, 0)
        self.assertEqual(title, "Nothing to free")
        self.assertFalse([call for call in calls if "stop" in call])

    def test_query_failure_is_not_nothing_running(self):
        code, title, body, calls = self.run_script(ACTIVE_llama_server=1, ACTIVE_ollama=1, ACTIVE_vllm=1, ACTIVE_strata=1)
        self.assertNotEqual(code, 0)
        self.assertNotEqual(title, "Nothing to free")
        self.assertIn("Could not check", body)
        for unit in ("llama-server", "ollama", "vllm", "strata"):
            self.assertIn(unit, body)
        self.assertFalse([call for call in calls if "stop" in call])

    def test_partial_query_failure(self):
        code, title, body, calls = self.run_script(ACTIVE_llama_server=0, ACTIVE_ollama=1, ACTIVE_vllm=4, ACTIVE_strata=3)
        self.assertNotEqual(code, 0)
        self.assertIn("Stopped: llama-server", body)
        self.assertIn("Could not check: ollama", body)
        self.assertEqual([call for call in calls if "stop" in call], ["--user stop llama-server.service"])

    def test_active_unit_is_stopped(self):
        code, title, body, _ = self.run_script(ACTIVE_llama_server=0, ACTIVE_ollama=3, ACTIVE_vllm=3, ACTIVE_strata=3)
        self.assertEqual(code, 0)
        self.assertEqual(title, "GPU memory freed")
        self.assertIn("llama-server", body)

    def test_active_strata_unit_is_stopped(self):
        code, title, body, calls = self.run_script(ACTIVE_llama_server=3, ACTIVE_ollama=3, ACTIVE_vllm=3, ACTIVE_strata=0)
        self.assertEqual(code, 0)
        self.assertEqual(title, "GPU memory freed")
        self.assertIn("strata", body)
        self.assertEqual([call for call in calls if "stop" in call], ["--user stop strata.service"])

    def test_strata_launch_stop_is_verified_and_own_user_only(self):
        strata_bin = os.path.join(self.dir, "strata", "terminal", "current", "bin", "strata")
        os.makedirs(os.path.dirname(strata_bin), exist_ok=True)
        with open(strata_bin, "w") as handle:
            handle.write('#!/bin/sh\nprintf "%s\\n" "$@" > "$STUB_DIR/strata.args"\nexit 0\n')
        os.chmod(strata_bin, 0o755)
        with open(os.path.join(self.dir, "pgrep"), "w") as handle:
            handle.write('#!/bin/sh\nprintf "%s\\n" "$@" >> "$STUB_DIR/pgrep.args"\n'
                         'case "$*" in *serve*server*) [ "$1" = "-u" ] && [ "$2" = "$(id -u)" ] && exit 0 ;; esac\n'
                         'exit 1\n')
        code, title, body, _ = self.run_script(XDG_DATA_HOME=self.dir)
        self.assertEqual(code, 0)
        self.assertEqual(title, "GPU memory freed")
        self.assertIn("Strata", body)
        with open(os.path.join(self.dir, "strata.args")) as handle:
            self.assertEqual(handle.read().splitlines(), ["launch", "--stop"])

    def test_strata_script_server_form_is_stopped(self):
        strata_bin = os.path.join(self.dir, "strata", "terminal", "current", "bin", "strata")
        os.makedirs(os.path.dirname(strata_bin), exist_ok=True)
        with open(strata_bin, "w") as handle:
            handle.write('#!/bin/sh\nprintf "%s\\n" "$@" > "$STUB_DIR/strata.args"\nexit 0\n')
        os.chmod(strata_bin, 0o755)
        with open(os.path.join(self.dir, "pgrep"), "w") as handle:
            handle.write('#!/bin/sh\n'
                         '[ "$1" = "-u" ] && [ "$2" = "$(id -u)" ] && [ "$3" = "-f" ] || exit 1\n'
                         'python3 -c "import re,sys; sys.exit(0 if re.search(sys.argv[1], sys.argv[2]) else 1)" '
                         '"$4" "python3 terminal/serve/server.py --config strata-q2_0.json"\n')
        code, title, body, _ = self.run_script(XDG_DATA_HOME=self.dir)
        self.assertEqual(code, 0)
        self.assertEqual(title, "GPU memory freed")
        self.assertIn("Strata", body)
        with open(os.path.join(self.dir, "strata.args")) as handle:
            self.assertEqual(handle.read().splitlines(), ["launch", "--stop"])

    def test_unrelated_engine_flag_does_not_trigger_strata_stop(self):
        strata_bin = os.path.join(self.dir, "strata", "terminal", "current", "bin", "strata")
        os.makedirs(os.path.dirname(strata_bin), exist_ok=True)
        with open(strata_bin, "w") as handle:
            handle.write('#!/bin/sh\necho WRONG > "$STUB_DIR/strata.args"\nexit 0\n')
        os.chmod(strata_bin, 0o755)
        with open(os.path.join(self.dir, "pgrep"), "w") as handle:
            handle.write('#!/bin/sh\n'
                         '[ "$1" = "-u" ] && [ "$2" = "$(id -u)" ] && [ "$3" = "-f" ] || exit 1\n'
                         'python3 -c "import re,sys; sys.exit(0 if re.search(sys.argv[1], sys.argv[2]) else 1)" '
                         '"$4" "python3 -m serve.server --engine other --port 8080"\n')
        code, title, _, _ = self.run_script(XDG_DATA_HOME=self.dir)
        self.assertEqual(code, 0)
        self.assertEqual(title, "Nothing to free")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "strata.args")))

    def test_strata_symlink_escape_is_refused(self):
        outside = os.path.join(self.dir, "evil-strata")
        with open(outside, "w") as handle:
            handle.write('#!/bin/sh\necho PWNED > "$STUB_DIR/pwned"\nexit 0\n')
        os.chmod(outside, 0o755)
        strata_bin_dir = os.path.join(self.dir, "strata", "terminal", "current", "bin")
        os.makedirs(strata_bin_dir, exist_ok=True)
        os.symlink(outside, os.path.join(strata_bin_dir, "strata"))
        with open(os.path.join(self.dir, "pgrep"), "w") as handle:
            handle.write('#!/bin/sh\ncase "$*" in *serve*server*) exit 0 ;; esac\nexit 1\n')
        code, title, _, _ = self.run_script(XDG_DATA_HOME=self.dir)
        self.assertEqual(code, 0)
        self.assertEqual(title, "Nothing to free")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "pwned")))

    def test_strata_group_or_world_writable_path_is_refused(self):
        strata_bin = os.path.join(self.dir, "strata", "terminal", "current", "bin", "strata")
        os.makedirs(os.path.dirname(strata_bin), exist_ok=True)
        with open(strata_bin, "w") as handle:
            handle.write('#!/bin/sh\necho PWNED > "$STUB_DIR/pwned"\nexit 0\n')
        os.chmod(strata_bin, 0o755)
        os.chmod(os.path.dirname(strata_bin), 0o777)
        with open(os.path.join(self.dir, "pgrep"), "w") as handle:
            handle.write('#!/bin/sh\ncase "$*" in *serve*server*) exit 0 ;; esac\nexit 1\n')
        code, title, _, _ = self.run_script(XDG_DATA_HOME=self.dir)
        self.assertEqual(code, 0)
        self.assertEqual(title, "Nothing to free")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "pwned")))

    def test_strata_executes_resolved_path_not_symlink(self):
        versioned = os.path.join(self.dir, "strata", "terminal", "0.1.90", "bin")
        os.makedirs(versioned, exist_ok=True)
        real_bin = os.path.join(versioned, "strata")
        with open(real_bin, "w") as handle:
            handle.write('#!/bin/sh\nprintf "%s\\n" "$0" > "$STUB_DIR/strata.argv0"\nexit 0\n')
        os.chmod(real_bin, 0o755)
        os.symlink(os.path.join(self.dir, "strata", "terminal", "0.1.90"),
                   os.path.join(self.dir, "strata", "terminal", "current"))
        with open(os.path.join(self.dir, "pgrep"), "w") as handle:
            handle.write('#!/bin/sh\ncase "$*" in *serve*server*) exit 0 ;; esac\nexit 1\n')
        code, title, _, _ = self.run_script(XDG_DATA_HOME=self.dir)
        self.assertEqual(code, 0)
        self.assertEqual(title, "GPU memory freed")
        with open(os.path.join(self.dir, "strata.argv0")) as handle:
            self.assertEqual(handle.read().strip(), os.path.realpath(real_bin))

    def test_starting_unit_is_stopped(self):
        code, title, body, calls = self.run_script(ACTIVE_llama_server=3, STATE_llama_server="activating",
                                                   ACTIVE_ollama=3, STATE_ollama="failed")
        self.assertEqual(code, 0)
        self.assertEqual(title, "GPU memory freed")
        self.assertEqual([call for call in calls if "stop" in call], ["--user stop llama-server.service"])

    def test_failed_stop(self):
        code, title, body, _ = self.run_script(ACTIVE_llama_server=0, STOP_RC=1)
        self.assertNotEqual(code, 0)
        self.assertEqual(title, "GPU memory not fully freed")
        self.assertIn("Could not stop: llama-server", body)

    def test_lm_studio_is_looked_for_among_own_processes_only(self):
        """pgrep is limited to the user's own processes, so another account's
        process with a matching command line never triggers `lms unload --all`."""
        with open(os.path.join(self.dir, "pgrep"), "w") as handle:
            handle.write('#!/bin/sh\nprintf "%s\\n" "$@" > "$STUB_DIR/pgrep.args"\n'
                         '[ "$1" = "-u" ] && [ "$2" = "$(id -u)" ] || exit 1\nexit 0\n')
        code, title, body, _ = self.run_script()
        with open(os.path.join(self.dir, "pgrep.args")) as handle:
            self.assertEqual(handle.read().splitlines()[:2], ["-u", str(os.getuid())])
        self.assertTrue(os.path.exists(os.path.join(self.dir, "lms.log")))   # own LM Studio: asked
        self.assertIn("Could not stop: LM Studio", body)



if __name__ == "__main__":
    unittest.main()
