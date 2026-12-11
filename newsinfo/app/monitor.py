from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import datetime
from typing import Any

from app.bili_service import bili_service
from app.config import DynamicRecord, RENDERS_DIR, RecordStatus, TargetUp, storage
from app.dynamic_parser import ParsedDynamic, enrich_dynamic_with_opus, parse_dynamic_item
from app.qqbot_service import qqbot_service
from app.renderer import render_dynamic_to_image
from app.snowluma_service import snowluma_service
from app.webhook import send_webhook

logger = logging.getLogger(__name__)


def get_dynamic_type_label(dyn: ParsedDynamic) -> str:
    if dyn.dynamic_type == "DYNAMIC_TYPE_FORWARD":
        return "转发"
    if dyn.is_opus_article or dyn.dynamic_type == "DYNAMIC_TYPE_ARTICLE":
        return "长文章"
    if dyn.video is not None:
        return dyn.video.badge or "投稿视频"
    if dyn.live is not None:
        return "直播"
    if dyn.article is not None:
        return dyn.article.label or "专栏"
    if dyn.images:
        return "图文"
    return "纯文字"


def get_dynamic_summary(dyn: ParsedDynamic) -> str:
    src = (
        dyn.title
        or dyn.plain_text
        or (dyn.video.title if dyn.video else "")
        or (dyn.live.title if dyn.live else "")
        or (dyn.article.title if dyn.article else "")
        or (f"转发 @{dyn.orig.author_name}: {dyn.orig.title or dyn.orig.plain_text}" if dyn.orig else "")
        or dyn.pub_action
    )
    return src.replace("\n", " ").strip()[:140]


