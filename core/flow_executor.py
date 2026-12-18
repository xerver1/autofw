# -*- coding: utf-8 -*-
"""flow_executor.py - 真实设备执行器：ADB 动作原语 + 模板匹配/OCR 条件判定。

动作原语（action 节点 config.action）:
  adb_tap x,y           点击屏幕坐标
  am_start activity     启动 Activity
  wait ms               等待毫秒
  swipe x1,y1,x2,y2,ms  滑动
  key keycode           按键（back/home 等）
条件判定（condition 节点 config.kind）:
  match_image   模板匹配（cv2.matchTemplate ≥ 阈值 0.8）
  ocr_contains  当前屏 OCR 是否包含文本
  expr          布尔值（config.condition / config.expr）

异常约定：判定/动作失败必须通过 last_error 暴露给引擎写入事件与台账，
判定异常向上抛（由引擎记为失败），绝不静默降级为 false。
"""
import os
import sys
import threading
import time
import base64
import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import cv2  # noqa: E402

from core.device import ADB as _DEV_ADB, ADDR as _DEV_ADDR, EmulatorDevice  # noqa: E402
# 93 轮：FlowExecutor/_to_bool 从 flow_engine import——本文件与 flow_engine 是单向依赖
# （flow_engine 不反向 import 本文件），无循环 import；ActionSkipped 同样定义在 flow_engine，
# 但执行动作时才用到（见 execute_action 的 adb_tap 分支），用函数内局部 import 规避潜在环。
from core.flow_engine import FlowExecutor, _to_bool  # noqa: E402

MATCH_THRESHOLD = 0.8
_ocr_lock = threading.Lock()
_inference_lock = threading.Lock()
_ocr_engine = None


def _get_ocr():
    """懒加载 RapidOCR（与 gui/server.py 同一策略；首次自动下载模型 ~15MB）。"""
    global _ocr_engine
    if _ocr_engine is None:
        with _ocr_lock:
            if _ocr_engine is None:
                from rapidocr_onnxruntime import RapidOCR
                _ocr_engine = RapidOCR()
    return _ocr_engine


def recognize_text(image):
    """同一进程复用一个引擎，避免多个页面与任务同时调用同一个会话。"""
    started = time.monotonic()
    engine = _get_ocr()
    ready = time.monotonic()
    with _inference_lock:
        acquired = time.monotonic()
        result = engine(image)
        finished = time.monotonic()
    timing = {"init_ms": round((ready - started) * 1000, 1),
              "queue_ms": round((acquired - ready) * 1000, 1),
              "inference_ms": round((finished - acquired) * 1000, 1)}
    return (result[0] or []) if result else [], timing


