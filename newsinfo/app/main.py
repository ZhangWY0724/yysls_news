from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.bili_service import bili_service
from app.config import (
    BASE_DIR,
    RENDERS_DIR,
    AppConfig,
    QQBotConfig,
    SnowLumaConfig,
    SnowLumaTarget,
    TargetUp,
    WebhookConfig,
    ensure_data_dirs,
    storage,
)
from app.dynamic_parser import ParsedDynamic, RichTextSegment
from app.monitor import monitor_manager
from app.qqbot_service import qqbot_service
from app.renderer import render_dynamic_to_image
from app.snowluma_service import snowluma_service
from app.webhook import send_webhook

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


class _QuietPollingAccessFilter(logging.Filter):
    """过滤 WebUI 高频轮询的正常访问日志，保留错误响应与其它请求。"""

    _QUIET_PATHS = ("/api/status", "/api/logs")

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            try:
                method = str(args[1])
                path = str(args[2]).split("?", 1)[0]
                status = int(args[4])
            except (TypeError, ValueError):
                return True
            if method == "GET" and status in (200, 304) and path in self._QUIET_PATHS:
                return False
        return True


logging.getLogger("uvicorn.access").addFilter(_QuietPollingAccessFilter())

WEB_DIR = BASE_DIR / "web"


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_data_dirs()
    qqbot_service.set_logger(monitor_manager.log)
    snowluma_service.set_logger(monitor_manager.log)
    cfg = storage.load_config()
    if cfg.monitor_enabled:
        monitor_manager.start()
    if cfg.qqbot.enabled and cfg.qqbot.auto_connect and cfg.qqbot.app_id.strip() and cfg.qqbot.client_secret.strip():
        try:
            await qqbot_service.connect()
        except Exception as exc:
            monitor_manager.log("WARN", f"启动自动连接 QQBot 失败: {exc}")
    if cfg.snowluma.enabled and cfg.snowluma.auto_connect and cfg.snowluma.mode == "forward_ws" and cfg.snowluma.ws_url.strip():
        try:
            await snowluma_service.connect()
        except Exception as exc:
            monitor_manager.log("WARN", f"启动自动连接 SnowLuma 失败: {exc}")
    yield
    await monitor_manager.stop()
    await qqbot_service.disconnect()
    await snowluma_service.disconnect()


app = FastAPI(title="B站动态监控与拼图转发", lifespan=lifespan)

ensure_data_dirs()
app.mount("/renders", StaticFiles(directory=str(RENDERS_DIR)), name="renders")


class AddTargetReq(BaseModel):
    uid: int
    name: str = ""
    face: str = ""
    include_forward: bool = True


class UpdateTargetReq(BaseModel):
    enabled: bool | None = None
    include_forward: bool | None = None
    name: str | None = None


class UpdateQQBotSettingsReq(BaseModel):
    enabled: bool = False
    app_id: str = ""
    client_secret: str = ""
    sandbox: bool = False
    auto_connect: bool = True


class UpdateQQBotBindingReq(BaseModel):
    name: str | None = None
    enabled: bool | None = None


class UpdateSnowLumaSettingsReq(BaseModel):
    enabled: bool = False
    mode: Literal["forward_ws", "reverse_ws"] = "forward_ws"
    ws_url: str = "ws://127.0.0.1:3001"
    http_url: str = ""
    access_token: str = ""
    auto_connect: bool = True
    send_interval_sec: float = 2.0
    include_text: bool = True


class UpdateSnowLumaTargetsReq(BaseModel):
    targets: list[SnowLumaTarget] = []


class TestSnowLumaReq(BaseModel):
    target_type: Literal["group", "private"] = "group"
    target_id: int
    text: str = "【B站动态监控】SnowLuma OneBot v11 测试推送成功！"


class PushRecordReq(BaseModel):
    webhook: bool | None = None
    qq_binding_ids: list[str] | None = None
    sl_target_ids: list[str] | None = None


class UpdateSettingsReq(BaseModel):
    poll_interval: int | None = None
    monitor_enabled: bool | None = None
    skip_initial_push: bool | None = None
    webhook: WebhookConfig | None = None
    qqbot: UpdateQQBotSettingsReq | None = None
    snowluma: UpdateSnowLumaSettingsReq | None = None


@app.get("/")
async def index() -> FileResponse:
    html_file = WEB_DIR / "index.html"
    if not html_file.exists():
        raise HTTPException(status_code=404, detail="WebUI index.html 不存在")
    return FileResponse(html_file)


