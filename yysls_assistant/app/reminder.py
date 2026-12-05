from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime, timedelta
from typing import Any

from app.config import config_store
from app.db import UserBinding, db
from app.onebot_client import onebot_client
from app.yysls_api import yysls_api


def _is_quiet_hour(now_hour: int, start_h: int, end_h: int) -> bool:
    if start_h == end_h:
        return False
    if start_h < end_h:
        return start_h <= now_hour < end_h
    return now_hour >= start_h or now_hour < end_h


class ReminderScheduler:
    """后台定时错峰巡检：心力/体力达阈值单次锁提醒 + Token 临期提醒"""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._check_lock = asyncio.Lock()
        self.last_run_at: str = ""

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="yysls-reminder-loop")
        onebot_client.log("INFO", "[定时提醒] 后台巡检调度已启动")

    async def stop(self) -> None:
        if not self.is_running:
            return
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=3)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        self._task = None
        onebot_client.log("INFO", "[定时提醒] 后台巡检调度已停止")

    async def _loop(self) -> None:
        # 启动后先等 20 秒让 OneBot 和字典表就绪
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=20)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            cfg = config_store.load()
            if cfg.reminder.enabled:
                await self.run_once(ignore_quiet=False)
            min_m = max(5, int(cfg.reminder.poll_interval_minutes or 30))
            max_m = max(min_m, int(cfg.reminder.poll_interval_max_minutes or 60))
            interval_sec = random.uniform(min_m * 60.0, max_m * 60.0) if max_m > min_m else float(min_m * 60)
            next_dt = datetime.now() + timedelta(seconds=interval_sec)
            onebot_client.log(
                "INFO",
                f"[定时提醒] 下次巡检已随机安排在 {interval_sec / 60:.1f} 分钟后（约 {next_dt.strftime('%H:%M')}）",
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_sec)
            except asyncio.TimeoutError:
                pass

    async def _notify_user(self, binding: UserBinding, message: str, force_private: bool = False) -> None:
        if not force_private and binding.notify_mode == "group" and binding.notify_group_id > 0:
            await onebot_client.send_group(binding.notify_group_id, text=message, at_qq=binding.qq_id)
        else:
            await onebot_client.send_private(binding.qq_id, text=message)

    async def run_once(self, ignore_quiet: bool = False) -> dict[str, Any]:
        if self._check_lock.locked():
            return {"status": "busy", "message": "上一轮巡检尚未完成"}

        async with self._check_lock:
            cfg = config_store.load()
            rcfg = cfg.reminder
            self.last_run_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            if not ignore_quiet and rcfg.quiet_enabled:
                now_h = datetime.now().hour
                if _is_quiet_hour(now_h, rcfg.quiet_start_hour, rcfg.quiet_end_hour):
                    return {"status": "quiet", "message": f"当前处于免打扰时段 ({rcfg.quiet_start_hour}:00~{rcfg.quiet_end_hour}:00)"}

            bindings = [b for b in db.list_bindings() if b.remind_enabled]
            if not bindings:
                return {"status": "ok", "checked": 0, "reminded": 0, "message": "暂无开启提醒的绑定用户"}

            reminded = 0
            errors = 0
            random.shuffle(bindings)

            for idx, b in enumerate(bindings):
                try:
                    sent = await self._check_one_user(b, cfg)
                    reminded += sent
                except Exception as exc:
                    errors += 1
                    onebot_client.log("WARN", f"[定时提醒] 检查 QQ {b.qq_id} ({b.role_name}) 失败: {exc}")
                # 每位用户之间随机错峰 2.5~6.0 秒，温和调用接口
                if idx < len(bindings) - 1:
                    await asyncio.sleep(random.uniform(2.5, 6.0))

            return {
                "status": "ok",
                "checked": len(bindings),
                "reminded": reminded,
                "errors": errors,
                "checked_at": self.last_run_at,
                "message": f"巡检完成：检查 {len(bindings)} 人，触发 {reminded} 条提醒",
            }

    async def _check_one_user(self, b: UserBinding, cfg: Any) -> int:
        rcfg = cfg.reminder
        sent_count = 0

        # 1. Token 临期检查（始终走私聊）
        if b.token_exp_ts > 0:
            remain_days = (b.token_exp_ts - time.time()) / 86400.0
            if remain_days <= rcfg.token_expire_warn_days and not b.token_reminded:
                tip = (
                    f"【燕云小助手 · Token 临期提醒】\n"
                    f"你的角色「{b.role_name}」的小程序 Token 将于 {b.token_expires_at} 过期（约剩 {max(0, int(remain_days))} 天）。\n"
                    f"请抽空重新抓取 Token 并私聊发送 {cfg.onebot.command_prefix}绑定 <新Token> 更新。"
                )
                await self._notify_user(b, tip, force_private=True)
                db.update_binding_fields(b.qq_id, token_reminded=True)
                onebot_client.log("INFO", f"[定时提醒] 已向 QQ {b.qq_id} 发送 Token 临期提醒")
                sent_count += 1

        # 2. 拉取最新角色数据（同步更新 30 分钟缓存）
        data, _, _ = await yysls_api.get_regional_data(b, force_refresh=True)
        merge1 = data.get("merge1Vo") or {}
        xl_v, xl_m = int(merge1.get("xinliVal") or 0), int(merge1.get("xinliMaxVal") or 600)
        tl_v, tl_m = int(merge1.get("tiliVal") or 0), int(merge1.get("tiliMaxVal") or 2500)

        alerts: list[str] = []
        next_xl_flag = b.xinli_reminded
        next_tl_flag = b.tili_reminded

        # 心力单次提醒锁：超阈值提醒一次，回落至阈值 - 30 后自动重置
        if xl_v >= rcfg.xinli_threshold:
            if not b.xinli_reminded:
                alerts.append(f"• 心力已达 {xl_v}/{xl_m}，快溢出啦，记得上线清本！")
                next_xl_flag = True
        elif xl_v < max(0, rcfg.xinli_threshold - 30) and b.xinli_reminded:
            next_xl_flag = False

        # 体力单次提醒锁：超阈值提醒一次，回落至阈值 - 100 后自动重置
        if tl_v >= rcfg.tili_threshold:
            if not b.tili_reminded:
                alerts.append(f"• 体力已达 {tl_v}/{tl_m}，记得上线消耗体力！")
                next_tl_flag = True
        elif tl_v < max(0, rcfg.tili_threshold - 100) and b.tili_reminded:
            next_tl_flag = False

        if next_xl_flag != b.xinli_reminded or next_tl_flag != b.tili_reminded:
            db.update_binding_fields(b.qq_id, xinli_reminded=next_xl_flag, tili_reminded=next_tl_flag)

        if alerts:
            msg = f"【燕云小助手 · 资源提醒（{data.get('roleName') or b.role_name}）】\n" + "\n".join(alerts)
            await self._notify_user(b, msg, force_private=False)
            onebot_client.log("INFO", f"[定时提醒] 已通知 QQ {b.qq_id}（心力 {xl_v}/{xl_m}，体力 {tl_v}/{tl_m}）")
            sent_count += 1

        return sent_count


reminder_scheduler = ReminderScheduler()
