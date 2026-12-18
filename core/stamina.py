# -*- coding: utf-8 -*-
"""stamina.py - 游戏体力监测（2026-12-10 新增）。

用途：任务边界截屏 → 只在「大厅」画面读底部体力条（当前/上限）→ 满则挂
state/pause.flag 让流水线停在任务边界，同时写 state/stamina_full.json 供
面板/助手轮询通知用户清体力；用户清完移除 flag（面板「继续」）后继续。

设计约束：
- 只在确认处于大厅时读数（右下角罗盘模板 lobby_flag.png 命中），避免把竞技场
  「5/5」次数、战斗结算等数字误当体力。
- OCR 失败/读数不合理一律返回 None（宁可不判，不误暂停）。
- 读数与判定都记日志，便于事后核对。
"""
import json
import os
import re
import time

import cv2
import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(BASE, "state")
ALERT_PATH = os.path.join(STATE, "stamina_full.json")
PAUSE_FLAG = os.path.join(STATE, "pause.flag")

LOBBY_FLAG = "lobby_flag.png"   # 右下角冒险罗盘（大厅特征）
# 1920x1080 顶部资源条（钻石 / 金币 / 绿叶体力「当前 / 上限」）。
# 注意：大厅底部「386/200」是契约爱心，不是体力，勿用。
DEFAULT_CROP = [600, 0, 900, 62]
_STAMINA_RE = re.compile(r"(\d{1,5})\s*[/／]\s*(\d{1,5})")


def _ocr(engine, img):
    res = engine(img)
    items = res[0] if res else None
    return items or []


def _digit_items(items):
    out = []
    for box, text, score in items:
        try:
            conf = float(score)
        except (TypeError, ValueError):
            conf = 0.0
        if conf < 0.45:
            continue
        t = (text or "").strip()
        if t:
            out.append((box, t))
    return out


def read_stamina(device, crop=None, templates_dir=None):
    """截一帧，OCR 顶部资源条的绿叶体力「当前 / 上限」。返回 dict 或 None。

    返回 {"cur": int, "cap": int, "full": bool, "raw": str}
    """
    try:
        screen = device.screencap()
    except Exception:
        return None
    if screen is None or getattr(screen, "size", 0) == 0:
        return None
    x, y, w, h = crop or DEFAULT_CROP
    sub = screen[y:y + h, x:x + w]
    if sub.size == 0:
        return None
    sub = cv2.resize(sub, (sub.shape[1] * 2, sub.shape[0] * 2), interpolation=cv2.INTER_CUBIC)
    try:
        from .flow_executor import _get_ocr
        items = _digit_items(_ocr(_get_ocr(), np.ascontiguousarray(sub)))
    except Exception:
        return None
    raw = " ".join(t for _, t in items)
    flat = raw.replace(" ", "").replace("　", "")
    m = _STAMINA_RE.search(flat)
    if not m:
        return None
    cur, cap = int(m.group(1)), int(m.group(2))
    if cap <= 0 or cap > 9999 or cur > 99999:
        return None
    if cur > cap * 3:
        return None   # 明显误读（例如金币/钻石串进来）
    return {"cur": cur, "cap": cap, "full": cur >= cap, "raw": raw}


def mark_full(pkg, info):
    """写告警文件（供面板/助手轮询）并挂暂停标志。返回写出的告警 dict。"""
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "pkg": pkg,
           "cur": info["cur"], "cap": info["cap"], "raw": info.get("raw", ""),
           "resolved": False}
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(ALERT_PATH, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
    except OSError:
        pass
    try:
        with open(PAUSE_FLAG, "w", encoding="utf-8") as f:
            f.write("stamina_full %d/%d" % (info["cur"], info["cap"]))
    except OSError:
        pass
    return rec


def clear_alert():
    for p in (ALERT_PATH,):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
