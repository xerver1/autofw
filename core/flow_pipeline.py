# -*- coding: utf-8 -*-
"""flow_pipeline.py - B2 路线：编排取 state/flows/<pkg>/ 图形化工作流，执行单元用 FlowRunner。

取代 pipeline.py 的适配器硬编码任务段：
- 读 state/flows/<pkg>/meta.json 的 enabled 任务（按 order 排序），依次执行。
- 每个任务 = 一个 FlowRunner(FlowDeviceExecutor(templates_dir=adapters/templates/<pkg>)).run()。
- 复用现有日志 / 失败台账(add_failure) / 运行台账(save_run_log) / ADB 重连骨架。
- 不做主界面就绪等待前置（决策①A：就绪完全交给 flow 编排，框架不管）。
- 模板目录沿用 adapters/templates/<pkg>，与现有 main_scene/enter_btn 模板一致。

入口由 main.py --mode flow 调用；pipeline.json 的 mode 字段控制走此路径还是旧 adapter 路径。
"""
import json
import logging
import os
import re
import threading
import time

import cv2

from .flow_engine import FlowRunner, validate_flow, save_run_log
from .flow_executor import FlowDeviceExecutor
from .flow_resume import FlowResume, fingerprint
from .device import ADDR, VM_INDEX, EmulatorDevice
from .failures import add_failure, auto_resolve
from .flow_engine import MaintenanceDetected  # 86 轮：维护画面 App 级中止
from .task_contract import FlowGuard, classify_summary
from .stamina import read_stamina, mark_full, clear_alert

log = logging.getLogger("autofw")

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # autofw 根
FLOWS_ROOT = os.path.join(BASE, "state", "flows")
ADAPTER_TEMPLATES = os.path.join(BASE, "adapters", "templates")

# 61 轮：流水线实时进度文件（面板「跳转到运行中任务画布」与状态展示的数据源）。
# 由守护线程每 500ms 原子覆写；读取方：gui/server.py 的 pipeline_live()（只读）。
LIVE_PATH = os.path.join(BASE, "state", "pipeline_live.json")


def write_live(payload):
    """原子写实时进度（tmp + replace）。写失败静默——上报不得影响执行主链路。"""
    try:
        tmp = LIVE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, LIVE_PATH)
    except OSError:
        pass


def write_live_idle():
    """流水线整体退出时归位（phase=idle），避免面板读到陈旧的 task_done。"""
    write_live({"running": False, "phase": "idle",
                "ts": time.strftime("%Y-%m-%d %H:%M:%S")})

_SAFE_RE = re.compile(r"[\\/:*?\"<>|\s]+")


def _safe_pkg(pkg):
    return _SAFE_RE.sub("_", pkg).strip("._") or "default"


def _flow_dir(pkg):
    return os.path.join(FLOWS_ROOT, _safe_pkg(pkg))


def _valid_task_id(tid):
    return bool(tid) and len(tid) <= 64 and bool(re.match(r"^[A-Za-z0-9_-]+$", tid))


def load_meta(pkg):
    """读任务台账（state/flows/<pkg>/meta.json）。缺失/损坏→None。"""
    dpath = _flow_dir(pkg)
    mpath = os.path.join(dpath, "meta.json")
    if not os.path.isfile(mpath):
        return None
    try:
        with open(mpath, "r", encoding="utf-8") as f:
            meta = json.load(f)
        if not isinstance(meta, dict) or not isinstance(meta.get("tasks"), list):
            return None
        return meta
    except (OSError, ValueError):
        return None


def meta_tasks(pkg):
    """按 order 排序的任务列表（含 disabled）。无 meta→None。"""
    meta = load_meta(pkg)
    if meta is None:
        return None
    return sorted(meta.get("tasks", []), key=lambda t: (t.get("order", 0), t.get("id", "")))


