# -*- coding: utf-8 -*-
"""P0 任务契约层：前置检查、canary、收尾回大厅、结果状态映射。

设计原则：
- 只在 App 的 meta.json 配置了 `guard` 时才启用，未配置的 App 保持旧行为。
- 启动类任务（startup）不做前置大厅守卫，避免把正常冷启动挡在门外。
- 任务结束统一走收尾；回不到大厅则标记 App blocked，后续任务不再扩散。
- 这里只做“可观测的守卫”，不修改具体 flow 图；结果断言仍在 flow 内逐步补齐。
"""
import logging
import time

log = logging.getLogger("autofw")

# 结果分类关键词。只用于把 flow 的 print 末节点/abort note 归入契约状态，
# 不替代 UI 断言；未知情况一律按 failed，避免假 ok。
_SKIP_WORDS = (
    "跳过", "已领", "未开", "无免费", "无票", "次数用尽", "未到时间",
    "已满", "空盘", "不可领取",
)
_FAIL_WORDS = ("失败", "未确认", "未出现", "异常", "错误", "超时", "无法")
_PARTIAL_WORDS = ("部分", "仅完成", "一半")
_TIMEOUT_WORDS = ("死循环", "迭代次数超限", "总步骤超限", "循环超限")
_BLOCK_WORDS = ("维护", "停服", "更新中")


def _last_print_name(summary):
    for rec in reversed(summary.get("nodes") or []):
        if rec.get("type") == "print" and rec.get("result") == "ok":
            return rec.get("name") or ""
    return ""


def classify_summary(summary):
    """把 flow summary 映射为契约状态，返回 (contract_status, reason)。

    contract_status: ok / skipped / failed / blocked / partial / paid_risk
    - ok：flow 正常结束，且调用方收尾回大厅成功（收尾结果由 pipeline 再覆盖）。
    - skipped：末节点明确是“已领/无票/次数用尽/未开”等跳过分支。
    - failed：动作/导航/超时失败。
    - blocked：维护画面，或收尾回不到大厅（由 pipeline 覆盖）。
    - partial：末节点明确只完成了一部分（如两个每日免费入口只领到一个）。
    - paid_risk：预留给后续付费守卫。
    """
    status = summary.get("status") or "error"
    note = summary.get("note") or ""
    if status == "ok":
        last_print = _last_print_name(summary)
        if any(w in last_print for w in _FAIL_WORDS):
            return "failed", "末节点失败：%s" % (last_print or "未命名")
        if any(w in last_print for w in _PARTIAL_WORDS):
            return "partial", "末节点部分完成：%s" % (last_print or "未命名")
        if any(w in last_print for w in _SKIP_WORDS):
            return "skipped", "末节点跳过：%s" % (last_print or "未命名")
        return "ok", ""
    if status == "maintenance":
        return "blocked", "维护/停服画面：%s" % note
    if status == "aborted":
        if any(w in note for w in _TIMEOUT_WORDS):
            return "failed", "循环/步骤超时：%s" % note
        return "failed", note or "flow aborted"
    return "failed", "engine=%s: %s" % (status, note)