class FlowDeviceExecutor(FlowExecutor):
    def __init__(self, device=None, templates_dir=None, package=None,
                 adb=os.environ.get("ADB_EXE") or _DEV_ADB,
                 addr=os.environ.get("ADB_ADDR") or _DEV_ADDR):
        self.device = device
        self.templates_dir = templates_dir
        self.package = package or ""
        self._adb = adb
        self._addr = addr
        self.last_error = ""
        # 93 轮：最近一次图像识别命中的模板中心坐标 (cx, cy)——adb_tap 的 tap_src=last_match
        # 动态点击数据源。命中时写入，未命中/尚未识别过时为 None（见 _match_image/_region_match）。
        self.last_match_pos = None
        # 94 轮：内部步数计数器（execute_action/evaluate_condition 各 +1，不依赖引擎 steps——
        # 循环判定 _loop_test 直接调 evaluate_condition 的链路同样被计到）。last_match_step
        # 记录命中时的步数，供 tap_max_age 新鲜度判断：当前步 - 命中步 > 上限 → 视为过期。
        self._step_counter = 0
        self.last_match_step = -1

    def _dev(self):
        if self.device is None:
            self.device = EmulatorDevice(self._adb or _DEV_ADB, self._addr or _DEV_ADDR)
        if self.package and hasattr(self.device, "set_package"):
            self.device.set_package(self.package)
        return self.device

    # ---------- 动作 ----------
    # ---- 47 轮：点击生效自检 helper ----
    def _snap_safe(self):
        """抓当前画面（失败返回 None，不抛异常——设备离线时静默跳过自检）。"""
        try:
            import cv2, numpy as np
            return self._dev().screencap()  # ndarray (BGR)
            
        except Exception:
            return None

    def _diff_score(self, a, b):
        """前后帧差异：返回 {changed, mean_abs, changed_ratio}。阈值保守（防动画误报）。"""
        try:
            import cv2, numpy as np
            if a.shape != b.shape:
                return {"changed": True, "mean_abs": None, "changed_ratio": None}  # 分辨率变化=切页，算有效
            g1 = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
            g2 = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)
            d = cv2.absdiff(g1, g2)
            mean_abs = float(d.mean())
            changed_ratio = float((d > 24).sum()) / d.size  # 显著变化像素占比
            changed = mean_abs >= 0.15 or changed_ratio >= 0.001
            return {"changed": changed, "mean_abs": round(mean_abs, 3), "changed_ratio": round(changed_ratio, 5)}
        except Exception:
            return None

    def execute_action(self, node, ctx):
        cfg = node.get("config") or {}
        action = cfg.get("action") or ""
        name = node.get("name") or action
        self.last_error = ""
        self._step_counter += 1  # 94 轮：新鲜度计数（见 __init__ 注释）
        # 93 轮：ActionSkipped 局部 import（定义在 flow_engine，见文件头注释）——
        # 放函数开头，分支抛出与末尾兜底 except 复用同一名字。
        from core.flow_engine import ActionSkipped
        try:
            parts = action.split()
            if not parts:
                self.last_error = "动作节点未配置动作"
                return False
            if parts[0] == "adb_tap":
                # 93 轮：tap_src=last_match 动态优先——优先点「最近一次识别命中」的位置
                #（前置判定/循环判定 match_image / region_match 命中时都会留下坐标）；
                # 没有可用坐标时抛 ActionSkipped（勿 return False——引擎对 False 是 RunAborted
                # 中止整个流程；ActionSkipped 由引擎捕获后只跳过本节点，沿出边继续）。
                if cfg.get("tap_src") == "last_match":
                    pos = self.last_match_pos
                    max_age = cfg.get("tap_max_age")
                    if pos is None:
                        raise ActionSkipped("动态坐标不可用（之前没有识别命中）——已跳过本点击节点")
                    # 94 轮：新鲜度闸——命中距今超过 tap_max_age 步视为过期（界面早已切走，
                    # 位置语义已失效），走跳过路径而非点过时坐标；未配置则不限制（93 轮原语义）。
                    if isinstance(max_age, (int, float)) and not isinstance(max_age, bool) and max_age > 0 \
                            and (self._step_counter - self.last_match_step) > max_age:
                        raise ActionSkipped(
                            "动态坐标已过期（命中于 %d 步前，超过上限 %d）——已跳过本点击节点"
                            % (self._step_counter - self.last_match_step, int(max_age)))
                    dx, dy = (cfg.get("tap_offset") or [0, 0]) if isinstance(cfg.get("tap_offset"), (list, tuple)) else (0, 0)
                    px, py = int(pos[0]) + int(dx or 0), int(pos[1]) + int(dy or 0)
                    # 动态坐标跳过 47 轮的 tap 生效自检（snap+diff 成本高且与静态标注场景动机不同），
                    # 直接执行点击并记录事件日志由引擎侧拼接
                    self._dev().tap(px, py)
                    self.last_tap = {"x": px, "y": py, "verify": None, "src": "last_match"}
                    self._tap_dynamic_msg = "动态坐标 (%d,%d)（来源：最近识别命中%s）" % (
                        px, py, ("，偏移 %+d/%+d" % (int(dx or 0), int(dy or 0))) if (dx or dy) else "")
                    return True
                # 46 轮根治（双源坐标不一致）：编辑器标记 tap_x/y 优先于 action 串坐标——
                # 标记即真源，用户标记后无需再点「应用为 adb_tap」；action 串坐标作回退
                tx, ty = cfg.get("tap_x"), cfg.get("tap_y")
                if isinstance(tx, (int, float)) and isinstance(ty, (int, float)) and not isinstance(tx, bool) and not isinstance(ty, bool):
                    px, py = int(tx), int(ty)
                else:
                    if len(parts) < 3:
                        raise ValueError("adb_tap 需要坐标（adb_tap x y）")
                    px, py = int(parts[1]), int(parts[2])
                # 47 轮：点击生效自检——tap 前后各抓一帧比对差异；零差异=点击无效果（坐标错/
                # 弹窗遮挡），写入 last_error 与事件日志；不改变流程走向（只补可观测性）
                self.tap_verify = None
                before = self._snap_safe()
                self._dev().tap(px, py)
                import time as _t
                _t.sleep(0.9)  # 等界面反馈（动画/弹窗）
                after = self._snap_safe()
                if before is not None and after is not None:
                    self.tap_verify = self._diff_score(before, after)
                    if self.tap_verify is not None and not self.tap_verify["changed"]:
                        self.last_error = "点击 (%d,%d) 后画面无变化——可能坐标无效、按钮被遮挡或界面未响应" % (px, py)
                self.last_tap = {"x": px, "y": py, "verify": self.tap_verify}
                return True
            if parts[0] == "am_start":
                act = parts[1] if len(parts) > 1 else None
                self._dev().start_app(ctx.get("pkg", ""), act)
                return True
            if parts[0] == "app_close":
                # 92 轮：关闭当前流程 App（device.close_app：force-stop → 复查 app_state
                # → 杀不死走 MuMuManager close 兜底，persistent 应用免疫 force-stop 的 E6 已处理）。
                # 不带包名参数——关的就是本流程 pkg，语义"跑完日常后关掉省资源"。
                ok = self._dev().close_app(ctx.get("pkg", ""))
                if not ok:
                    self.last_error = "app_close：关闭 %s 失败（force-stop 与 MuMuManager 兜底均未生效）" % ctx.get("pkg", "")
                return ok
            if parts[0] == "wait":
                ms = int(parts[1]) if len(parts) > 1 else 1000
                time.sleep(max(0.05, ms / 1000.0))
                return True
            if parts[0] == "swipe":
                if len(parts) < 5:
                    raise ValueError("swipe 需要坐标（swipe x1 y1 x2 y2 ms）")
                # 66 轮：滑动生效自检（与 tap 的 47 轮自检同款）——执行前后各抓一帧比对；
                # 零差异=滑动无效果（起终点相同/距离过短/界面静止无滚动/模拟器无响应），
                # 写入 last_error 与事件日志，不改变流程走向（只补可观测性）
                self.swipe_verify = None
                before = self._snap_safe()
                self._dev().swipe(int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4]),
                                  int(parts[5]) if len(parts) > 5 else 300)
                import time as _t
                _t.sleep(1.0)  # 等滚动/动画停止
                after = self._snap_safe()
                if before is not None and after is not None:
                    self.swipe_verify = self._diff_score(before, after)
                    if self.swipe_verify is not None and not self.swipe_verify["changed"]:
                        self.last_error = ("滑动 (%d,%d)→(%d,%d) 后画面无变化——可能起终点相同、"
                                           "距离过短、页面不可滚动或模拟器未响应"
                                           % (int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])))
                self.last_swipe = {"x1": int(parts[1]), "y1": int(parts[2]),
                                   "x2": int(parts[3]), "y2": int(parts[4]),
                                   "verify": self.swipe_verify}
                return True
            if parts[0] == "key":
                if len(parts) < 2:
                    raise ValueError("key 需要键码（key back/home）")
                self._dev().key(parts[1])
                return True
            if parts[0] == "ocr_check":
                return self._ocr_contains(cfg.get("text") or "")
            self.last_error = "未知动作原语: %s" % action
            return False
        except ActionSkipped:
            # 93 轮：动态坐标不可用的跳过信号——穿透兜底 except（否则会被当成普通动作失败
            # 吞成 False，引擎对 False 是 RunAborted 中止整个流程，语义完全不对）。
            self.last_error = ""
            raise
        except Exception as e:  # noqa: BLE001
            self.last_error = "动作 %s 失败: %s" % (name, e)
            return False

    # ---------- 条件 ----------
    def evaluate_condition(self, node, ctx):
        """判定异常向上抛（引擎记失败），不静默降级为 false。"""
        cfg = node.get("config") or {}
        kind = cfg.get("kind") or "expr"
        self.last_error = ""
        self._step_counter += 1  # 94 轮：新鲜度计数（_loop_test 直接调这里也被计到）
        if kind == "match_image":
            return self._match_image(cfg, ctx)
        if kind == "region_match":
            return self._region_match(cfg, ctx)
        if kind == "ocr_contains":
            return self._ocr_contains(cfg.get("text") or "")
        # expr：condition 或 expr 字段（布尔归一化，防 "false" 字符串陷阱）
        try:
            return _to_bool(cfg.get("condition", cfg.get("expr")))
        except ValueError as e:
            self.last_error = str(e)
            raise

    def check_maintenance(self, node, ctx):
        """86 轮：维护画面检测。返回 (hit: bool, basis: str)。
        复用判定链（match_image 模板 / region_match 圈选 / ocr_contains 文字），
        阈值可用 config.match_threshold（默认 0.85——高于常规判定 0.8，降低误报：
        误报的代价是整个 App 被跳过）。未配置任何依据 = 异常（运行可见，不静默放行）。"""
        cfg = node.get("config") or {}
        kind = cfg.get("kind") or "match_image"
        self.last_error = ""
        if kind == "match_image":
            hit = self._match_image(cfg, ctx)
            return hit, "模板 %s" % (cfg.get("image") or "?")
        if kind == "region_match":
            hit = self._region_match(cfg, ctx)
            rm = cfg.get("region_match") or {}
            return hit, "区域 (%d,%d %dx%d)" % (rm.get("x", 0), rm.get("y", 0), rm.get("w", 0), rm.get("h", 0))
        if kind == "ocr_contains":
            hit = self._ocr_contains(cfg.get("text") or "")
            return hit, "文字包含「%s」" % (cfg.get("text") or "?")
        raise ValueError("维护检测节点使用了未知判定方式: %s" % kind)

    def _match_image(self, cfg, ctx):
        """模板匹配：当前屏截图 vs adapters/templates/<pkg>/<image>。返回 bool。"""
        img_name = cfg.get("image") or ""
        if not img_name:
            raise ValueError("条件节点未选择匹配图像")
        tdir = self.templates_dir or os.path.join(BASE, "adapters", "templates", ctx.get("pkg", ""))
        tpath = os.path.join(tdir, img_name)
        if not os.path.isfile(tpath):
            raise FileNotFoundError("模板不存在: %s" % tpath)
        screen = self._dev().screencap()
        if screen is None or getattr(screen, "size", 0) == 0:
            raise RuntimeError("截图为空（设备离线或保活/虚拟屏问题）")
        tmpl = cv2.imread(tpath)
        if tmpl is None:
            raise RuntimeError("模板无法读取: %s" % tpath)
        try:
            res = cv2.matchTemplate(screen, tmpl, cv2.TM_CCOEFF_NORMED)
            # 93 轮：捡起 minMaxLoc 的 loc 算模板中心——命中时写 last_match_pos 供
            # tap_src=last_match 的动态点击使用；未命中置 None（动态点击将跳过）
            _, max_val, _, loc = cv2.minMaxLoc(res)
        except cv2.error as e:
            raise RuntimeError("匹配失败（模板大于截图?）: %s" % e)
        if float(max_val) >= MATCH_THRESHOLD:
            # 93 轮：loc 是匹配左上角，模板中心 = 左上角 + (w/2, h/2)（int 舍入即可）
            self.last_match_pos = (int(loc[0] + tmpl.shape[1] / 2), int(loc[1] + tmpl.shape[0] / 2))
            self.last_match_step = self._step_counter  # 94 轮：记录命中步数（tap_max_age 新鲜度）
            return True
        self.last_match_pos = None  # 93 轮：未命中清坐标——动态点击宁可不点也不点错位置
        return False

    def _region_match(self, cfg, ctx):
        """区域匹配：当前屏截图 → 裁剪 region_match 区域 → 在区域内匹配目标图像（target_crop_b64）。
        阈值使用 config.match_threshold（百分比，默认 80）。
        match_method: 可单选或组合（列表），支持：
          default  整块像素相似度（TM_CCOEFF_NORMED）
          edge     边缘匹配（Canny 后比对，抗背景动画）
          feature  特征点匹配（ORB，抗背景/光照变化）
        多方法组合时采用 OR 逻辑：任一方法命中即视为匹配成功（更稳健）。
        """
        rm = cfg.get("region_match") or {}
        tc = cfg.get("target_crop") or {}
        b64 = cfg.get("target_crop_b64") or ""
        if not rm or not tc or not b64:
            raise ValueError("区域匹配条件未完整配置（需在编辑器圈选区域和目标图像）")
        x, y, w, h = int(rm.get("x", 0)), int(rm.get("y", 0)), int(rm.get("w", 0)), int(rm.get("h", 0))
        if w < 5 or h < 5:
            raise ValueError("匹配区域过小（需至少 5×5 像素）")
        screen = self._dev().screencap()
        if screen is None or getattr(screen, "size", 0) == 0:
            raise RuntimeError("截图为空（设备离线或保活/虚拟屏问题）")
        # 解码目标图像（dataURL: data:image/png;base64,...）
        payload = b64.split(",")[-1]
        try:
            raw = base64.b64decode(payload)
        except Exception as e:
            raise RuntimeError("目标图像数据无法解码: %s" % e)
        arr = np.frombuffer(raw, np.uint8)
        tmpl = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if tmpl is None:
            raise RuntimeError("目标图像数据无法解码为图片")
        sh, sw = screen.shape[:2]
        # 区域越界防御（L2）：负坐标钳 0 —— 负切片会从头绕到尾裁出微小区域导致 matchTemplate -215
        if x < 0 or y < 0:
            x, y = max(0, x), max(0, y)
        # 右/下越界裁齐
        x2, y2 = min(x + w, sw), min(y + h, sh)
        if x >= sw or y >= sh or x2 <= x or y2 <= y:
            raise RuntimeError("匹配区域超出截图边界（区域 %d,%d %dx%d vs 截图 %dx%d）" % (x, y, w, h, sw, sh))
        region = screen[y:y2, x:x2]
        # 模板必须完整落在区域内，否则 matchTemplate 抛裸 -215 断言；这里提前拦截给人话错误
        if tmpl.shape[0] > region.shape[0] or tmpl.shape[1] > region.shape[1]:
            raise RuntimeError(
                "目标图像 %dx%d 大于匹配区域（区域被截为 %dx%d；区域 %d,%d %dx%d vs 截图 %dx%d）"
                "——请重新圈选匹配区域（上次可能框到了截图外）"
                % (tmpl.shape[1], tmpl.shape[0], region.shape[1], region.shape[0], x, y, w, h, sw, sh))
        th = float(cfg.get("match_threshold", 80)) / 100.0

        methods = cfg.get("match_method") or ["default"]
        if isinstance(methods, str):
            methods = [methods]
        if not methods:
            methods = ["default"]

        scores = {}
        match_loc = None  # 93 轮：default 方法命中的匹配左上角（区域坐标系），算中心用
        try:
            if "default" in methods:
                res = cv2.matchTemplate(region, tmpl, cv2.TM_CCOEFF_NORMED)
                # 93 轮：捡起 minMaxLoc 的 loc（区域内坐标，后面加回区域原点得屏幕坐标）
                _, v, _, match_loc = cv2.minMaxLoc(res)
                scores["default"] = float(v)
            if "edge" in methods:
                scores["edge"] = self._match_edge(region, tmpl)
            if "feature" in methods:
                ok, fscore = self._match_feature(region, tmpl)
                scores["feature"] = fscore if ok else None
        except cv2.error as e:
            raise RuntimeError("区域匹配失败（目标图像大于区域?）: %s" % e)

        # OR 逻辑：任一方法达到阈值即命中
        matched = any((s is not None and s >= th) for s in scores.values())
        # 93 轮：命中时写模板中心屏幕坐标——只有 default 方法拿得到 loc（edge/feature 的
        # _match_edge/_match_feature 只返回分数不返回位置，此时保持 None 不写，
        # 动态点击宁可不点也不点错位置）；区域坐标系 → 屏幕坐标要加回区域原点 (x, y)。
        if matched and match_loc is not None:
            self.last_match_pos = (int(x + match_loc[0] + tmpl.shape[1] / 2),
                                   int(y + match_loc[1] + tmpl.shape[0] / 2))
            self.last_match_step = self._step_counter  # 94 轮：记录命中步数（tap_max_age 新鲜度）
        else:
            self.last_match_pos = None  # 未命中或无 loc：清坐标
        # 记录各方法得分，便于调试（写入 last_error 之外，由引擎忽略即可）
        self.match_scores = scores
        return matched

    def _match_edge(self, region, tmpl):
        """边缘匹配：Canny 提取后做滑动匹配，抗背景动画扰动。
        模板通常小于区域（区域带余量），沿用 matchTemplate 的滑动机制，不做整体 resize。"""
        def canny(g):
            g = cv2.cvtColor(g, cv2.COLOR_BGR2GRAY)
            g = cv2.GaussianBlur(g, (3, 3), 0)
            return cv2.Canny(g, 50, 150)
        re = canny(region)
        te = canny(tmpl)
        if re.shape[0] < te.shape[0] or re.shape[1] < te.shape[1]:
            # 模板比区域大，退化到整块比对
            if re.shape != te.shape:
                re = cv2.resize(re, (te.shape[1], te.shape[0]))
            res = cv2.matchTemplate(re, te, cv2.TM_CCOEFF_NORMED)
            _, v, _, _ = cv2.minMaxLoc(res)
            return float(v)
        res = cv2.matchTemplate(re, te, cv2.TM_CCOEFF_NORMED)
        _, v, _, _ = cv2.minMaxLoc(res)
        return float(v)

    def _match_feature(self, region, tmpl):
        """特征点匹配：ORB 关键点 + BFMatcher，返回 (成功, 得分)。
        得分定义为 inliers / max(模板关键点数, 1)，抗背景/光照变化。"""
        try:
            orb = cv2.ORB_create()
            kp1, des1 = orb.detectAndCompute(cv2.cvtColor(region, cv2.COLOR_BGR2GRAY), None)
            kp2, des2 = orb.detectAndCompute(cv2.cvtColor(tmpl, cv2.COLOR_BGR2GRAY), None)
            if des1 is None or des2 is None or len(des2) < 4:
                return (False, 0.0)
            bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
            matches = bf.match(des1, des2)
            if not matches:
                return (False, 0.0)
            matches = sorted(matches, key=lambda m: m.distance)
            # 取距离中位数衡量一致性（越小越相似）
            dists = [m.distance for m in matches[: min(len(matches), 30)]]
            avg_dist = sum(dists) / len(dists)
            # 归一化：距离 0→1.0，距离 100→0.0
            score = max(0.0, 1.0 - avg_dist / 100.0)
            return (True, float(score))
        except Exception:
            return (False, 0.0)

    def _ocr_contains(self, text):
        if not text:
            raise ValueError("OCR 判定未填写目标文字")
        screen = self._dev().screencap()
        if screen is None or getattr(screen, "size", 0) == 0:
            raise RuntimeError("截图为空，无法 OCR")
        result, _ = recognize_text(screen)
        if not result:
            return False
        for line in result:
            if text in (line[1] or ""):
                return True
        return False
