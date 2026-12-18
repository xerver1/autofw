"""新版控制台端到端验收，使用临时数据和本地端口，不访问设备。

安装开发依赖后运行 python gui/test_console.py。
测试进程需要 playwright 和 Chromium（系统 chromium 或 playwright install chromium）。
服务端使用项目 .venv 或当前 Python，依赖见 requirements.txt。
"""
from contextlib import contextmanager
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
PKG = "com.example.demo"
APP = {"pkg": PKG, "name": "示例应用"}
TASKS = "/api/apps/tasks/" + PKG

# 真实的 HTTP 服务、任务元数据和失败台账。设备探测、运行控制在浏览器端模拟。
BOOT = """
import sys
sys.path.insert(0, "gui")
import server
server.get_mumu_status = lambda: {}
server._extract_apk_icon = lambda pkg: None
httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
print(httpd.server_port, flush=True)
httpd.serve_forever()
"""


@contextmanager
def isolated_server(seed=None):
    python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    with tempfile.TemporaryDirectory() as temp:
        for name in ("core", "gui", "adapters"):
            shutil.copytree(ROOT / name, Path(temp) / name,
                            ignore=shutil.ignore_patterns("__pycache__", "templates"))
        if seed:
            seed(Path(temp))
        proc = subprocess.Popen([str(python) if python.exists() else sys.executable, "-c", BOOT],
                                cwd=temp, stdout=subprocess.PIPE, text=True)
        try:
            port = int(proc.stdout.readline())
            yield f"http://127.0.0.1:{port}"
        finally:
            proc.terminate()
            proc.wait(timeout=10)