@app.websocket("/onebot/ws")
async def onebot_reverse_ws(ws: WebSocket) -> None:
    await snowluma_service.handle_reverse_ws(ws)


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    cfg = storage.load_config()
    login_info = await bili_service.get_login_status()
    return {
        "login": login_info,
        "monitor_running": monitor_manager.is_running,
        "last_check_at": monitor_manager.last_check_at,
        "last_error": monitor_manager.last_error,
        "record_counts": storage.count_records_by_uid(),
        "qqbot_status": qqbot_service.get_status(),
        "snowluma_status": snowluma_service.get_status(),
        "config": cfg.model_dump(),
    }


@app.post("/api/auth/qrcode")
async def api_start_qrcode() -> dict[str, Any]:
    try:
        return await bili_service.start_qrcode_login()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"生成二维码失败: {exc}") from exc


@app.get("/api/auth/qrcode/poll")
async def api_poll_qrcode() -> dict[str, Any]:
    return await bili_service.poll_qrcode_login()


@app.post("/api/auth/logout")
async def api_logout() -> dict[str, Any]:
    bili_service.logout()
    monitor_manager.log("INFO", "已退出 B站账号登录")
    return {"ok": True}


@app.get("/api/auth/followings")
async def api_followings(pn: int = 1, ps: int = 50, keyword: str = "") -> dict[str, Any]:
    try:
        data = await bili_service.fetch_self_followings(pn=pn, ps=ps)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cfg = storage.load_config()
    added_uids = {t.uid for t in cfg.targets}
    kw = keyword.strip().lower()
    items = []
    for it in data["items"]:
        if kw and kw not in it["name"].lower() and kw not in str(it["uid"]):
            continue
        items.append({**it, "added": it["uid"] in added_uids})

    return {
        "items": items,
        "total": data["total"],
        "pn": data["pn"],
        "ps": data["ps"],
    }


@app.post("/api/targets")
async def api_add_target(req: AddTargetReq) -> dict[str, Any]:
    cfg = storage.load_config()
    if any(t.uid == req.uid for t in cfg.targets):
        raise HTTPException(status_code=400, detail=f"UID {req.uid} 已在监控列表中")

    name = req.name.strip()
    face = req.face.strip()
    if not name or not face:
        try:
            info = await bili_service.fetch_up_info(req.uid)
            name = name or info.get("name", f"UID:{req.uid}")
            face = face or info.get("face", "")
        except Exception as exc:
            monitor_manager.log("WARN", f"获取 UID {req.uid} 昵称失败（仍会添加到列表）: {exc}")
            name = name or f"UID:{req.uid}"

    target = TargetUp(uid=req.uid, name=name, face=face, enabled=True, include_forward=req.include_forward)
    cfg.targets.append(target)
    storage.save_config(cfg)
    monitor_manager.log("INFO", f"已添加监控 UP 主: {target.name} ({target.uid})")
    return {"ok": True, "target": target.model_dump(), "targets": [t.model_dump() for t in cfg.targets]}


@app.patch("/api/targets/{uid}")
async def api_update_target(uid: int, req: UpdateTargetReq) -> dict[str, Any]:
    cfg = storage.load_config()
    found = None
    for t in cfg.targets:
        if t.uid == uid:
            if req.enabled is not None:
                t.enabled = req.enabled
            if req.include_forward is not None:
                t.include_forward = req.include_forward
            if req.name is not None:
                t.name = req.name
            found = t
            break
    if found is None:
        raise HTTPException(status_code=404, detail="未找到该 UP 主")
    storage.save_config(cfg)
    return {"ok": True, "target": found.model_dump()}


@app.delete("/api/targets/{uid}")
async def api_delete_target(uid: int) -> dict[str, Any]:
    cfg = storage.load_config()
    cfg.targets = [t for t in cfg.targets if t.uid != uid]
    storage.save_config(cfg)
    monitor_manager.log("INFO", f"已移除监控 UP 主: {uid}")
    return {"ok": True}


