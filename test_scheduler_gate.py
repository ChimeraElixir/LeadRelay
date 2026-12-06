"""Isolated checks of the installed Hermes scheduler (opt in with HERMES_NATIVE_ROOT)."""
import contextlib
import importlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


def _native_checks():
    class NativeChecks(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            cls.stack = contextlib.ExitStack()
            cls.addClassCleanup(cls.stack.close)
            home = os.environ["HERMES_HOME"]
            cls.stack.enter_context(patch.dict(os.environ, {"HERMES_HOME": home, "HERMES_IGNORE_USER_CONFIG": "1"}))
            cls.stack.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
            cls.stack.enter_context(patch.object(socket.socket, "connect_ex", side_effect=AssertionError("network forbidden")))
            root = str(Path(os.environ["HERMES_NATIVE_ROOT"]).resolve())
            sys.path.insert(0, root)
            cls.addClassCleanup(lambda: sys.path.remove(root))
            cls.scheduler = importlib.import_module("cron.scheduler")
            cls.prompt = importlib.import_module("cron.scheduler_prompt")
            cls.config = importlib.import_module("hermes_cli.config")
            cls.session = importlib.import_module("gateway.session_cron")
            cls.notepad = importlib.import_module("cron.notepad")
            cls.cleanup = importlib.import_module("cron.scheduler_session_cleanup")
            cls.paths = {}
            for name in ("cron.scheduler", "cron.scheduler_prompt", "cron.scheduler_script", "cron.jobs", "hermes_cli.config", "gateway.session_cron", "cron.notepad"):
                module = importlib.import_module(name)
                actual = Path(module.__file__).resolve()
                expected = Path(root).joinpath(*name.split(".")).with_suffix(".py").resolve()
                if actual != expected:
                    raise AssertionError(f"wrong source for {name}: {actual} != {expected}")
                cls.paths[name] = str(actual)
    
        def exercise(self, output, success=True, wake=False):
            s = self.scheduler
            job = {"id": "test123", "name": "synthetic", "prompt": "Handle only current READY token.",
                   "script": "synthetic.py", "no_agent": False}
            agent = Mock()
            agent.run_conversation.return_value = {"final_response": "synthetic result"}
            agent_class = Mock(return_value=agent)
            agent_class.__name__ = "SyntheticAgent"
            provider = Mock(return_value=s._CronAgentSetup(model="synthetic", runtime={}))
            sessions = Mock(return_value=None)
            script = Mock(return_value=(success, output))
            deliver = Mock(side_effect=AssertionError("delivery forbidden"))
            scope = types.SimpleNamespace(workdir=None, task_id="synthetic", enter=Mock(), exit=Mock())
            config = types.SimpleNamespace(cfg={}, model="synthetic")
            fake_module = types.ModuleType("run_agent")
            fake_module.AIAgent = agent_class
            with contextlib.ExitStack() as stack:
                def replace(obj, name, value):
                    return stack.enter_context(patch.object(obj, name, value))
                stack.enter_context(patch.dict(sys.modules, {"run_agent": fake_module}))
                owner = types.SimpleNamespace(persistence=Mock())
                replace(self.session, "current_execution", Mock(return_value=(owner, "session", job["id"], None)))
                replace(self.cleanup, "_end_suppressed_cron_session", Mock())
                replace(self.config, "require_parseable_user_config", Mock())
                replace(s, "_run_job_script_with_claim_heartbeat", script)
                replace(s, "_resolve_job_workdir", Mock(return_value=None))
                replace(s, "note_cron_skipped", Mock())
                replace(self.notepad, "render_notepad_section", Mock(return_value=""))
                replace(s, "_CronRunScope", Mock(return_value=scope))
                replace(s, "_reload_dotenv_and_publish_delivery_target", Mock())
                replace(s, "_load_cron_job_config", Mock(return_value=config))
                replace(s, "_resolve_cron_agent_setup", provider)
                replace(s, "_open_cron_session_db", sessions)
                replace(s, "_run_agent_with_watchdog", lambda a, prompt, *args, **kwargs: a.run_conversation(prompt))
                replace(s, "_write_usage_audit", Mock())
                replace(s, "_teardown_cron_agent", Mock())
                replace(s, "_deliver_result", deliver)
                result = s.run_job(job)
            self.assertEqual(script.call_count, 1)
            self.assertEqual(result[0], True, result)
            self.assertIsNone(result[3])
            deliver.assert_not_called()
            if wake:
                self.assertEqual(result[2], "synthetic result")
                self.assertIn("synthetic result", result[1])
                agent_class.assert_called_once()
                agent.run_conversation.assert_called_once()
                forwarded = agent.run_conversation.call_args.args[0]
                intro = ("The following data was collected by a pre-run script. Use it as context for your analysis."
                         if success else "The data-collection script failed. Report this to the user.")
                heading = "Script Output" if success else "Script Error"
                self.assertIn(f"## {heading}\n{intro}\n\n```\n{output}\n```\n\n{job['prompt']}", forwarded)
                provider.assert_called_once()
                sessions.assert_called_once()
            else:
                self.assertEqual(result[2], s.SILENT_MARKER)
                agent_class.assert_not_called()
                agent.run_conversation.assert_not_called()
                provider.assert_not_called()
                sessions.assert_not_called()
            return result
    
        def test_literal_false_is_silent_before_agent_for_ready_and_blocked(self):
            for status in ("TIXSELLER_CONTEXT_READY", "TIXSELLER_CONTEXT_BLOCKED"):
                with self.subTest(status=status):
                    result = self.exercise('{"status":"' + status + '","wakeAgent":false}')
                    self.assertIn("agent skipped", result[1])
    
        def test_final_nonempty_line_and_true_ready(self):
            self.exercise('debug\n{"wakeAgent":false}\n \n')
            self.exercise('{"status":"TIXSELLER_CONTEXT_READY","token":"synthetic-valid","wakeAgent":true}', wake=True)
    
        def test_fallbacks_and_empty_output(self):
            cases = [
                (True, '{"wakeAgent":false}\ndebug'),
                (True, '{\n  "wakeAgent": false\n}'),
                (True, '{"wakeAgent":"false"}'),
                (True, '{"wakeAgent":0}'),
                (True, '{"status":"READY"}'),
                (True, '{malformed'),
                (False, '{"wakeAgent":false}'),
            ]
            for success, output in cases:
                with self.subTest(success=success, output=output):
                    self.assertTrue(self.prompt._parse_wake_gate(output) or not success)
                    self.exercise(output, success=success, wake=True)
            # Parser says wake, but prompt assembly separately suppresses successful empty stdout.
            self.assertTrue(self.prompt._parse_wake_gate(""))
            self.exercise("")
            self.exercise("", success=False, wake=True)
    return NativeChecks


NATIVE_CASES = (
    "test_literal_false_is_silent_before_agent_for_ready_and_blocked",
    "test_final_nonempty_line_and_true_ready",
    "test_fallbacks_and_empty_output",
)
NATIVE_MODULES = ("cron.scheduler", "cron.scheduler_prompt", "cron.scheduler_script", "cron.jobs",
                  "hermes_cli.config", "gateway.session_cron", "cron.notepad")


@unittest.skipUnless(os.environ.get("HERMES_NATIVE_ROOT"),
                     "set HERMES_NATIVE_ROOT and use the installed Hermes Python to run native checks")
class NativeSchedulerGateTests(unittest.TestCase):
    def run_native(self, case):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HERMES_HOME=home, HERMES_IGNORE_USER_CONFIG="1")
            completed = subprocess.run(
                [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--native-child", case],
                capture_output=True, text=True, timeout=60, check=False, env=env,
            )
        self.assertEqual(completed.returncode, 0, "native child failed or timed out")
        try:
            report = json.loads(completed.stdout)
        except (ValueError, TypeError):
            self.fail("native child did not return a valid report")
        self.assertEqual((report.get("tests"), report.get("errors"), report.get("failures"), report.get("skips")),
                         (1, 0, 0, 0))
        root = Path(os.environ["HERMES_NATIVE_ROOT"]).resolve()
        self.assertEqual(report.get("paths"), {
            name: str(root.joinpath(*name.split(".")).with_suffix(".py").resolve()) for name in NATIVE_MODULES
        })

    def test_literal_false_is_silent_before_agent_for_ready_and_blocked(self):
        self.run_native(NATIVE_CASES[0])

    def test_final_nonempty_line_and_true_ready(self):
        self.run_native(NATIVE_CASES[1])

    def test_fallbacks_and_empty_output(self):
        self.run_native(NATIVE_CASES[2])

@unittest.skipUnless(os.environ.get("HERMES_NATIVE_ROOT"), "native interpreter required")
class NativeIsolationTests(unittest.TestCase):
    def test_native_suite_preserves_parent_state(self):
        before_modules = dict(sys.modules)
        before_env = dict(os.environ)
        before_path = list(sys.path)
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(NativeSchedulerGateTests).run(result)
        self.assertEqual(result.testsRun, 3)
        self.assertTrue(result.wasSuccessful(), (result.errors, result.failures))
        self.assertEqual(result.skipped, [])
        self.assertEqual(dict(os.environ), before_env)
        for name in ("cron", "hermes_cli", "gateway", *NATIVE_MODULES):
            self.assertIs(sys.modules.get(name), before_modules.get(name), name)
        self.assertEqual(sys.path, before_path)

    def test_foreign_preloaded_scheduler_is_preserved_and_not_used(self):
        # A real foreign module, deliberately cached under the scheduler name.
        with patch.dict(sys.modules, {"cron.scheduler": json}):
            before_modules = dict(sys.modules)
            before_env, before_path = dict(os.environ), list(sys.path)
            result = unittest.TestResult()
            NativeSchedulerGateTests(NATIVE_CASES[1]).run(result)
            self.assertEqual(result.testsRun, 1)
            self.assertTrue(result.wasSuccessful(), (result.errors, result.failures))
            self.assertEqual(result.skipped, [])
            for name in ("cron", "hermes_cli", "gateway", *NATIVE_MODULES):
                self.assertIs(sys.modules.get(name), before_modules.get(name), name)
            self.assertIs(sys.modules["cron.scheduler"], json)
            self.assertEqual(dict(os.environ), before_env)
            self.assertEqual(sys.path, before_path)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--native-child":
    if sys.argv[2] not in NATIVE_CASES:
        raise SystemExit(2)
    checks = _native_checks()
    result = unittest.TestResult()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        unittest.TestSuite([checks(sys.argv[2])]).run(result)
    print(json.dumps({"tests": result.testsRun, "errors": len(result.errors),
                      "failures": len(result.failures), "skips": len(result.skipped),
                      "paths": getattr(checks, "paths", {})}))
    raise SystemExit(0 if result.wasSuccessful() and not result.skipped else 1)