def task_load(pkg, task_id):
    """读单个任务 flow 文件（state/flows/<pkg>/<taskId>.json）。"""
    if not _valid_task_id(task_id):
        return None
    try:
        with open(os.path.join(_flow_dir(pkg), task_id + ".json"), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class FlowPipeline:
    """按 pipeline.json 的 entries（app + enabled）顺序，逐个跑该 App 的图形化工作流。"""

    def __init__(self, config_path: str, device: EmulatorDevice = None,
                 recovery=None, resume: bool = False):
        with open(config_path, encoding="utf-8-sig") as stream:
            self.config = json.load(stream)
        self._checkpoint = None
        self.device = device
        self.recovery = recovery
        self.resume = resume
        self.entries = [e for e in self.config.get("pipeline", [])
                        if e.get("enabled", True)]
        self.templates_dir = None  # 每个 app 独立设置
        # 108 轮：流水线自报进度——面板「已完成 X / 共 N 项」的数据源。
        # 此前面板读 state/checkpoint.a.json 的 completed，那是旧 adapter 模式的断点文件，
        # flow 模式下无人写入（停留在 2026-08），「已完成」永远是 0。
        self.progress = {"done": 0, "total": 0, "idx": 0}
        self._plan = {}           # 启动快照：各 App 启用任务数（运行中勾选变了则按实修正 total）
        self._prog_open = False   # 当前任务尚未计入 done

    def _plan_total(self):
        """108 轮：进度分母——启用 App × 各自启用任务数（与 _run_app 取清单同一套规则：
        meta.json 的 enabled 任务；无 meta 但有 main.json 记 1）。异常不阻塞启动。"""
        n = 0
        for entry in self.entries:
            pkg = entry.get("app")
            try:
                tasks = meta_tasks(pkg)
                if tasks is None:
                    if os.path.isfile(os.path.join(_flow_dir(pkg), "main.json")):
                        self._plan[pkg] = 1
                        n += 1
                    continue
                self._plan[pkg] = sum(1 for t in tasks if t.get("enabled", True))
                n += self._plan[pkg]
            except Exception:  # noqa: BLE001
                pass
        return n

    def _live(self, payload):
        """108 轮：实时进度的统一写出口——每条记录都带进度快照，面板「已完成 X / 共 N 项」
        与流水线实际处理到的任务同步。任务终态（task_done/app_blocked）落盘即计入 done；
        没写终态就结束的任务（缺文件/校验失败/被阻断跳过）由 _run_app 循环收尾计入。"""
        if payload.get("phase") in ("task_done", "app_blocked") and self._prog_open:
            self._prog_close()
        payload["prog"] = dict(self.progress)
        write_live(payload)

    def _prog_align(self, pkg, n_enabled):
        """App 开跑时按实际启用任务数修正 total（启动后用户改了勾选也不至于对不上）。"""
        snap = self._plan.get(pkg)
        if snap is not None and n_enabled != snap:
            self.progress["total"] += n_enabled - snap
            self._plan[pkg] = n_enabled

    def _prog_enter(self):
        self.progress["idx"] = self.progress["done"] + 1   # 当前正在处理第几个任务
        self._prog_open = True

    def _prog_close(self):
        if self._prog_open:
            self._prog_open = False
            self.progress["done"] += 1

    def _signature(self):
        files = []
        for entry in self.entries:
            pkg = entry["app"]
            directory = _flow_dir(pkg)
            files.append(os.path.join(directory, "meta.json"))
            tasks = meta_tasks(pkg)
            if tasks is None:
                tasks = [{"id": "main"}]
            for task in tasks:
                if task.get("enabled", True) and _valid_task_id(task.get("id")):
                    files.append(os.path.join(directory, task["id"] + ".json"))
        return fingerprint([self.config, ADDR, VM_INDEX], files)

    def run(self):
        self.progress["total"] = self._plan_total()
        path = os.path.join(BASE, "state", "flow_resume.json")
        if (self.config.get("checkpoint") or {}).get("enabled", True):
            self._checkpoint = FlowResume(path, self._signature(), self.resume)
        elif self.resume:
            raise ValueError("配置已关闭断点记录，无法续跑")
        log.info("[flow_pipeline] 启动（mode=flow），共 %d 个启用 App", len(self.entries))
        log.info("[flow_pipeline] 本次共 %d 个启用任务", self.progress["total"])
        try:
            for idx, entry in enumerate(self.entries, 1):
                pkg = entry["app"]
                log.info("[flow_pipeline] (%d/%d) 开始执行 App：%s", idx, len(self.entries), pkg)
                self._entry_index = idx
                self._run_app(pkg)
            if self._checkpoint:
                self._checkpoint.finish(self.progress["total"])
        finally:
            write_live_idle()  # 61 轮：无论正常结束/异常，归位实时进度（面板不再显示运行中）

    def _run_app(self, pkg):
        # ADB 链路保活（沿用 pipeline.py 的切换协议前置）
        if self.device is None:
            self.device = EmulatorDevice()
        if not self.device.ping():
            self.device.reconnect()
        # 模板目录绑定到该 App
        self.templates_dir = os.path.join(ADAPTER_TEMPLATES, pkg)
        if not os.path.isdir(self.templates_dir):
            log.warning("[flow_pipeline] 模板目录不存在：%s（条件/匹配节点可能失败）",
                        self.templates_dir)
        # 2026-12-10：体力监测配置（meta.stamina）。只有配置了的 App 才在任务边界读数。
        try:
            _meta = load_meta(pkg) or {}
            _st = _meta.get("stamina")
            self._stamina_cfg = _st if isinstance(_st, dict) and _st.get("enabled") else None
        except Exception:  # noqa: BLE001
            self._stamina_cfg = None
        try:
            tasks = meta_tasks(pkg)
            if tasks is None:
                # 兼容：无 meta 但存在 main.json（旧单文件迁移未覆盖的场景）
                if os.path.isfile(os.path.join(_flow_dir(pkg), "main.json")):
                    tasks = [{"id": "main", "name": "默认任务", "enabled": True, "order": 0}]
                else:
                    log.error("[flow_pipeline] App %s 无可用工作流（meta/task 缺失）", pkg)
                    add_failure(pkg, ["?"], "无可用工作流（meta/task 缺失）", pipeline="flow")
                    return
            enabled = [t for t in tasks if t.get("enabled", True)]
            self._prog_align(pkg, len(enabled))
            # 71 轮：任务边界暂停（MVP）——启动流水线（子进程模式）在子任务之间响应
            # state/pause.flag：存在 = 暂停（等待移除），面板 /api/flows/pause 读写
            self._wait_if_paused(pkg, label="App %s 任务开始前" % pkg)
            if not enabled:
                log.warning("[flow_pipeline] App %s 无可启用任务，跳过", pkg)
                return
            app_state = {"maintenance": False, "blocked": False, "canary_ok": False,
                         "block_reason": ""}  # P0：维护/守卫阻断后跳过剩余任务
            for t in enabled:
                self._prog_enter()
                try:
                    if app_state["blocked"] and not t.get("always_run"):
                        log.warning("[flow_pipeline] ⚠ App %s 已被守卫阻断（%s），跳过任务「%s」",
                                    pkg, app_state.get("block_reason") or "-", t.get("name", t["id"]))
                        continue
                    if app_state["maintenance"] and not t.get("always_run"):
                        log.warning("[flow_pipeline] ⚠ App %s 已判定维护/停服，跳过任务「%s」", pkg, t.get("name", t["id"]))
                        add_failure(pkg, [t["id"]], "已跳过（App 检测到维护画面，疑似停服维护）", pipeline="flow")
                        continue
                    self._task_key = "%s:%s:%s" % (getattr(self, "_entry_index", 0), pkg, t["id"])
                    if self._checkpoint and self._task_key in self._checkpoint.done:
                        if not t.get("always_run"):
                            log.info("[flow_pipeline] 续跑跳过已完成任务 %s", self._task_key)
                            continue
                        self._checkpoint.done.remove(self._task_key)
                        self._checkpoint.save()
                    self._run_task(pkg, t, app_state=app_state)
                finally:
                    # 108 轮：没写终态就结束的任务（缺文件/校验失败/被阻断跳过）在此计入「已完成」
                    self._prog_close()
        except Exception as e:  # noqa: BLE001
            log.error("[flow_pipeline] App %s 执行异常：%s", pkg, e)
            add_failure(pkg, ["?"], "执行异常: %s" % e, pipeline="flow")

    _PAUSE_FLAG = None  # 类级：state/pause.flag 路径（init 时赋值）

    def _pause_flag_path(self):
        import os as _os
        return _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                             "state", "pause.flag")

    def _wait_if_paused(self, pkg, label=""):
        """71 轮：子进程流水线暂停（MVP=任务边界）。state/pause.flag 存在时阻塞等待，
        每 2s 轮询；移除后继续。写等待日志（节流）。"""
        import os as _os, time as _time
        flag = self._pause_flag_path()
        if not _os.path.isfile(flag):
            return
        log.warning("[flow_pipeline] ⏸ 检测到暂停标志（%s），%s：等待继续指令…", flag, label)
        waited = 0
        while _os.path.isfile(flag):
            _time.sleep(2)
            waited += 2
            if waited % 30 == 0:
                log.warning("[flow_pipeline] ⏸ 流水线已暂停 %d 秒（移除 state/pause.flag 或控制台点「继续」恢复）", waited)
        log.warning("[flow_pipeline] ▶ 暂停解除，继续执行")

    def _stamina_gate(self, pkg, task_meta):
        """2026-12-10：体力满 → 挂 pause.flag 并阻塞等待人工清理。

        只对 meta.stamina.enabled 的 App 生效；启动/关闭类任务跳过（此时不在大厅）。
        用户清完体力后在面板点「继续」（或直接删 state/pause.flag）即恢复；
        若恢复后仍为满，记一条 warning 并按人工放行继续（避免再次卡死）。
        """
        cfg = getattr(self, "_stamina_cfg", None)
        if not cfg:
            return
        if (task_meta or {}).get("skip_preflight") or (task_meta or {}).get("always_run"):
            return
        if (task_meta or {}).get("stamina_skip"):
            return
        info = read_stamina(self.device, cfg.get("crop"), self.templates_dir)
        if info is None:
            return
        self._stamina = info
        if not info["full"]:
            return
        log.warning("[flow_pipeline] ⏸ 体力已满（%d/%d，%s），任务「%s」前暂停，等待清理体力…",
                    info["cur"], info["cap"], pkg, task_meta.get("name", task_meta.get("id")))
        mark_full(pkg, info)
        self._live({"running": True, "phase": "paused", "pkg": pkg,
                    "task_id": task_meta.get("id"), "task_name": task_meta.get("name"),
                    "status": "stamina_full",
                    "reason": "体力已满 %d/%d，等待人工清理" % (info["cur"], info["cap"]),
                    "stamina": info, "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        self._wait_if_paused(pkg, label="体力已满 %d/%d，等待清理" % (info["cur"], info["cap"]))
        time.sleep(1.0)
        again = read_stamina(self.device, cfg.get("crop"), self.templates_dir)
        if again is not None:
            self._stamina = again
            if again["full"]:
                log.warning("[flow_pipeline] ⚠ 恢复后体力仍为满（%d/%d），按人工放行继续",
                            again["cur"], again["cap"])
        clear_alert()

    def _run_task(self, pkg, task_meta, app_state=None):
        task_id = task_meta["id"]
        # 71 轮：每个子任务边界也检查暂停（App 内多任务时逐任务可停）
        self._wait_if_paused(pkg, label="任务「%s」开始前" % task_meta.get("name", task_id))
        name = task_meta.get("name", task_id)
        flow = task_load(pkg, task_id)
        if flow is None:
            log.error("[flow_pipeline] 任务 %s/%s flow 文件缺失，跳过", pkg, task_id)
            add_failure(pkg, [task_id], "flow 文件缺失", pipeline="flow")
            return
        # 静态校验（error 级阻断，warning 放行）
        errs = [x for x in validate_flow(flow) if x.get("level") == "error"]
        if errs:
            log.error("[flow_pipeline] 任务 %s/%s 校验未通过，跳过：%s",
                      pkg, task_id, errs[0]["msg"])
            add_failure(pkg, [task_id], "校验未通过: %s" % errs[0]["msg"], pipeline="flow")
            return
        # 真实设备执行器（模板目录绑定 pkg）
        executor = FlowDeviceExecutor(device=self.device,
                                       templates_dir=self.templates_dir,
                                       package=pkg)
        # P0：任务契约守卫。未配置 guard 的 App 自动 no-op，保持旧行为。
        guard = FlowGuard(pkg, self.device, executor, load_meta(pkg) or {})
        # 任务级前置自愈（可选，meta.guard.preflight_action）：断点续跑会跳过「启动游戏」，
        # 若 App 被留在更新/弹窗界面，后续任务会连环失败——每个任务开跑前先过一遍。
        try:
            _pre_cfg = ((load_meta(pkg) or {}).get("guard") or {})
            _pre_action = (_pre_cfg.get("preflight_action") or "").strip() if isinstance(_pre_cfg, dict) else ""
        except Exception:  # noqa: BLE001
            _pre_action = ""
        if _pre_action and not guard.is_startup(task_meta) and not (task_meta or {}).get("skip_preflight"):
            try:
                if not self.device.is_foreground(pkg):
                    # 2026-12-11：任务中途 App 被杀后，旧逻辑只写一行日志就放行，任务在桌面上
                    # 空转 40 分钟（锚点 task5 转了 2037 步）。改为主动拉起，拉不起来就快速跳过。
                    log.warning("[flow_pipeline] 任务 %s/%s 前置：App 不在前台，尝试拉起", pkg, task_id)
                    try:
                        self.device.start_app(pkg)
                    except Exception as e:  # noqa: BLE001
                        log.warning("[flow_pipeline] 拉起异常：%s", e)
                    _deadline = time.time() + 40
                    while time.time() < _deadline:
                        if self.device.is_foreground(pkg):
                            break
                        time.sleep(3)
                    if not self.device.is_foreground(pkg):
                        log.error("[flow_pipeline] 任务 %s/%s 跳过：App 拉起失败（不在前台）", pkg, task_id)
                        add_failure(pkg, [task_id], "App 未在前台且拉起失败", pipeline="flow")
                        return
                    log.info("[flow_pipeline] 任务 %s/%s 前置：App 已拉起，等待 15s 进界面", pkg, task_id)
                    time.sleep(15)
                _ok = bool(executor.execute_action(
                    {"id": "n_preflight", "name": "前置自愈", "type": "action",
                     "config": {"action": _pre_action}},
                    {"pkg": pkg}))
                if not _ok:
                    # 弹窗多的 App 单次自愈可能被打断：同一动作用再跑一次，仍失败则按契约判失败
                    log.info("[flow_pipeline] 任务 %s/%s 前置自愈未成功，重试一次", pkg, task_id)
                    _ok = bool(executor.execute_action(
                        {"id": "n_preflight2", "name": "前置自愈重试", "type": "action",
                         "config": {"action": _pre_action}},
                        {"pkg": pkg}))
                log.info("[flow_pipeline] 任务 %s/%s 前置自愈：%s（%s）", pkg, task_id,
                         "ok" if _ok else "fail",
                         getattr(executor, "last_error", "") or "-")
            except Exception as e:  # noqa: BLE001
                log.warning("[flow_pipeline] 任务 %s/%s 前置自愈异常（忽略）：%s", pkg, task_id, e)

        # 2026-12-10：体力满 → 任务边界暂停并通知（用户要求先清体力再继续）。
        # 放在前置自愈之后：此时已回大厅，体力条可读；关闭任务/启动任务不检查。
        self._stamina_gate(pkg, task_meta)

        def _mark_blocked(reason):
            if app_state is not None:
                app_state["blocked"] = True
                app_state["block_reason"] = reason
            self._live({"running": False, "phase": "app_blocked", "pkg": pkg,
                        "task_id": task_id, "task_name": name, "status": "blocked",
                        "reason": reason, "ts": time.strftime("%Y-%m-%d %H:%M:%S")})

        # 前置：启动类任务豁免；其余任务先 canary（每 App 一次），再确保回大厅。
        if guard.enabled and not guard.is_startup(task_meta):
            if app_state is None or not app_state.get("canary_ok"):
                ok, detail = guard.canary()
                if not ok:
                    log.error("[flow_pipeline] 任务 %s/%s canary 失败：%s", pkg, task_id, detail)
                    add_failure(pkg, [task_id], "canary失败: %s" % detail, pipeline="flow",
                                detail="stage=canary contract=blocked")
                    _mark_blocked("canary失败: %s" % detail)
                    return
                if app_state is not None:
                    app_state["canary_ok"] = True
            ok, detail = guard.ensure_lobby()
            if not ok:
                log.error("[flow_pipeline] 任务 %s/%s 前置回大厅失败：%s", pkg, task_id, detail)
                add_failure(pkg, [task_id], "前置回大厅失败: %s" % detail, pipeline="flow",
                            detail="stage=preflight contract=blocked")
                _mark_blocked("前置回大厅失败: %s" % detail)
                return

        runner = FlowRunner(executor, flow)
        log.info("[flow_pipeline] 执行任务 %s/%s：「%s」", pkg, task_id, name)
        # 61 轮：实时进度上报 — 守护线程每 500ms 从 runner.node_recs 取「已进入未退出」的
        # 节点（= 正在执行），原子写 pipeline_live.json。读取方：面板 /api/pipeline/live、
        # 控制台「跳转到运行中任务画布」。上报失败静默，绝不影响执行主链路。
        stop_ev = threading.Event()

        def _monitor():
            while not stop_ev.wait(0.5):
                cur = None
                try:
                    for rec in reversed(runner.node_recs):
                        if rec.get("exit") is None:
                            cur = rec
                            break
                except Exception:  # noqa: BLE001
                    cur = None
                self._live({"running": True, "phase": "task", "pkg": pkg,
                            "task_id": task_id, "task_name": name,
                            "node_id": cur.get("id") if cur else None,
                            "node_name": cur.get("name") if cur else None,
                            "node_type": cur.get("type") if cur else None,
                            "steps": runner.steps,
                            "ts": time.strftime("%Y-%m-%d %H:%M:%S")})

        th = threading.Thread(target=_monitor, daemon=True)
        th.start()
        summary = None
        run_err = None
        try:
            summary = runner.run()
        except Exception as e:  # noqa: BLE001
            run_err = e
        finally:
            stop_ev.set()  # 先停上报线程，再落任务结束状态

        def _persist(summary_obj, contract_status, contract_reason, stage):
            rec = dict(summary_obj or {})
            rec["engine_status"] = rec.get("status", "error")
            rec["contract_status"] = contract_status
            rec["contract_reason"] = contract_reason
            rec["status"] = contract_status
            rec["guard"] = {"enabled": guard.enabled, "stage": stage}
            old_note = rec.get("note", "")
            rec["note"] = "任务「%s」：%s%s" % (
                name, old_note,
                ("（契约=%s：%s）" % (contract_status, contract_reason)) if contract_reason else
                ("（契约=%s）" % contract_status),
            )
            rid = None
            try:
                rid = save_run_log(pkg, rec)
            except Exception:  # noqa: BLE001
                pass
            if self._checkpoint and contract_status in ("ok", "skipped"):
                self._checkpoint.complete(self._task_key)
            if rid and contract_status in ("ok", "skipped"):
                try:
                    auto_resolve(pkg, task_id,
                                 "后续运行成功（%s/%s）" % (rid, contract_status),
                                 pipeline="flow")
                except Exception as e:  # noqa: BLE001
                    log.warning("[flow_pipeline] 自动归档失败 %s/%s：%s", pkg, task_id, e)
            return rid

        if run_err is not None:
            log.error("[flow_pipeline] 任务 %s/%s 运行异常：%s", pkg, task_id, run_err)
            summary = {"status": "error", "note": "运行异常: %s" % run_err,
                       "steps": getattr(runner, "steps", 0),
                       "nodes": list(getattr(runner, "node_recs", [])),
                       "events": list(getattr(runner, "events", [])),
                       "started": getattr(runner, "started", None),
                       "finished": getattr(runner, "finished", None)}
            contract_status = "failed"
            contract_reason = "运行异常: %s" % run_err
            post_ok = True
            post_detail = ""
            if guard.enabled and not guard.is_postflight_skip(task_meta):
                post_ok, post_detail = guard.ensure_lobby()
                if not post_ok:
                    contract_status = "blocked"
                    contract_reason = "运行异常且收尾回大厅失败: %s" % post_detail
                    _mark_blocked(contract_reason)
            add_failure(pkg, [task_id], "契约=%s: %s" % (contract_status, contract_reason),
                        pipeline="flow", detail="stage=run engine=error")
            _persist(summary, contract_status, contract_reason, "run_error")
            self._live({"running": False, "phase": "task_done", "pkg": pkg,
                        "task_id": task_id, "task_name": name, "status": contract_status,
                        "contract_status": contract_status, "engine_status": "error",
                        "steps": summary.get("steps", 0),
                        "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
            return

        status = summary.get("status", "error")
        contract_status, contract_reason = classify_summary(summary)

        # 86 轮：维护画面命中 → 标记 app_state，本 App 剩余任务全部跳过
        if status == "maintenance":
            log.warning("[flow_pipeline] ⚠ App %s 检测到维护画面（%s），跳过剩余任务",
                        pkg, summary.get("note", ""))
            contract_status = "blocked"
            contract_reason = "维护/停服画面: %s" % summary.get("note", "")
            if app_state is not None:
                app_state["maintenance"] = True
            add_failure(pkg, [task_id], contract_reason, pipeline="flow",
                        detail="stage=maintenance engine=maintenance")
            _persist(summary, contract_status, contract_reason, "maintenance")
            self._live({"running": False, "phase": "task_done", "pkg": pkg,
                        "task_id": task_id, "task_name": name, "status": contract_status,
                        "contract_status": contract_status, "engine_status": status,
                        "steps": summary.get("steps", 0),
                        "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
            return

        # 后置：任务结束后统一尝试回大厅；启动主任务（仅 am_start + wait）不做，
        # 由紧随其后的启动清理任务负责落到大厅。回不去 → App blocked，阻断扩散。
        post_ok = True
        post_detail = ""
        if guard.enabled and not guard.is_postflight_skip(task_meta):
            post_ok, post_detail = guard.ensure_lobby()
            if not post_ok:
                contract_status = "blocked"
                contract_reason = "收尾回大厅失败：%s（engine=%s）" % (post_detail, status)
                _mark_blocked(contract_reason)

        if contract_status in ("failed", "blocked"):
            log.warning("[flow_pipeline] 任务 %s/%s 结束：契约=%s（%s）",
                        pkg, task_id, contract_status, contract_reason)
            add_failure(pkg, [task_id], "契约=%s: %s" % (contract_status, contract_reason),
                        pipeline="flow", detail="stage=postflight engine=%s" % status)
        elif contract_status == "skipped":
            log.info("[flow_pipeline] 任务 %s/%s 跳过（%s）", pkg, task_id, contract_reason)
        else:
            log.info("[flow_pipeline] 任务 %s/%s 完成（%d 步）", pkg, task_id,
                     summary.get("steps", 0))

        self._live({"running": False, "phase": "task_done", "pkg": pkg,
                    "task_id": task_id, "task_name": name, "status": contract_status,
                    "contract_status": contract_status, "engine_status": status,
                    "steps": summary.get("steps", 0),
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        # 运行台账（面板 /api/flows/<pkg>/logs 可见）
        _persist(summary, contract_status, contract_reason, "done")