class MonitorManager:
    """后台动态轮询监控管理器（以 DynamicRecord 作为防重基线单一数据源）"""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._poll_lock = asyncio.Lock()
        self._logs: deque[dict[str, str]] = deque(maxlen=150)
        self.last_check_at: str = ""
        self.last_error: str = ""

    def log(self, level: str, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._logs.appendleft({"time": ts, "level": level, "message": message})
        if level == "ERROR":
            logger.error(message)
        elif level == "WARN":
            logger.warning(message)
        else:
            logger.info(message)

    def get_logs(self) -> list[dict[str, str]]:
        return list(self._logs)

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="bili-dynamic-monitor")
        self.log("INFO", "后台动态监控循环已启动")

    async def stop(self) -> None:
        if not self.is_running:
            return
        self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except asyncio.TimeoutError:
                self._task.cancel()
        self._task = None
        self.log("INFO", "后台动态监控循环已停止")

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = storage.load_config()
            if cfg.monitor_enabled:
                await self.poll_once()
            interval = max(10, int(cfg.poll_interval or 60))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    @staticmethod
    def _sort_key(dyn: ParsedDynamic) -> tuple[int, int]:
        try:
            did_num = int(dyn.dynamic_id)
        except Exception:
            did_num = 0
        return (int(dyn.pub_ts or 0), did_num)

    @classmethod
    def _pick_latest_by_time(cls, parsed_list: list[ParsedDynamic]) -> ParsedDynamic:
        """按发布时间选取最新的一条动态，避免误抓旧的置顶动态"""
        non_top = [d for d in parsed_list if not d.is_top]
        candidates = non_top if non_top else parsed_list
        latest_non_top = max(candidates, key=cls._sort_key)
        top_items = [d for d in parsed_list if d.is_top]
        if top_items:
            latest_top = max(top_items, key=cls._sort_key)
            if latest_top.pub_ts > 0 and latest_top.pub_ts > latest_non_top.pub_ts:
                return latest_top
        return latest_non_top

    @staticmethod
    def _build_record(
        dyn: ParsedDynamic,
        status: RecordStatus,
        image_filename: str = "",
        push_message: str = "",
    ) -> DynamicRecord:
        return DynamicRecord(
            dynamic_id=dyn.dynamic_id,
            uid=dyn.uid,
            author_name=dyn.author_name,
            dynamic_type=dyn.dynamic_type,
            type_label=get_dynamic_type_label(dyn),
            pub_time=dyn.pub_time,
            pub_ts=dyn.pub_ts,
            summary=get_dynamic_summary(dyn),
            dynamic_url=dyn.dynamic_url,
            status=status,
            image_filename=image_filename,
            recorded_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            push_message=push_message,
        )

    async def poll_once(self) -> dict[str, Any]:
        if self._poll_lock.locked():
            return {"status": "busy", "message": "正在执行上一轮检查，请稍候"}

        async with self._poll_lock:
            cfg = storage.load_config()
            enabled_targets = [t for t in cfg.targets if t.enabled]
            self.last_check_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.last_error = ""

            if not enabled_targets:
                return {"status": "ok", "new_count": 0, "message": "没有启用的监控 UP 主"}

            new_count = 0
            baseline_count = 0
            errors: list[str] = []

            for target in enabled_targets:
                try:
                    added, baselined = await self._check_target(target, cfg)
                    new_count += added
                    baseline_count += baselined
                except Exception as exc:
                    err_msg = f"检查 UP主 {target.name or target.uid} 失败: {exc}"
                    errors.append(err_msg)
                    self.last_error = err_msg
                    self.log("ERROR", err_msg)
                await asyncio.sleep(1.0)

            if new_count > 0:
                self.log("INFO", f"本轮检查完成，新识别 {new_count} 条动态")
            return {
                "status": "ok",
                "new_count": new_count,
                "baseline_count": baseline_count,
                "errors": errors,
                "checked_at": self.last_check_at,
                "message": (
                    f"检查完成：新识别 {new_count} 条动态"
                    + (f"，初始化录入 {baseline_count} 条基线" if baseline_count else "")
                ),
            }

    async def _check_target(self, target: TargetUp, cfg: Any) -> tuple[int, int]:
        raw_items = await bili_service.fetch_user_dynamics(target.uid)
        if not raw_items:
            return 0, 0

        parsed_list = [parse_dynamic_item(x) for x in raw_items if x.get("id_str") or x.get("id")]
        if not parsed_list:
            return 0, 0

        seen_set = storage.get_seen_ids_by_uid(target.uid)

        # 首次初始化该 UP 主：将当前页已有动态写入基线记录，避免历史刷屏
        if not seen_set:
            baseline_records = [
                self._build_record(d, status="baseline", push_message="初始化基线（防重复抓取）")
                for d in parsed_list
            ]
            storage.upsert_many_records(baseline_records, max_items=cfg.max_records)
            self.log(
                "INFO",
                f"已为 {target.name or target.uid} 建立基线（录入 {len(baseline_records)} 条历史动态）",
            )
            if cfg.skip_initial_push:
                return 0, len(baseline_records)

            latest = self._pick_latest_by_time(parsed_list)
            if not target.include_forward and latest.dynamic_type == "DYNAMIC_TYPE_FORWARD":
                storage.update_record(latest.dynamic_id, status="ignored", push_message="按配置忽略转发动态")
                return 0, len(baseline_records)
            await self.render_and_push(latest, push=self._has_any_auto_push_channel(cfg))
            return 1, len(baseline_records)

        # 已有基线：找出所有未记录过的新动态，按发布时间从旧到新依次处理
        unseen = [d for d in parsed_list if d.dynamic_id and d.dynamic_id not in seen_set]
        if not unseen:
            return 0, 0

        processed = 0
        for dyn in sorted(unseen, key=self._sort_key):
            if not target.include_forward and dyn.dynamic_type == "DYNAMIC_TYPE_FORWARD":
                rec = self._build_record(dyn, status="ignored", push_message="按配置忽略转发动态（已记入基线）")
                storage.upsert_record(rec, max_items=cfg.max_records)
                self.log("INFO", f"已忽略 {dyn.author_name} 的转发动态 {dyn.dynamic_id}")
                continue
            await self.render_and_push(dyn, push=self._has_any_auto_push_channel(cfg))
            processed += 1

        return processed, 0

    async def sync_baseline_for_uid(self, uid: int) -> int:
        """手动拉取指定 UP 主当前页动态并写入基线记录（不推送、不覆盖已有已推记录）"""
        cfg = storage.load_config()
        raw_items = await bili_service.fetch_user_dynamics(uid)
        parsed_list = [parse_dynamic_item(x) for x in raw_items if x.get("id_str") or x.get("id")]
        if not parsed_list:
            return 0
        recs = [
            self._build_record(d, status="baseline", push_message="手动同步基线（防重复推送）")
            for d in parsed_list
        ]
        storage.upsert_many_records(recs, max_items=cfg.max_records)
        self.log("INFO", f"已手动同步 UID {uid} 基线，共录入 {len(recs)} 条动态")
        return len(recs)

    async def _enrich_if_opus(self, dyn: ParsedDynamic) -> None:
        if dyn.is_opus_article and dyn.opus_id.isdigit() and not dyn.opus_paragraphs:
            try:
                opus_info = await bili_service.fetch_opus_detail(int(dyn.opus_id))
                enrich_dynamic_with_opus(dyn, opus_info)
            except Exception as exc:
                self.log("WARN", f"拉取 Opus 完整详情失败 ({dyn.opus_id})，回退为摘要渲染: {exc}")
        if dyn.orig is not None:
            await self._enrich_if_opus(dyn.orig)

    @staticmethod
    def _has_any_auto_push_channel(cfg: Any) -> bool:
        if cfg.webhook.enabled and (cfg.webhook.url or "").strip():
            return True
        if cfg.qqbot.enabled and any(b.enabled for b in cfg.qqbot.bindings):
            return True
        if cfg.snowluma.enabled and any(t.enabled for t in cfg.snowluma.targets):
            return True
        return False

    async def dispatch_push(
        self,
        dyn: ParsedDynamic,
        image_path: Any,
        *,
        use_webhook: bool = False,
        qq_binding_ids: list[str] | None = None,
        sl_target_ids: list[str] | None = None,
        force: bool = False,
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        cfg = storage.load_config()
        results: list[dict[str, Any]] = []

        if use_webhook:
            ok, msg = await send_webhook(cfg.webhook, dyn, image_path, force=force)
            results.append({"channel": "webhook", "name": "Webhook", "ok": ok, "message": msg})

        target_ids = list(qq_binding_ids or [])
        if target_ids:
            by_id = {b.id: b for b in cfg.qqbot.bindings}
            for bid in target_ids:
                binding = by_id.get(bid)
                if binding is None:
                    results.append({"channel": "qqbot", "name": bid, "ok": False, "message": "绑定目标不存在"})
                    continue
                ok, msg = await qqbot_service.send_dynamic_image(binding, dyn, image_path, cfg=cfg.qqbot)
                results.append({"channel": "qqbot", "name": binding.name or bid, "ok": ok, "message": msg})

        sl_ids = list(sl_target_ids or [])
        if sl_ids:
            sl_by_id = {t.id: t for t in cfg.snowluma.targets}
            for tid in sl_ids:
                sl_t = sl_by_id.get(tid)
                if sl_t is None:
                    results.append({"channel": "snowluma", "name": tid, "ok": False, "message": "SnowLuma 目标不存在"})
                    continue
                ok, msg = await snowluma_service.send_dynamic_image(sl_t, dyn, image_path, cfg=cfg.snowluma)
                label = f"SL·{sl_t.name or sl_t.target_id}"
                results.append({"channel": "snowluma", "name": label, "ok": ok, "message": msg})

        if not results:
            return False, "未选择任何可用的推送渠道", results

        all_ok = all(r["ok"] for r in results)
        any_ok = any(r["ok"] for r in results)
        summary = " | ".join(f"{r['name']}: {r['message']}" for r in results)
        return (all_ok or any_ok), summary, results

    async def render_and_push(
        self,
        dyn: ParsedDynamic,
        push: bool = False,
        force_push: bool = False,
        preserve_status: RecordStatus | None = None,
    ) -> DynamicRecord:
        cfg = storage.load_config()

        # 监控捕获到新动态且启用了 SnowLuma 自动推送时，先发一条纯文字预告，再耗时拉图渲染
        if push and cfg.snowluma.enabled:
            pre_targets = [t for t in cfg.snowluma.targets if t.enabled]
            for sl_t in pre_targets:
                try:
                    ok_pre, msg_pre = await snowluma_service.send_pre_notice(sl_t, dyn, cfg=cfg.snowluma)
                    label = f"SL·{sl_t.name or sl_t.target_id}"
                    self.log("INFO" if ok_pre else "WARN", f"动态 {dyn.dynamic_id} 预通知 ({label}): {msg_pre}")
                except Exception as exc:
                    self.log("WARN", f"动态 {dyn.dynamic_id} 预通知发送异常: {exc}")

        await self._enrich_if_opus(dyn)
        filename = f"dyn_{dyn.uid}_{dyn.dynamic_id}.png"
        out_path = RENDERS_DIR / filename

        await render_dynamic_to_image(dyn, out_path)
        self.log("INFO", f"已渲染动态拼图: {dyn.author_name} ({dyn.dynamic_id})")

        status: RecordStatus = preserve_status or "detected"
        push_msg = "已识别并生成拼图（未启用自动推送渠道）"

        if push or force_push:
            use_wh = bool(cfg.webhook.enabled and (cfg.webhook.url or "").strip())
            qq_ids = [b.id for b in cfg.qqbot.bindings if b.enabled] if cfg.qqbot.enabled else []
            sl_ids = [t.id for t in cfg.snowluma.targets if t.enabled] if cfg.snowluma.enabled else []
            if use_wh or qq_ids or sl_ids:
                ok, push_msg, _ = await self.dispatch_push(
                    dyn,
                    out_path,
                    use_webhook=use_wh,
                    qq_binding_ids=qq_ids,
                    sl_target_ids=sl_ids,
                    force=force_push,
                )
                status = "pushed" if ok else "push_failed"
                self.log("INFO" if ok else "WARN", f"动态 {dyn.dynamic_id} 推送结果: {push_msg}")

        rec = self._build_record(dyn, status=status, image_filename=filename, push_message=push_msg)
        storage.upsert_record(rec, max_items=cfg.max_records)
        return rec

    async def preview_latest_dynamic(self, uid: int, push: bool = False) -> DynamicRecord:
        raw_items = await bili_service.fetch_user_dynamics(uid)
        if not raw_items:
            raise ValueError("未获取到该 UP 主的动态（可能未登录、UID 无效或该 UP 主暂无动态）")
        parsed_list = [parse_dynamic_item(x) for x in raw_items if x.get("id_str") or x.get("id")]
        if not parsed_list:
            raise ValueError("未解析到有效动态内容")
        dyn = self._pick_latest_by_time(parsed_list)
        existing = storage.get_record(dyn.dynamic_id)
        keep_status: RecordStatus | None = existing.status if existing and not push else None
        return await self.render_and_push(dyn, push=push, force_push=push, preserve_status=keep_status)

    async def ensure_record_preview(self, dynamic_id: str, regenerate: bool = False) -> DynamicRecord:
        """对任意已记录/基线动态按需获取或即时渲染拼图"""
        rec = storage.get_record(dynamic_id)
        if rec is None:
            raise ValueError("记录中不存在该动态")

        if not regenerate and rec.image_filename and (RENDERS_DIR / rec.image_filename).exists():
            return rec

        if not dynamic_id.isdigit():
            raise ValueError("无效的动态 ID")

        raw_item = await bili_service.fetch_dynamic_detail(int(dynamic_id))
        if not raw_item:
            raise ValueError("未能从 B站获取该动态详情（可能已被删除）")

        dyn = parse_dynamic_item(raw_item)
        await self._enrich_if_opus(dyn)
        filename = f"dyn_{dyn.uid or rec.uid}_{dyn.dynamic_id or dynamic_id}.png"
        out_path = RENDERS_DIR / filename
        await render_dynamic_to_image(dyn, out_path)
        self.log("INFO", f"已按需生成基线动态拼图: {rec.author_name} ({dynamic_id})")

        updated = storage.update_record(dynamic_id, image_filename=filename)
        return updated or rec

    async def push_record(
        self,
        dynamic_id: str,
        *,
        use_webhook: bool | None = None,
        qq_binding_ids: list[str] | None = None,
        sl_target_ids: list[str] | None = None,
    ) -> tuple[bool, str, DynamicRecord, list[dict[str, Any]]]:
        cfg = storage.load_config()
        rec = await self.ensure_record_preview(dynamic_id, regenerate=False)
        img_path = RENDERS_DIR / rec.image_filename
        dyn = ParsedDynamic(
            dynamic_id=rec.dynamic_id,
            dynamic_type=rec.dynamic_type,
            uid=rec.uid,
            author_name=rec.author_name,
            author_face="",
            pub_time=rec.pub_time,
            plain_text=rec.summary,
            dynamic_url=rec.dynamic_url,
        )

        # 未显式指定目标时，默认推给所有已启用的渠道
        if use_webhook is None and qq_binding_ids is None and sl_target_ids is None:
            use_wh = bool(cfg.webhook.url.strip()) and (
                cfg.webhook.enabled or (not cfg.qqbot.bindings and not cfg.snowluma.targets)
            )
            qq_ids = [b.id for b in cfg.qqbot.bindings if b.enabled] if cfg.qqbot.enabled else []
            sl_ids = [t.id for t in cfg.snowluma.targets if t.enabled] if cfg.snowluma.enabled else []
        else:
            use_wh = bool(use_webhook)
            qq_ids = list(qq_binding_ids or [])
            sl_ids = list(sl_target_ids or [])

        ok, msg, details = await self.dispatch_push(
            dyn,
            img_path,
            use_webhook=use_wh,
            qq_binding_ids=qq_ids,
            sl_target_ids=sl_ids,
            force=True,
        )
        updated = storage.update_record(
            dynamic_id,
            status="pushed" if ok else "push_failed",
            push_message=msg,
        )
        self.log("INFO" if ok else "WARN", f"手动推送动态 {dynamic_id}: {msg}")
        return ok, msg, updated or rec, details


monitor_manager = MonitorManager()
