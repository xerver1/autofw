# -*- coding: utf-8 -*-
"""失败任务台账（core 共享模块）：执行引擎与 GUI 服务共用。
数据：state/failures.json（追加式列表，每任务含 pipeline/app/task/reason/time/status/history）。"""
import json
import os
from .storage import atomic_json, locked
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # autofw 根
STATE = os.path.join(BASE, "state")
FAILURES_FILE = os.path.join(STATE, "failures.json")



def load():
    try:
        with open(FAILURES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    if not isinstance(data, list):
        raise ValueError("失败台账格式异常，已保留原文件")
    return data


def save(items):
    atomic_json(FAILURES_FILE, items)


def archive():
    """先归档再清空。若上次已归档但清空失败，重试不重复入档。"""
    with locked(FAILURES_FILE):
        items = load()
        if not items:
            return 0
        dest = os.path.join(os.path.dirname(FAILURES_FILE), "failures_archive.json")
        try:
            with open(dest, encoding="utf-8-sig") as f:
                prior = json.load(f)
        except FileNotFoundError:
            prior = []
        if not isinstance(prior, list):
            raise ValueError("归档记录格式异常")
        archived = {rec.get("id") for rec in prior if rec.get("id")}
        for item in items:
            if item.get("id") in archived:
                continue
            item.setdefault("history", []).append({
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "action": "cleared", "note": "一键清理信息（归档保存）"})
            prior.append(item)
        atomic_json(dest, prior)
        save([])
        return len(items)


def add_failure(app, task, reason, pipeline="default", detail=""):
    """记录一个失败细分任务。返回记录 id。"""
    from datetime import datetime as _dt
    with locked(FAILURES_FILE):
        items = load()
        rec = {
            "id": "fail_%s" % _dt.now().strftime("%Y%m%d_%H%M%S_%f"),
            "pipeline": pipeline, "app": app, "task": task,
            "reason": reason, "detail": detail,
            "ts": time.time(),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "status": "pending",
            "history": [{"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                         "action": "created", "note": reason}],
        }
        items.append(rec)
        save(items)
        return rec["id"]


def mark(fid, action, note=""):
    """handled / ignored / retried；状态流转写入 history（可追溯）。"""
    if action not in ("handled", "ignored", "retried"):
        return {"ok": False, "error": "处理动作无效（handled/ignored/retried）"}
    with locked(FAILURES_FILE):
        items = load()
        for rec in items:
            if rec["id"] == fid:
                rec["status"] = action
                rec["history"].append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                       "action": action, "note": note})
                save(items)
                return {"ok": True, "msg": "已标记为「%s」" % action}
        return {"ok": False, "error": "未找到失败记录：%s" % fid}


def auto_resolve(app, task, note="", pipeline="flow"):
    """P0：同一 App/同一任务后续运行成功（ok/skipped）时，自动把最近一条 pending
    记录标为 handled。保留 history，不删除审计数据；返回被归档的 id 或 None。
    """
    task_ids = [task] if isinstance(task, str) else list(task or [])
    task_ids = [str(x) for x in task_ids if x]
    with locked(FAILURES_FILE):
        items = load()
        for rec in reversed(items):
            if rec.get("app") != app or rec.get("status") != "pending":
                continue
            rec_task = rec.get("task")
            rec_ids = [rec_task] if isinstance(rec_task, str) else list(rec_task or [])
            if any(str(x) in task_ids for x in rec_ids):
                rec["status"] = "handled"
                rec.setdefault("history", []).append({
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "action": "handled",
                    "note": note or "后续同任务运行成功，P0 自动归档",
                })
                save(items)
                return rec["id"]
    return None


def list_all():
    items = load()
    return {"failures": sorted(items, key=lambda x: x.get("ts", 0), reverse=True),
            "count": len(items),
            "pending": sum(1 for x in items if x.get("status") == "pending")}
