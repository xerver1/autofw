"""隔离的运行时回归。只对临时副本读写，设备与子进程启动用替身。"""
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
TEMP = tempfile.TemporaryDirectory()
BASE = Path(TEMP.name)
for folder in ("core", "gui", "adapters"):
    shutil.copytree(ROOT / folder, BASE / folder,
                    ignore=shutil.ignore_patterns("__pycache__", "templates"))
sys.path[:0] = [str(BASE), str(BASE / "gui")]
import server
from core import failures, flow_engine, flow_pipeline
from core.flow_executor import FlowDeviceExecutor
from core.run_config import snapshot
from core.storage import atomic_json, tail

STATE = BASE / "state"
PKG = "com.android.settings"
assert Path(server.BASE) == Path(failures.BASE) == Path(flow_pipeline.BASE) == BASE


def tearDownModule():
    logging.shutdown()
    TEMP.cleanup()


class Runtime(unittest.TestCase):
    def setUp(self):
        self.config = BASE / "pipeline.json"
        self.config.write_bytes((ROOT / "pipeline.json").read_bytes())
        self.cfg = STATE / "pipeline_cfg.json"
        self.cfg.unlink(missing_ok=True)
        self.flow_dir = STATE / "flows" / PKG
        self.flow_dir.mkdir(exist_ok=True, parents=True)
        for name in ("main", "meta"):
            shutil.copyfile(ROOT / f"examples/{PKG}__{name}.json", self.flow_dir / f"{name}.json")
        for name in ("flow_resume.json", "failures.json", "failures_archive.json"):
            (STATE / name).unlink(missing_ok=True)
        server.proc = server._flow_runner = server._run_all = server._rec_session = None

    def test_snapshot_and_failed_launch(self):
        orig = self.config.read_bytes()
        atomic_json(self.cfg, {"apps": [{"pkg": "new"}, {"pkg": PKG}]})
        a, mode = snapshot(BASE, STATE)
        b, _ = snapshot(BASE, STATE)
        self.assertEqual(mode, "flow")
        self.assertNotEqual(a, b)
        entries = json.loads(a.read_text(encoding="utf-8"))["pipeline"]
        self.assertEqual([e["app"] for e in entries], ["new", PKG])
        self.assertEqual(entries[1]["tasks"], ["main"])
        with patch("server.subprocess.Popen") as popen:
            with patch("core.run_config.atomic_json", side_effect=PermissionError):
                self.assertFalse(server.start_pipeline()["ok"])
            for bad in ('{', 'null', '{}', '{"apps":[{"pkg":"x","enabled":false}]}'):
                self.cfg.write_text(bad)
                self.assertFalse(server.start_pipeline()["ok"])
            popen.assert_not_called()
        self.assertEqual(self.config.read_bytes(), orig)

    def test_simultaneous_launch(self):
        proc = Mock(pid=22)
        proc.poll.return_value = None
        with patch("server.subprocess.Popen", return_value=proc) as launch:
            with ThreadPoolExecutor(max_workers=4) as pool:
                outcomes = list(pool.map(lambda _: server.start_pipeline()["ok"], range(4)))
            self.assertEqual(sum(outcomes), 1)
            launch.assert_called_once()
            self.assertFalse(server.flow_run(PKG, mock=True)["ok"])
            self.assertFalse(server.run_all_start(PKG)["ok"])
            self.assertFalse(server.record_start()["ok"])

    def test_batch_maintenance(self):
        tasks = [{"id": tid, "name": tid, "always_run": tid == "cleanup"}
                 for tid in ("main", "ordinary", "cleanup")]
        session = {"running": True, "done": [], "phase": "stamina_wait"}
        server._run_all = session
        self.assertTrue(server.flow_run_status()["paused"])
        flow = server.task_load(PKG, "main")
        with patch("server.task_load", return_value=flow), patch.object(flow_engine, "FlowRunner") as runner:
            runner.return_value.run.side_effect = [{"status": "maintenance"}, {"status": "ok"}]
            server._run_all_worker(PKG, tasks, session)
            self.assertEqual(runner.return_value.run.call_count, 2)
        self.assertEqual([item["status"] for item in session["done"]], ["blocked", "blocked", "ok"])
        self.assertEqual(failures.list_all()["pending"], 2)

    def test_explicit_resume(self):
        for tid in ("second", "final"):
            shutil.copyfile(self.flow_dir / "main.json", self.flow_dir / (tid + ".json"))
        atomic_json(self.flow_dir / "meta.json", {"tasks": [
            dict(id=tid, name=tid, order=i, always_run=tid == "second")
            for i, tid in enumerate(("main", "second", "final"))]})
        calls = []

        def execute(obj, pkg, task, app_state):
            calls.append(task["id"])
            if len(calls) == 3:
                raise KeyboardInterrupt()
            obj._checkpoint.complete(obj._task_key)

        def run(resume):
            pipeline = flow_pipeline.FlowPipeline(self.config, device=Mock(), resume=resume)
            pipeline.run()

        with patch.object(flow_pipeline.FlowPipeline, "_run_task", execute):
            with self.assertRaises(KeyboardInterrupt):
                run(False)
            main = self.flow_dir / "main.json"
            orig = main.read_bytes()
            main.write_bytes(orig + b"\n")
            with self.assertRaisesRegex(ValueError, "配置或脚本已改变"):
                run(True)
            main.write_bytes(orig)
            run(True)
            self.assertEqual(calls, ["main", "second", "final", "second", "final"])
            self.assertFalse((STATE / "flow_resume.json").exists())
            run(False)
            self.assertEqual(calls[-3:], ["main", "second", "final"])

    def test_cross_process_ledger(self):
        fid = failures.add_failure("app", ["t"], "reason")
        command = ("from core.failures import add_failure\n"
                   "for i in range(12): add_failure('app', [str(i)], 'test')")
        writers = [subprocess.Popen([sys.executable, "-c", command], cwd=BASE) for _ in range(3)]
        failures.mark(fid, "handled")
        for process in writers:
            self.assertEqual(process.wait(timeout=20), 0)
        self.assertEqual(failures.list_all()["pending"], 36)
        with patch.object(failures, "atomic_json", side_effect=OSError):
            with self.assertRaises(OSError):
                failures.archive()
        self.assertEqual(len(failures.load()), 37)
        self.assertEqual(failures.archive(), 37)
        self.assertEqual(failures.load(), [])

    def test_legacy_and_broken_json(self):
        flow = server.task_load(PKG, "main")
        flow.update(version="legacy", sentinel={"keep": 42})
        path = Path(flow_engine._flow_path(PKG))
        atomic_json(path, flow)
        self.assertTrue(flow_engine.save_flow(PKG, dict(flow, expected_version="legacy"))["ok"])
        self.assertEqual(flow_engine.load_flow(PKG)["sentinel"], flow["sentinel"])
        self.assertFalse(flow_engine.save_flow(PKG, dict(flow, expected_version="legacy"))["ok"])
        (self.flow_dir / "main.json").write_bytes(b"{")
        self.assertFalse(server.task_save(PKG, "main", flow)["ok"])
        self.assertEqual((self.flow_dir / "main.json").read_bytes(), b"{")

    def test_tail(self):
        path = BASE / "events"
        path.write_text("行一\n" + "行二" * 2000 + "\n行三\n", encoding="utf-8")
        self.assertEqual(tail(path, 2), ["行二" * 2000, "行三"])
        self.assertTrue(tail(path, 2, 80)[0].startswith("…"))
        path.write_bytes(b"")
        self.assertEqual(tail(path), [])

    def test_dsl_executor(self):
        source = r"""
        const d = require('./gui/dsl_parser'), g = require('./gui/dsl_to_flow');
        const lines=d.mergeContinuedLines(d.stripComments('main\nclick (100, 200)\ndelay 2s\nlog "ok"\nend main')).lines;
        const ast=d.parseProgram(d.tokenize(lines));
        process.stdout.write(JSON.stringify(g.buildFlow(ast)));
        """
        flow = json.loads(subprocess.check_output(["node", "-e", source], cwd=BASE))
        self.assertFalse([i for i in flow_engine.validate_flow(flow) if i["level"] == "error"])
        dev = Mock()
        dev.screencap.return_value = None
        executor = FlowDeviceExecutor(device=dev, package=PKG)
        actions = [n for n in flow["graph"]["nodes"] if n["type"] == "action"]
        with patch("time.sleep") as sleep:
            for node in actions:
                self.assertTrue(executor.execute_action(node, {}))
            sleep.assert_called_with(2.0)
        dev.tap.assert_called_once_with(100, 200)
        dev.set_package.assert_called_with(PKG)
        actions[0]["config"].pop("action")
        self.assertTrue(any(i["level"] == "error" for i in flow_engine.validate_flow(flow)))

    def test_flow_pipeline_end_to_end(self):
        # 使用实际调度和执行器，仅将底层设备换成替身。
        flow = server.task_load(PKG, "main")
        nodes = flow["graph"]["nodes"]
        nodes[1]["config"] = {"action": "adb_tap 21 34"}
        nodes[5]["config"] = {"action": "wait 10"}
        atomic_json(self.flow_dir / "main.json", flow)
        dev = Mock()
        dev.screencap.return_value = None
        pipeline = flow_pipeline.FlowPipeline(self.config, device=dev)
        with patch("time.sleep"):
            pipeline.run()
        dev.tap.assert_called_once_with(21, 34)
        self.assertEqual(pipeline.progress["done"], 1)
        self.assertFalse((STATE / "flow_resume.json").exists())
        self.assertEqual(flow_engine.list_run_logs(PKG)[0]["status"], "ok")

    def test_dependency_stamp(self):
        from check_deps import check
        (BASE / ".venv").mkdir(exist_ok=True)
        manifest = BASE / "requirements.txt"
        manifest.write_bytes((ROOT / "requirements.txt").read_bytes())
        self.assertFalse(check(BASE))
        self.assertTrue(check(BASE, record=True))
        self.assertTrue(check(BASE))
        manifest.write_bytes(b"new version")
        self.assertFalse(check(BASE))

    def test_device_settings(self):
        env = dict(os.environ, ADB_ADDR="127.0.0.1:19999", AUTOFW_VM_INDEX="2")
        source = """from gui import server
from core import device, gate
assert server.ADB_ADDR == gate.ADDR == device.EmulatorDevice().addr == '127.0.0.1:19999'
assert gate.VM_INDEX == server.VM_INDEX == 2
"""
        subprocess.run([sys.executable, "-c", source], cwd=BASE, env=env, check=True)


if __name__ == "__main__":
    unittest.main()