class FlowGuard:
    """基于 App meta.guard 的轻量守卫。未配置时全部 no-op。"""

    def __init__(self, pkg, device, executor, meta):
        self.pkg = pkg
        self.device = device
        self.executor = executor
        cfg = (meta or {}).get("guard") or {}
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.lobby_cfg = self.cfg.get("lobby") or None
        self.enabled = bool(self.cfg.get("enabled")) and bool(self.lobby_cfg)
        self.startup_ids = set(self.cfg.get("startup_tasks") or [])
        self.startup_names = tuple(self.cfg.get("startup_names") or ("启动",))
        self.postflight_skip_ids = set(self.cfg.get("postflight_skip_tasks") or [])
        self.max_recover = max(1, int(self.cfg.get("max_recover_attempts") or 2))
        self.settle_ms = max(0, int(self.cfg.get("settle_ms") or 800))
        self.lobby_retries = max(1, int(self.cfg.get("lobby_retries") or 2))
        self.lobby_retry_ms = max(0, int(self.cfg.get("lobby_retry_ms") or 600))
        if self.cfg.get("enabled") and not self.lobby_cfg:
            log.warning("[guard] %s 配置了 enabled 但缺少 lobby 判定，按未启用处理", pkg)

    # ---------- 任务角色 ----------
    def is_startup(self, task_meta):
        tid = (task_meta or {}).get("id") or ""
        name = (task_meta or {}).get("name") or ""
        if (task_meta or {}).get("role") == "startup":
            return True
        if tid in self.startup_ids:
            return True
        return any(x and x in name for x in self.startup_names)

    def is_postflight_skip(self, task_meta):
        return ((task_meta or {}).get("id") or "") in self.postflight_skip_ids

    # ---------- 判定/动作 ----------
    def _check(self, cond):
        try:
            ok = bool(self.executor.evaluate_condition(
                {"id": "guard_check", "name": "守卫判定", "type": "condition",
                 "config": cond},
                {"pkg": self.pkg},
            ))
            if not ok:
                log.info("[guard] %s 判定未命中：%s", self.pkg, cond)
            return ok
        except Exception as e:  # noqa: BLE001
            log.warning("[guard] %s 判定异常：%s（%s）", self.pkg, cond, e)
            return False

    def _action(self, step):
        cfg = dict(step or {}) if isinstance(step, dict) else {"action": str(step)}
        action = (cfg.get("action") or "").strip()
        if not action:
            return False
        try:
            ok = bool(self.executor.execute_action(
                {"id": "guard_action", "name": "守卫恢复", "type": "action",
                 "config": cfg},
                {"pkg": self.pkg},
            ))
            # 显式 wait 动作自身已等待；其他动作给 UI 一点沉降时间。
            if not action.startswith("wait"):
                time.sleep(self.settle_ms / 1000.0)
            return ok
        except Exception as e:  # noqa: BLE001
            log.warning("[guard] %s 恢复动作失败：%s（%s）", self.pkg, action, e)
            return False

    def is_lobby(self):
        if not self.lobby_cfg:
            return True
        # OCR 对同一帧偶发漏字，模板也可能被瞬时特效遮挡：多抓几帧再判负。
        for i in range(self.lobby_retries):
            if self._check(self.lobby_cfg):
                return True
            if i + 1 < self.lobby_retries:
                time.sleep(self.lobby_retry_ms / 1000.0)
        return False

    def canary(self):
        """前台 + 大厅 canary。返回 (ok, detail)。"""
        if not self.enabled:
            return True, "guard 未启用"
        if not self.device.is_foreground(self.pkg):
            return False, "前台不是 %s" % self.pkg
        conds = self.cfg.get("canary") or [self.lobby_cfg]
        if isinstance(conds, dict):
            conds = [conds]
        for cond in conds:
            hit = False
            for i in range(self.lobby_retries):
                if self._check(cond):
                    hit = True
                    break
                if i + 1 < self.lobby_retries:
                    time.sleep(self.lobby_retry_ms / 1000.0)
            if not hit:
                return False, "canary 未命中：%s" % (cond,)
        return True, ""

    def ensure_lobby(self):
        """尝试把 App 拉回大厅；每个恢复动作后立即复检，避免在已回大厅时继续按键。"""
        if not self.enabled:
            return True, "guard 未启用"
        # 绝不在别的 App/桌面上按大厅键：任务若把 App 关掉，直接判 blocked。
        if not self.device.is_foreground(self.pkg):
            return False, "App 不在前台，拒绝盲点恢复"
        for attempt in range(1, self.max_recover + 1):
            if self.is_lobby():
                return True, ""
            log.warning("[guard] %s 不在大厅，恢复尝试 %d/%d", self.pkg, attempt, self.max_recover)
            for step in (self.cfg.get("recover") or []):
                if not self.device.is_foreground(self.pkg):
                    return False, "恢复过程中 App 失焦，停止盲点"
                self._action(step)
                if self.is_lobby():
                    log.info("[guard] %s 已回到大厅（attempt=%d）", self.pkg, attempt)
                    return True, ""
        return False, "连续 %d 次恢复后仍不在大厅" % self.max_recover
