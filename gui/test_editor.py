"""浏览器回归。仅使用临时服务、示例脚本、模拟执行器，不连接设备。"""
import json
import shutil
from playwright.sync_api import expect, sync_playwright
from test_console import ROOT, isolated_server

PKG = "com.android.settings"
FLOW = f"/api/flows/{PKG}/main"


def seed(root):
    directory = root / "state" / "flows" / PKG
    directory.mkdir(parents=True)
    shutil.copyfile(ROOT / f"examples/{PKG}__meta.json", directory / "meta.json")
    demo = json.loads((ROOT / f"examples/{PKG}__main.json").read_text(encoding="utf-8"))
    demo["extension"] = {"keep": [True, "扩展字段"]}
    demo["version"] = "v1-legacy"
    demo["graph"]["nodes"][2]["config"]["unknown"] = {"value": 5}
    for name in ("main", "empty"):
        if name == "empty":
            demo.update(graph={"nodes": [], "edges": []}, subgraphs={})
        (directory / f"{name}.json").write_text(json.dumps(demo), encoding="utf-8")


def main():
    with isolated_server(seed) as origin, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"))
        ctx = browser.new_context()
        ctx.set_default_timeout(6000)
        errors, writes, runs = [], [], []
        fail = False

        def route(request):
            r = request.request
            if not r.url.startswith(origin + "/"):
                return request.abort()
            if r.method == "POST":
                if r.url == origin + FLOW:
                    writes.append(r.post_data_json)
                    if fail:
                        return request.fulfill(json={"ok": False, "error": "模拟写入失败"})
                if r.url.endswith(("/run", "/run-mock")):
                    runs.append(r.url)
                if r.url.endswith("/run"):
                    return request.abort()
            return request.continue_()

        ctx.route("**/*", route)

        def page(task="main"):
            p = ctx.new_page()
            p.on("pageerror", lambda exc: errors.append(str(exc)))
            p.on("dialog", lambda dlg: dlg.accept())
            p.goto(f"{origin}/flow_editor.html?pkg={PKG}&task={task}&from=new")
            p.wait_for_function("!!S._savedSig")
            return p

        def disk():
            return ctx.request.get(origin + FLOW).json()

        before = disk()
        empty = page("empty")
        assert empty.evaluate("S.graph.nodes.length===0 && !S.dirty")
        empty.click("#insert-start")
        empty.locator(".pitem[data-label='滑动']").drag_to(empty.locator("#stage"), target_position={"x":250, "y":190})
        assert empty.evaluate("S.dirty && S.graph.nodes.length === 2 && S.graph.nodes[1].config.action.startsWith('swipe ')")
        assert empty.evaluate("saveFlow()")
        empty.reload()
        empty.wait_for_function("S.graph.nodes.length === 2")
        empty.close()
        p = page()
        other = page()
        p.bring_to_front()
        for width in (1440, 1366, 1024, 800, 390, 350):
            p.set_viewport_size(dict(width=width, height=800))
            p.wait_for_timeout(80)
            assert p.evaluate("""() => ['switchCanvas','btnRun','btnMore','btnSave','fitView','outlineBtn']
                .every(id=>{const r=document.getElementById(id).getBoundingClientRect();
                    return r.width>0 && r.left>=0 && r.right<=innerWidth;})"""), width
        p.click("#libraryBtn")
        expect(p.locator("#palette")).to_be_visible()
        p.click("#libraryBtn")
        p.click("#outlineBtn")
        expect(p.locator("#outline")).to_be_visible()
        p.click("#outlineBtn")
        p.set_viewport_size(dict(width=1440, height=900))
        p.wait_for_timeout(100)
        p.click("#fitView")
        assert p.evaluate("""() => {
          const link = $("linkLayer").lastChild, marker = $("mmSvg").firstChild;
          zoomAt(280,240,1.1);
          return link === $("linkLayer").lastChild && marker === $("mmSvg").firstChild;
        }""")
        p.click("#fitView")
        p.locator('[data-nid="n_demo_loop"]').first.click()
        expect(p.locator("#nCount")).to_have_value("3")
        assert not p.evaluate("S.dirty") and not writes
        p.click("#unselect")
        p.evaluate("""() => { $("arrange").click(); if (!S.dirty) throw Error("排版未生效"); $("undoBtn").click(); }""")
        assert p.evaluate("S.graph") == before["graph"]
        p.keyboard.press("Control+f")
        p.fill("#findNode", "循环")
        p.press("#findNode", "Enter")
        p.fill("#nCount", "6")
        p.press("#nCount", "Tab")
        assert p.evaluate("Promise.all([saveFlow(),saveFlow()])") == [True, True]
        expected = before["graph"]
        expected["nodes"][4]["config"]["count"] = 6
        assert disk()["graph"] == expected and disk()["extension"] == before["extension"]
        assert len(writes) == 1, [(w.get("expected_version"),w["graph"]["nodes"][4]) for w in writes]
        print("PASS 六种宽度、空任务、搜索、排版撤销、旧版字段、连续保存")

        assert not other.evaluate("() => {S.name='stale';markDirty();return saveFlow()}")
        assert other.evaluate("S.dirty && !!localStorage.getItem(LSKEY)")
        assert disk()["name"] == before["name"]
        other.close()
        assert not ctx.request.post(origin + FLOW + "/run-mock", data={"expected_version": 1}).json()["ok"]
        p.click("#switchCanvas")
        p.wait_for_url("**classic=1")
        p.wait_for_function("!!S._savedSig")
        assert p.evaluate("S.graph") == expected
        expect(p.locator("#switchCanvas")).to_have_text("新版画布")
        if p.locator("#rNo").is_visible():
            p.click("#rNo")  # 明确舍弃第二个窗口的冲突草稿
        p.click("#switchCanvas")
        p.wait_for_url(lambda url: "classic=" not in url)
        p.wait_for_function("!!window.studioRefresh && !!S._savedSig")
        p.click("#btnMore")
        p.click("#btnVersions")
        p.click("#verDialog button[data-ver]")
        p.wait_for_function("S.graph.nodes[4].config.count === 3")
        p.click("#undoBtn")
        assert p.evaluate("S.graph") == expected
        assert p.evaluate("saveFlow(true)")
        assert len(writes) == 2  # 第二个窗口的写请求被拒绝
        print("PASS 多窗口冲突、过期运行拒绝、经典画布往返、字符串历史版本与撤销")

        fail = True
        p.evaluate("""() => {
          S.graph.nodes[1].name="自定义名称";
          S.graph.nodes[1].config.match_threshold=91;
          S.graph.edges[0].manual={dx:3,dy:9};
          S.subgraphs.n_demo_loop.nodes[1].config.custom=6;
          markDirty();
        }""")
        for mock in (True, False):
            p.evaluate("mock=>doRun(mock)", mock)
            assert not runs and p.evaluate("S.dirty && !!localStorage.getItem(LSKEY)")
        assert disk()["graph"] == expected
        fail = False
        p.reload()
        p.click("#rYes")
        assert p.evaluate("saveFlow()")
        after = disk()
        assert after["graph"]["nodes"][1]["name"] == "自定义名称"
        assert after["graph"]["nodes"][1]["config"]["match_threshold"] == 91
        assert after["graph"]["edges"][0]["manual"]["dy"] == 9
        assert after["subgraphs"]["n_demo_loop"]["nodes"][1]["config"]["custom"] == 6
        print("PASS 保存失败阻止试跑和正式运行，刷新恢复草稿、边与嵌套配置")

        result = p.evaluate("""async () => {
          const request = api;
          api = async (...args) => {
            const response = await request(...args);
            api = request;
            S.graph.nodes[1].name = "保存中继续编辑";
            markDirty();
            return response;
          };
          S.graph.nodes[1].name = "首个快照";
          markDirty();
          const first = await saveFlow();
          const stillDirty = S.dirty;
          return [first, stillDirty, await saveFlow()];
        }""")
        assert result == [False, True, True]
        assert disk()["graph"]["nodes"][1]["name"] == "保存中继续编辑"
        p.evaluate("""() => {
          enterCtx('n_demo_loop');
          const node=ctxNodes()[1];
          node.name="子图编辑";
          markDirty();
          UndoSys.undo();
        }""")
        assert p.evaluate("ctxNodes() === S.subgraphs.n_demo_loop.nodes && ctxNodes()[1].name !== '子图编辑'")
        p.click("#btnBackUp")
        p.click("#btnMock")
        p.wait_for_function("""async () => {
          const d=await (await fetch('/api/flows/com.android.settings/logs')).json();
          return d.logs.some(x=>x.status==='ok' && x.steps>=19)
        }""", timeout=15000)
        assert runs == [origin + FLOW + "/run-mock"]
        assert not errors, errors
        print("PASS HTTP 试运行与执行记录，页面无脚本错误")
        browser.close()


if __name__ == "__main__":
    main()
