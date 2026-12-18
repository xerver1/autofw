"""本地 OCR、步骤录入和流水线表单回归，样张由 Chromium 渲染。"""
import json
import shutil
from playwright.sync_api import expect, sync_playwright
from test_console import isolated_server


def seed(root):
    state = root / "state"
    state.mkdir()
    data = {"apps": [{"pkg": "com.example.demo", "name": "隔离示例", "steps": []}]}
    (state / "pipeline_cfg.json").write_text(json.dumps(data), encoding="utf-8")


def main():
    with isolated_server(seed) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"))
        p = browser.new_page()
        errors = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.set_default_timeout(8000)
        p.set_content('<body style="margin:0"><div style="width:460px;padding:35px;'
                      'font:600 44px Arial;background:white;color:black">AUTOFW 12345</div>')
        sample = dict(name="sample.png", mimeType="image/png", buffer=p.locator("div").screenshot())
        p.goto(url + "/ocr.html")
        with p.expect_response("**/api/ocr", timeout=90000) as response:
            p.set_input_files("#fileInput", sample)
        result = response.value.json()
        assert result["ok"], result
        expect(p.locator("#results")).to_contain_text("12345")
        print("PASS OCR", {k: result[k] for k in ("count", "init_ms", "inference_ms")})
        p.route("**/api/ocr", lambda r: r.fulfill(json={"ok": False, "error": "模拟失败"}))
        p.click("#btnRun")
        expect(p.locator("#err")).to_contain_text("模拟失败")
        expect(p.locator("#btnRun")).to_be_enabled()
        p.goto(url + "/step_editor.html")
        p.set_input_files("#fileInput", sample)
        p.locator("#preview").click()
        p.check('[name=verdict][value=fail]')
        p.click("#btnSubmit")
        expect(p.locator("#pauseBanner")).to_be_visible()
        p.click("#btnResume")
        expect(p.locator("#pauseBanner")).to_be_hidden()
        assert p.request.get(url + "/api/steps").json()["count"] == 1
        p.goto(url + "/pipeline_editor.html")
        p.click(".apphead")
        p.fill("#sf_name", "输入尚未提交")
        p.locator("#sf_name").blur()
        p.evaluate("load(true)")
        expect(p.locator("#sf_name")).to_have_value("输入尚未提交")
        assert not errors, errors
        print("PASS OCR 请求失败恢复、步骤提交与恢复、后台刷新保留输入")
        browser.close()


if __name__ == "__main__":
    main()
