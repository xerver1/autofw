"""为面板启动的子进程建立独立配置，不回写项目的 pipeline.json。"""
from pathlib import Path
import json
import time
import uuid

from .storage import atomic_json


def read_object(path):
    with open(path, encoding="utf-8-sig") as src:
        doc = json.load(src)
    if not isinstance(doc, dict):
        raise ValueError(f"{Path(path).name} 需要 JSON 对象")
    return doc


def snapshot(base, state):
    root = read_object(Path(base) / "pipeline.json")
    entries = root.get("pipeline")
    if not isinstance(entries, list):
        raise ValueError("pipeline.json 缺少有效的 pipeline 列表")
    mode = root.get("mode", "adapter")
    if mode not in ("flow", "adapter"):
        raise ValueError(f"无法识别运行模式 {mode}")
    try:
        cfg = read_object(Path(state) / "pipeline_cfg.json")
    except FileNotFoundError:
        cfg = {"apps": []}
    apps = cfg.get("apps")
    if not isinstance(apps, list):
        raise ValueError("流水线名单缺少 apps 列表，请重新保存编排")
    for items, field in ((entries, "app"), (apps, "pkg")):
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get(field), str) or not item[field].strip():
                raise ValueError("名单中包含无效的应用")
            if not isinstance(item.get("enabled", True), bool):
                raise ValueError("应用启用状态无效")
    if apps:
        old = {entry["app"]: entry for entry in entries}
        entries = [{**old.get(a["pkg"], {"tasks": []}), "app": a["pkg"],
                    "enabled": a.get("enabled", True)} for a in apps]
    if not any(e.get("enabled", True) for e in entries):
        raise ValueError("没有已启用的应用，请先配置流水线")
    root["pipeline"] = entries
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:12]
    path = Path(state) / "runs" / run_id / "pipeline.json"
    atomic_json(path, root)
    return path, mode