@app.post("/api/targets/{uid}/preview")
async def api_preview_target(uid: int, push: bool = False) -> dict[str, Any]:
    try:
        rec = await monitor_manager.preview_latest_dynamic(uid, push=push)
        return {"ok": True, "record": rec.model_dump()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/targets/{uid}/sync-baseline")
async def api_sync_baseline(uid: int) -> dict[str, Any]:
    try:
        count = await monitor_manager.sync_baseline_for_uid(uid)
        return {"ok": True, "count": count, "message": f"已同步 {count} 条动态到防重基线"}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/settings")
async def api_update_settings(req: UpdateSettingsReq) -> dict[str, Any]:
    cfg: AppConfig = storage.load_config()
    if req.poll_interval is not None:
        cfg.poll_interval = max(10, min(3600, req.poll_interval))
    if req.skip_initial_push is not None:
        cfg.skip_initial_push = req.skip_initial_push
    if req.webhook is not None:
        cfg.webhook = req.webhook
    if req.qqbot is not None:
        cfg.qqbot = QQBotConfig(
            enabled=req.qqbot.enabled,
            app_id=req.qqbot.app_id.strip(),
            client_secret=req.qqbot.client_secret.strip(),
            sandbox=req.qqbot.sandbox,
            auto_connect=req.qqbot.auto_connect,
            bindings=cfg.qqbot.bindings,
        )
    if req.snowluma is not None:
        cfg.snowluma = SnowLumaConfig(
            enabled=req.snowluma.enabled,
            mode=req.snowluma.mode,
            ws_url=req.snowluma.ws_url.strip(),
            http_url=req.snowluma.http_url.strip(),
            access_token=req.snowluma.access_token.strip(),
            auto_connect=req.snowluma.auto_connect,
            send_interval_sec=max(0.5, min(15.0, float(req.snowluma.send_interval_sec or 2.0))),
            include_text=req.snowluma.include_text,
            targets=cfg.snowluma.targets,
        )
    if req.monitor_enabled is not None:
        cfg.monitor_enabled = req.monitor_enabled

    storage.save_config(cfg)

    if cfg.monitor_enabled:
        monitor_manager.start()
    else:
        await monitor_manager.stop()

    monitor_manager.log("INFO", "已更新监控与 Webhook 配置")
    return {
        "ok": True,
        "config": cfg.model_dump(),
        "monitor_running": monitor_manager.is_running,
    }


@app.post("/api/monitor/poll")
async def api_poll_now() -> dict[str, Any]:
    return await monitor_manager.poll_once()


# ---------- 动态记录与防重基线接口 ----------

@app.get("/api/records")
async def api_records(uid: int | None = None, status: str = "", keyword: str = "") -> dict[str, Any]:
    all_records = storage.load_records()
    stats = {
        "total": len(all_records),
        "baseline": sum(1 for r in all_records if r.status == "baseline"),
        "pushed": sum(1 for r in all_records if r.status == "pushed"),
        "detected": sum(1 for r in all_records if r.status == "detected"),
        "push_failed": sum(1 for r in all_records if r.status == "push_failed"),
        "ignored": sum(1 for r in all_records if r.status == "ignored"),
    }

    kw = keyword.strip().lower()
    filtered = []
    for r in all_records:
        if uid is not None and r.uid != uid:
            continue
        if status and r.status != status:
            continue
        if kw and kw not in r.summary.lower() and kw not in r.author_name.lower() and kw not in r.dynamic_id:
            continue
        item = r.model_dump()
        item["has_image"] = bool(r.image_filename and (RENDERS_DIR / r.image_filename).exists())
        filtered.append(item)

    return {"items": filtered, "stats": stats}


@app.post("/api/records/{dynamic_id}/preview")
async def api_preview_record(dynamic_id: str, regenerate: bool = False) -> dict[str, Any]:
    try:
        rec = await monitor_manager.ensure_record_preview(dynamic_id, regenerate=regenerate)
        data = rec.model_dump()
        data["has_image"] = bool(rec.image_filename and (RENDERS_DIR / rec.image_filename).exists())
        return {"ok": True, "record": data}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/records/{dynamic_id}/push")
async def api_push_record(dynamic_id: str, req: PushRecordReq | None = None) -> dict[str, Any]:
    try:
        use_wh = req.webhook if req is not None else None
        qq_ids = req.qq_binding_ids if req is not None else None
        sl_ids = req.sl_target_ids if req is not None else None
        ok, msg, rec, details = await monitor_manager.push_record(
            dynamic_id,
            use_webhook=use_wh,
            qq_binding_ids=qq_ids,
            sl_target_ids=sl_ids,
        )
        return {"ok": ok, "message": msg, "record": rec.model_dump(), "details": details}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- SnowLuma (OneBot v11) 推送接口 ----------

@app.get("/api/snowluma/status")
async def api_snowluma_status() -> dict[str, Any]:
    cfg = storage.load_config()
    return {
        "status": snowluma_service.get_status(),
        "targets": [t.model_dump() for t in cfg.snowluma.targets],
    }


@app.post("/api/snowluma/connect")
async def api_snowluma_connect() -> dict[str, Any]:
    try:
        st = await snowluma_service.connect()
        return {"ok": True, "status": st}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/snowluma/disconnect")
async def api_snowluma_disconnect() -> dict[str, Any]:
    await snowluma_service.disconnect()
    monitor_manager.log("INFO", "[SnowLuma] 已主动断开连接")
    return {"ok": True, "status": snowluma_service.get_status()}


@app.get("/api/snowluma/groups")
async def api_snowluma_groups() -> dict[str, Any]:
    groups, updated_at = snowluma_service.get_cached_groups()
    if not groups and snowluma_service.get_status().get("connected"):
        try:
            groups = await snowluma_service.refresh_group_list()
            _, updated_at = snowluma_service.get_cached_groups()
        except Exception:
            pass
    cfg = storage.load_config()
    return {
        "groups": groups,
        "updated_at": updated_at,
        "targets": [t.model_dump() for t in cfg.snowluma.targets],
    }


@app.post("/api/snowluma/groups/refresh")
async def api_snowluma_groups_refresh() -> dict[str, Any]:
    try:
        groups = await snowluma_service.refresh_group_list()
        _, updated_at = snowluma_service.get_cached_groups()
        cfg = storage.load_config()
        return {
            "ok": True,
            "groups": groups,
            "updated_at": updated_at,
            "targets": [t.model_dump() for t in cfg.snowluma.targets],
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/snowluma/targets")
async def api_snowluma_save_targets(req: UpdateSnowLumaTargetsReq) -> dict[str, Any]:
    cfg = storage.load_config()
    dedup: dict[str, SnowLumaTarget] = {}
    for item in req.targets:
        if item.target_id <= 0:
            continue
        tid = f"{item.target_type}:{item.target_id}"
        dedup[tid] = SnowLumaTarget(
            id=tid,
            target_type=item.target_type,
            target_id=int(item.target_id),
            name=item.name.strip() or (f"群 {item.target_id}" if item.target_type == "group" else f"QQ {item.target_id}"),
            enabled=bool(item.enabled),
        )
    cfg.snowluma.targets = list(dedup.values())
    storage.save_config(cfg)
    en_cnt = sum(1 for t in cfg.snowluma.targets if t.enabled)
    monitor_manager.log("INFO", f"[SnowLuma] 已保存推送目标（共 {len(cfg.snowluma.targets)} 个，其中启用 {en_cnt} 个）")
    return {"ok": True, "targets": [t.model_dump() for t in cfg.snowluma.targets]}


@app.post("/api/snowluma/test")
async def api_snowluma_test(req: TestSnowLumaReq) -> dict[str, Any]:
    ok, msg = await snowluma_service.send_test_message(req.target_type, req.target_id, req.text)
    monitor_manager.log("INFO" if ok else "WARN", f"[SnowLuma] 测试推送至 {req.target_type}:{req.target_id} -> {msg}")
    return {"ok": ok, "message": msg}


# ---------- QQBot 官方机器人接口 ----------

@app.get("/api/qqbot/status")
async def api_qqbot_status() -> dict[str, Any]:
    cfg = storage.load_config()
    return {
        "status": qqbot_service.get_status(),
        "bindings": [b.model_dump() for b in cfg.qqbot.bindings],
    }


@app.post("/api/qqbot/connect")
async def api_qqbot_connect() -> dict[str, Any]:
    try:
        st = await qqbot_service.connect()
        return {"ok": True, "status": st}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/qqbot/disconnect")
async def api_qqbot_disconnect() -> dict[str, Any]:
    await qqbot_service.disconnect()
    monitor_manager.log("INFO", "[QQBot] 已主动断开长连接")
    return {"ok": True, "status": qqbot_service.get_status()}


@app.post("/api/qqbot/bind-code")
async def api_qqbot_bind_code() -> dict[str, Any]:
    if not qqbot_service.get_status().get("connected"):
        raise HTTPException(status_code=400, detail="请先连接 QQBot 长连接后再生成绑定验证码")
    return {"ok": True, **qqbot_service.generate_bind_code(300)}


@app.patch("/api/qqbot/bindings/{binding_id:path}")
async def api_qqbot_update_binding(binding_id: str, req: UpdateQQBotBindingReq) -> dict[str, Any]:
    cfg = storage.load_config()
    found = None
    for b in cfg.qqbot.bindings:
        if b.id == binding_id:
            if req.name is not None:
                b.name = req.name.strip() or b.name
            if req.enabled is not None:
                b.enabled = req.enabled
            found = b
            break
    if found is None:
        raise HTTPException(status_code=404, detail="未找到该绑定目标")
    storage.save_config(cfg)
    return {"ok": True, "binding": found.model_dump()}


@app.delete("/api/qqbot/bindings/{binding_id:path}")
async def api_qqbot_delete_binding(binding_id: str) -> dict[str, Any]:
    cfg = storage.load_config()
    cfg.qqbot.bindings = [b for b in cfg.qqbot.bindings if b.id != binding_id]
    storage.save_config(cfg)
    monitor_manager.log("INFO", f"[QQBot] 已解除绑定: {binding_id}")
    return {"ok": True}


@app.post("/api/qqbot/bindings/{binding_id:path}/test")
async def api_qqbot_test_binding(binding_id: str) -> dict[str, Any]:
    cfg = storage.load_config()
    binding = next((b for b in cfg.qqbot.bindings if b.id == binding_id), None)
    if binding is None:
        raise HTTPException(status_code=404, detail="未找到该绑定目标")
    ok, msg = await qqbot_service.send_text_message(
        target_type=binding.target_type,
        openid=binding.openid,
        content="【B站动态监控】这是一条 QQBot 测试推送消息，当前绑定通道工作正常！",
        cfg=cfg.qqbot,
    )
    monitor_manager.log("INFO" if ok else "WARN", f"[QQBot] 测试推送至 {binding.name}: {msg}")
    return {"ok": ok, "message": msg}


@app.delete("/api/records/{dynamic_id}")
async def api_delete_record(dynamic_id: str) -> dict[str, Any]:
    deleted = storage.delete_record(dynamic_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到该条记录")
    monitor_manager.log("INFO", f"已将动态 {dynamic_id} 移出防重基线")
    return {"ok": True}


@app.delete("/api/records")
async def api_clear_records(uid: int | None = None) -> dict[str, Any]:
    removed = storage.clear_records(uid=uid)
    monitor_manager.log("INFO", f"已清空基线记录（共移除 {removed} 条）")
    return {"ok": True, "removed": removed}


@app.post("/api/webhook/test")
async def api_test_webhook() -> dict[str, Any]:
    cfg = storage.load_config()
    if not cfg.webhook.url.strip():
        raise HTTPException(status_code=400, detail="请先填写 Webhook URL 并保存")

    records = storage.load_records()
    rendered = next((r for r in records if r.image_filename and (RENDERS_DIR / r.image_filename).exists()), None)
    if rendered is not None:
        img_path = RENDERS_DIR / rendered.image_filename
        dyn = ParsedDynamic(
            dynamic_id=rendered.dynamic_id,
            dynamic_type=rendered.dynamic_type,
            uid=rendered.uid,
            author_name=rendered.author_name,
            author_face="",
            pub_time=rendered.pub_time,
            plain_text=rendered.summary,
            dynamic_url=rendered.dynamic_url,
        )
    else:
        dyn = ParsedDynamic(
            dynamic_id="test_000001",
            dynamic_type="DYNAMIC_TYPE_WORD",
            uid=0,
            author_name="B站动态监控测试",
            author_face="",
            is_vip=True,
            pub_time="刚刚",
            pub_action="发送了测试消息",
            segments=[RichTextSegment(kind="text", text="这是一条 Webhook 连通性测试动态，图片由 Pillow 直接绘制生成。")],
            plain_text="这是一条 Webhook 连通性测试动态，图片由 Pillow 直接绘制生成。",
            dynamic_url="https://t.bilibili.com/",
        )
        img_path = Path(RENDERS_DIR / "webhook_test.png")
        await render_dynamic_to_image(dyn, img_path)

    ok, msg = await send_webhook(cfg.webhook, dyn, img_path, force=True)
    monitor_manager.log("INFO" if ok else "WARN", f"Webhook 测试: {msg}")
    return {"ok": ok, "message": msg}


@app.get("/api/logs")
async def api_logs() -> dict[str, Any]:
    return {"logs": monitor_manager.get_logs()}