class Device:
    def __init__(self):
        self.mumu = {"installed": True, "running": False}
        self.status = {"running": False, "mumu": self.mumu, "print_tail": ["打印测试"],
                       "log_tail": ["12:30:00 INFO 成功", "12:30:01 ERROR 失败"]}
        self.session = {"running": False}
        self.calls = []

    def route(self, route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/api/status":
            return route.fulfill(json=self.status)
        if path == "/api/overview":
            return route.fulfill(json={"mumu": self.mumu})
        if path == "/api/scan_device_apps":
            return route.fulfill(json={"apps": [APP, {"pkg": "com.example.other", "name": "另一个应用"}]})
        if path == "/api/flows/runstatus":
            return route.fulfill(json=self.session)
        if req.method != "POST" or path.startswith(("/api/pipeline/", "/api/apps/", "/api/failures/")):
            return route.continue_()
        self.calls.append(path)
        if path == "/api/mumu/start":
            self.mumu.update(running=True, android_started=True)
        elif path == "/api/mumu/adb_connect":
            self.mumu.update(adb_ok=True)
        elif path == "/api/mumu/stop":
            self.mumu.update(running=False, android_started=False, adb_ok=False)
        elif path == "/api/start":
            self.status.update(running=True, live={"phase": "task", "running": True, "pkg": PKG,
                "node_name": "等待节点", "task_id": "main", "task_name": "主任务", "prog": {"done": 1, "total": 4}})
        elif path == "/api/stop":
            self.status.update(running=False, live={})
        elif path == f"/api/flows/{PKG}/run-all":
            self.session.update(running=True, mode="run_all", pkg=PKG, total=2,
                                task_id=req.post_data_json.get("from_task", "main"), done=[])
        elif path == "/api/flows/stop":
            self.session = {"running": False}
        elif path == "/api/flows/pause":
            state = self.status if self.status["running"] else self.session
            state["paused"] = not state.get("paused")
        else:
            return route.fulfill(status=400, json={"error": path})
        route.fulfill(json={"ok": True})


def check_layout(p):
    for w, h in [(1920, 1080), (1366, 768), (1024, 768), (800, 800), (390, 844), (320, 640)]:
        p.set_viewport_size({"width": w, "height": h})
        expect(p.locator(".classic")).to_be_in_viewport()
        assert p.evaluate("document.documentElement.scrollWidth <= innerWidth"), w
        assert p.evaluate("""() => [...document.querySelectorAll('button svg,.ok svg')]
                      .every(i => i.getBoundingClientRect().width < 40)"""), w
        if w == 1366:
            expect(p.locator(".app-run-btn").first).to_be_in_viewport()
            expect(p.locator("#mumuState")).to_be_in_viewport()
        if w < 1000:
            for tab in ("issues", "logs", "apps"):
                p.click(f'[data-view="{tab}"]')
                expect(p.locator("#" + tab)).to_be_visible()
                assert p.evaluate("document.documentElement.scrollWidth <= innerWidth"), (w, tab)
    p.set_viewport_size({"width": 1366, "height": 768})
    print("PASS six viewports, narrow tabs, first screen")


def check_apps(p, url):
    expect(p.locator("#appEmpty")).to_be_visible()
    p.click("#btnScanApps")
    p.fill("#scanSearch", "示例")
    expect(p.locator(".scan-item:visible")).to_have_count(1)
    p.check(".scan-item:visible input")
    p.click("#scanAddBtn")
    expect(p.locator(".app-name")).to_have_text(APP["name"])
    p.click(".caret-btn")
    p.click(".add-btn")
    p.fill(".add-input", "每日签到")
    p.press(".add-input", "Enter")
    expect(p.locator(".task-row")).to_have_count(2)
    p.click('[data-id="task2"] .more-btn')
    legacy = p.locator('[data-id="task2"] .legacy-link')
    expect(legacy).to_be_visible()
    assert "task=task2&classic=1&from=new" in legacy.get_attribute("href")
    p.keyboard.press("Escape")
    p.click('[data-id="task2"] .rename-op')
    p.fill(".rename-input", "领取奖励")
    p.evaluate("refresh(true)")
    p.press(".rename-input", "Enter")
    expect(p.locator('[data-id="task2"] .task-name')).to_have_text("领取奖励")
    p.click(".caret-btn")
    p.fill("#appSearch", "领取")
    expect(p.locator(".task-row:visible")).to_have_count(1)
    expect(p.locator(".task-toolbar")).to_be_hidden()
    p.fill("#appSearch", "")
    p.click(".caret-btn")
    p.uncheck('[data-id="task2"] input')
    expect(p.locator(".task-count")).to_have_text("1 / 2")
    p.click('[data-act="all"]')
    expect(p.locator(".task-count")).to_have_text("2 / 2")
    p.drag_and_drop('[data-id="task2"] .grip', '[data-id="main"]', target_position={"x": 70, "y": 3})
    expect(p.locator(".task-row").first).to_have_attribute("data-id", "task2")
    p.uncheck(".app-enabled")
    expect(p.locator("#appList")).not_to_have_attribute("inert", "")
    p.select_option("#scope", "on")
    expect(p.locator("#noResults")).to_be_visible()
    p.click("#resetFilter")
    p.check(".app-enabled")
    expect(p.locator("#appList")).not_to_have_attribute("inert", "")
    p.reload()
    expect(p.locator(".task-row").first).to_be_visible()
    tasks = p.request.get(url + TASKS).json()["tasks"]
    assert tasks[0]["name"] == "领取奖励" and all(t["enabled"] for t in tasks)
    print("PASS scan, add, rename, search collapsed tasks, bulk toggle, drag, filter, reload")


def check_controls(p, device):
    p.click("#btnMumuStartTop")
    expect(p.locator("#mumuAndroid")).to_have_text("已启动")
    p.click("#btnMumuAdb")
    expect(p.locator("#mumuAdb")).to_have_text("已连接")
    p.click("#btnStart")
    expect(p.locator("#runProgress")).to_contain_text("25%")
    expect(p.locator("#heavyTask")).to_contain_text("主任务")
    expect(p.locator(".app-run-btn")).to_be_disabled()
    p.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    expect(p.locator("#controls")).to_have_css("position", "fixed")
    expect(p.locator(".classic")).to_be_in_viewport()
    expect(p.locator("#btnPause")).to_be_in_viewport()
    p.evaluate("window.scrollTo(0, 0)")
    expect(p.locator("#controls")).not_to_have_css("position", "fixed")
    expect(p.locator("#btnGoLive")).to_have_attribute("href", f"/flow_editor.html?pkg={PKG}&task=main&focus=1&from=new")
    p.click("#btnPause")
    expect(p.locator("#btnPause")).to_have_text("继续")
    p.click("#btnPause")
    expect(p.locator("#btnPause")).to_have_text("暂停")
    p.click("#btnStop")
    expect(p.locator("#btnStart")).to_be_enabled()
    assert device.calls[-1] == "/api/stop"
    for start in (".app-run-btn", '[data-id="task2"] .runfrom-op'):
        p.click(start)
        expect(p.locator("#mode")).to_have_text("单应用运行")
        if "task2" in start:
            assert device.session["task_id"] == "task2"
        p.click("#btnStop")
        expect(p.locator("#btnStart")).to_be_enabled()
        assert device.calls[-1] == "/api/flows/stop"
    device.session.update(running=True, pkg=PKG, task_id="main", task_name="测试")
    p.click("#btnRefreshStatus")
    expect(p.locator("#mode")).to_have_text("单任务运行")
    expect(p.locator("#progress")).to_be_hidden()
    p.click("#btnStop")
    expect(p.locator("#btnStart")).to_be_enabled()
    assert device.calls[-1] == "/api/flows/stop"
    p.click("#btnMumuStop")
    expect(p.locator("#btnMumuStartTop")).to_be_enabled()
    print("PASS simulated MuMu, ADB, pipeline, batch, from-task, single-run, pause and stop routing")


def check_recovery(p, device):
    device.status.update(exit_code=2, stderr_tail=["自检失败"])
    p.click("#btnRefreshStatus")
    expect(p.locator("#heavyTask")).to_contain_text("自检")
    p.click("#viewError")
    expect(p.locator('[data-tab="app"]')).to_have_attribute("aria-pressed", "true")
    device.status.update(exit_code=None)
    p.route("**/api/status", lambda route: route.fulfill(status=503, json={"error": "服务不可用"}))
    p.click("#btnRefreshStatus")
    expect(p.locator("#retry")).to_be_visible()
    expect(p.locator(".app-run-btn")).to_be_disabled()
    p.unroute("**/api/status")
    p.click("#retry")
    expect(p.locator("#btnStart")).to_be_enabled()
    device.session.update(running=True, pkg=PKG, task_id="main", mode="run_all",
                          last_log="体力已满，已暂停", paused=False)
    p.click("#btnRefreshStatus")
    expect(p.locator("#btnPause")).to_have_text("继续")
    p.click("#btnStop")
    expect(p.locator("#btnStart")).to_be_enabled()
    print("PASS preflight error, connection failure, recovery and stamina pause")


def check_logs_and_failures(p, url):
    p.click('[data-tab="app"]')
    p.check("#logFilterErr")
    expect(p.locator("#log")).to_have_text("12:30:01 ERROR 失败")
    p.fill("#logFilterQ", "不存在")
    expect(p.locator("#log")).to_contain_text("无匹配")
    p.fill("#logFilterQ", "")
    p.click("#copyLog")
    assert p.evaluate("navigator.clipboard.readText()") == "12:30:01 ERROR 失败"
    p.click("#zoomLog")
    p.keyboard.press("Escape")
    p.click("#foldLog")
    expect(p.locator("#log")).to_be_hidden()
    p.click("#foldLog")
    p.press("#resize", "ArrowDown")
    expect(p.locator("#resize")).to_have_attribute("aria-valuenow", "260")
    assert p.request.post(url + "/api/failures/add", data={"app": PKG, "task": "main", "reason": "测试"}).ok
    p.click("#btnRefreshStatus")
    p.click('[data-a="handled"]')
    expect(p.locator("#failCount")).to_have_text("0")
    p.click("#btnFailHistory")
    expect(p.locator("#records")).to_contain_text("已处理")
    p.click("summary")
    p.click("#btnClearFail")
    expect(p.locator("#records")).to_have_text("暂无历史记录")
    p.keyboard.press("Escape")
    print("PASS logs, clipboard, resize, history, failure actions and archive")


def main():
    with isolated_server() as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"))
        p = browser.new_page(permissions=["clipboard-read", "clipboard-write"])
        p.set_default_timeout(7000)
        errors = []
        p.on("pageerror", lambda error: errors.append(str(error)))
        p.on("dialog", lambda dlg: dlg.accept())
        device = Device()
        p.route("**/api/**", device.route)
        p.goto(url)
        expect(p.locator(".classic")).to_have_attribute("href", "/index.html")
        assert p.request.get(url + "/index.html").body() == (ROOT / "gui/index.html").read_bytes()
        check_apps(p, url)
        check_layout(p)
        check_controls(p, device)
        check_recovery(p, device)
        check_logs_and_failures(p, url)
        p.click("#btnSettings")
        p.select_option("#theme", "dark")
        p.select_option("#density", "compact")
        p.keyboard.press("Escape")
        p.reload()
        expect(p.locator("html")).to_have_class("dark compact")
        p.click('[data-id="task2"] .more-btn')
        p.click('[data-id="task2"] [data-act="delete"]')
        expect(p.locator(".task-row")).to_have_count(1)
        p.click(".app-head .more-btn")
        p.click(".app-del-btn")
        expect(p.locator(".app-enabled")).to_be_disabled()
        assert p.request.get(url + TASKS).json()["count"] == 1
        assert not errors, errors
        print("PASS preferences, classic route, task deletion, retained flow files, no page errors")
        browser.close()


if __name__ == "__main__":
    main()
