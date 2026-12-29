from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.baiye_renderer import render_baiye_card
from app.club_report_renderer import render_club_week_report_card
from app.commands import bind_token_for_qq, handle_onebot_message
from app.config import (
    BASE_DIR,
    RENDERS_DIR,
    AssistantConfig,
    OneBotConfig,
    ReminderConfig,
    config_store,
    ensure_dirs,
)
from app.dashen_adapter import build_goose_data_from_bundle
from app.dashen_api import dashen_api
from app.dashen_renderer import render_pve_battle_card, render_pve_list_card
from app.db import db
from app.game_configs import game_configs
from app.graduation_renderer import render_graduation_card
from app.help_renderer import render_help_menu_card
from app.onebot_client import onebot_client
from app.profile_cache import sync_from_graduation, warmup_missing_dashen_profiles
from app.reminder import reminder_scheduler
from app.renderer import (
    render_equip_attr_card,
    render_explore_card,
    render_goose_card,
    render_role_card,
)
from app.yysls_api import yysls_api
from app.zhige_renderer import render_dashen_zhige_summary_card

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
    ensure_dirs()
    onebot_client.set_event_handler(handle_onebot_message)
    if game_configs.is_stale():
        try:
            res = await game_configs.refresh_all()
            onebot_client.log(
                "INFO",
                f"[官网字典] 已加载 {res['loaded_tables']}/{res['total_tables']} 张静态配置表",
            )
        except Exception as exc:
            onebot_client.log("WARN", f"[官网字典] 启动初始化失败: {exc}")

    onebot_client.start()
    # 启动后后台低速错峰补齐存量网易大神用户的五榜缓存（造诣/风华/探索/毕业/累充）
    warmup_task = asyncio.create_task(warmup_missing_dashen_profiles(), name="ds-profile-warmup")
    # 已全面切换至网易大神通道，心力/体力定时巡检默认不再启动（保留 app/reminder.py 源码资产）
    yield
    if not warmup_task.done():
        warmup_task.cancel()
    await reminder_scheduler.stop()
    await onebot_client.stop()


app = FastAPI(title="燕云十六声小助手 (SnowLuma OneBot v11)", lifespan=lifespan)

ensure_dirs()
app.mount("/renders", StaticFiles(directory=str(RENDERS_DIR)), name="renders")


class UpdateSettingsReq(BaseModel):
    cache_ttl_minutes: int | None = None
    onebot: OneBotConfig | None = None
    reminder: ReminderConfig | None = None


class ManualBindReq(BaseModel):
    qq_id: int
    access_token: str
    notify_mode: Literal["private", "group"] = "private"
    notify_group_id: int = 0


class UpdateBindingReq(BaseModel):
    remind_enabled: bool | None = None
    notify_mode: Literal["private", "group"] | None = None
    notify_group_id: int | None = None


class TestSendReq(BaseModel):
    target_type: Literal["private", "group"] = "private"
    target_id: int
    text: str = "【燕云小助手】SnowLuma OneBot v11 连通性测试成功！"


class UpdateWhitelistReq(BaseModel):
    require_group_whitelist: bool = True
    allowed_groups: list[int] = []


@app.get("/")
async def index() -> FileResponse:
    f = WEB_DIR / "index.html"
    if not f.exists():
        raise HTTPException(status_code=404, detail="WebUI 不存在")
    return FileResponse(f)


@app.websocket("/onebot/ws")
async def onebot_reverse_ws(ws: WebSocket) -> None:
    await onebot_client.handle_reverse_ws(ws)


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    cfg = config_store.load()
    return {
        "onebot": onebot_client.get_status(),
        "reminder_running": reminder_scheduler.is_running,
        "reminder_last_run": reminder_scheduler.last_run_at,
        "game_configs": game_configs.get_summary(),
        "binding_count": len(db.list_bindings()),
        "dashen_binding_count": len(db.list_dashen_bindings()),
        "config": cfg.model_dump(),
    }


@app.put("/api/settings")
async def api_update_settings(req: UpdateSettingsReq) -> dict[str, Any]:
    cfg: AssistantConfig = config_store.load()
    if req.cache_ttl_minutes is not None:
        cfg.cache_ttl_minutes = max(1, min(180, req.cache_ttl_minutes))
    if req.onebot is not None:
        cfg.onebot = req.onebot
    if req.reminder is not None:
        cfg.reminder = req.reminder

    config_store.save(cfg)
    await onebot_client.restart()

    onebot_client.log("INFO", "已保存系统配置并应用连接与缓存设置")
    return {"ok": True, "config": cfg.model_dump()}


@app.post("/api/onebot/reconnect")
async def api_onebot_reconnect() -> dict[str, Any]:
    await onebot_client.restart()
    return {"ok": True, "status": onebot_client.get_status()}


@app.post("/api/onebot/test")
async def api_onebot_test(req: TestSendReq) -> dict[str, Any]:
    try:
        if req.target_type == "group":
            res = await onebot_client.send_group(req.target_id, text=req.text, wait=True)
        else:
            res = await onebot_client.send_private(req.target_id, text=req.text, wait=True)
        return {"ok": bool(res.get("ok")), "result": res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/onebot/groups")
async def api_onebot_groups() -> dict[str, Any]:
    groups, updated_at = onebot_client.get_cached_groups()
    if not groups and onebot_client.get_status().get("connected"):
        try:
            groups = await onebot_client.refresh_group_list()
            _, updated_at = onebot_client.get_cached_groups()
        except Exception:
            pass
    cfg = config_store.load().onebot
    return {
        "groups": groups,
        "updated_at": updated_at,
        "allowed_groups": cfg.allowed_groups,
        "require_group_whitelist": cfg.require_group_whitelist,
    }


@app.post("/api/onebot/groups/refresh")
async def api_onebot_groups_refresh() -> dict[str, Any]:
    try:
        groups = await onebot_client.refresh_group_list()
        _, updated_at = onebot_client.get_cached_groups()
        cfg = config_store.load().onebot
        return {
            "ok": True,
            "groups": groups,
            "updated_at": updated_at,
            "allowed_groups": cfg.allowed_groups,
            "require_group_whitelist": cfg.require_group_whitelist,
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/onebot/groups/whitelist")
async def api_onebot_groups_whitelist(req: UpdateWhitelistReq) -> dict[str, Any]:
    cfg = config_store.load()
    cleaned = sorted({int(g) for g in req.allowed_groups if int(g) > 0})
    cfg.onebot.require_group_whitelist = bool(req.require_group_whitelist)
    cfg.onebot.allowed_groups = cleaned
    config_store.save(cfg)
    mode_txt = "仅监听白名单群" if cfg.onebot.require_group_whitelist else "未开启强制白名单"
    onebot_client.log("INFO", f"[群白名单] 已更新（{mode_txt}，当前已启用 {len(cleaned)} 个群）")
    return {
        "ok": True,
        "require_group_whitelist": cfg.onebot.require_group_whitelist,
        "allowed_groups": cfg.onebot.allowed_groups,
    }


@app.get("/api/bindings")
async def api_list_bindings() -> dict[str, Any]:
    items = [b.to_public_dict() for b in db.list_bindings()]
    return {"items": items}


@app.post("/api/bindings")
async def api_manual_bind(req: ManualBindReq) -> dict[str, Any]:
    try:
        b = await bind_token_for_qq(req.qq_id, req.access_token)
        if req.notify_mode or req.notify_group_id:
            b = db.update_binding_fields(
                req.qq_id,
                notify_mode=req.notify_mode,
                notify_group_id=req.notify_group_id,
            ) or b
        onebot_client.log("INFO", f"[后台绑定] QQ {req.qq_id} -> {b.role_name} ({b.role_id})")
        return {"ok": True, "binding": b.to_public_dict()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/api/bindings/{qq_id}")
async def api_update_binding(qq_id: int, req: UpdateBindingReq) -> dict[str, Any]:
    updated = db.update_binding_fields(
        qq_id,
        remind_enabled=req.remind_enabled,
        notify_mode=req.notify_mode,
        notify_group_id=req.notify_group_id,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="未找到该 QQ 的绑定记录")
    return {"ok": True, "binding": updated.to_public_dict()}


@app.delete("/api/bindings/{qq_id}")
async def api_delete_binding(qq_id: int) -> dict[str, Any]:
    if not db.delete_binding(qq_id):
        raise HTTPException(status_code=404, detail="未找到该 QQ 的绑定记录")
    onebot_client.log("INFO", f"[后台解绑] 已移除 QQ {qq_id} 的绑定记录")
    return {"ok": True}


@app.post("/api/bindings/{qq_id}/preview/{kind}")
async def api_preview_binding(
    qq_id: int,
    kind: Literal["role", "equip", "explore", "goose", "graduation"],
    force: bool = False,
) -> dict[str, Any]:
    b = db.get_binding(qq_id)
    if b is None:
        raise HTTPException(status_code=404, detail="未找到该 QQ 的绑定记录")
    try:
        data, from_cache, ts = await yysls_api.get_regional_data(b, force_refresh=force)
        if kind == "equip":
            out = await render_equip_attr_card(data, qq_id, ts)
        elif kind == "graduation":
            out, _ = await render_graduation_card(data, qq_id, ts, force=force)
        elif kind == "explore":
            exp_data = None
            try:
                exp_data, _, ts_e = await yysls_api.get_exploration_data(b, force_refresh=force)
                ts = max(ts, ts_e)
            except Exception:
                pass
            out = await render_explore_card(data, exp_data, qq_id, ts)
        elif kind == "goose":
            g_data, _, ts_g = await yysls_api.get_goose_data(b, force_refresh=force)
            out = await render_goose_card(data, g_data, qq_id, max(ts, ts_g))
        else:
            out = await render_role_card(data, qq_id, ts)
        return {
            "ok": True,
            "image_url": f"/renders/{out.name}",
            "from_cache": from_cache,
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/dashen/bindings")
async def api_list_dashen_bindings() -> dict[str, Any]:
    items = [b.to_public_dict() for b in db.list_dashen_bindings()]
    return {"items": items}


@app.delete("/api/dashen/bindings/{qq_id}")
async def api_delete_dashen_binding(qq_id: int) -> dict[str, Any]:
    if not db.delete_dashen_binding(qq_id):
        raise HTTPException(status_code=404, detail="未找到该 QQ 的网易大神绑定记录")
    onebot_client.log("INFO", f"[后台解绑] 已移除 QQ {qq_id} 的网易大神绑定记录")
    return {"ok": True}


@app.post("/api/help-menu/preview")
async def api_preview_help_menu(force: bool = False) -> dict[str, Any]:
    cfg = config_store.load()
    prefix = cfg.onebot.command_prefix or "/"
    out = render_help_menu_card(prefix, force=force)
    return {"ok": True, "image_url": f"/renders/{out.name}"}


@app.post("/api/dashen/bindings/{qq_id}/preview/{kind}")
async def api_preview_dashen_binding(
    qq_id: int,
    kind: Literal[
        "role",
        "equip",
        "graduation",
        "explore",
        "goose",
        "zhige",
        "baiye",
        "club_report",
        "club_report_cur",
        "xiajing",
        "shijian",
        "latest",
        "list",
    ],
    force: bool = False,
) -> dict[str, Any]:
    b = db.get_dashen_binding(qq_id)
    if b is None:
        raise HTTPException(status_code=404, detail="未找到该 QQ 的网易大神绑定记录")
    try:
        if kind in ("role", "equip", "graduation", "explore", "goose"):
            data, from_cache, ts = await dashen_api.get_role_bundle(b, force_refresh=force)
            if kind == "equip":
                out = await render_equip_attr_card(data, qq_id, ts, force=force)
            elif kind == "graduation":
                out, report = await render_graduation_card(data, qq_id, ts, force=force)
                if report is not None:
                    sync_from_graduation(qq_id, report, ts)
            elif kind == "explore":
                out = await render_explore_card(data, None, qq_id, ts, force=force)
            elif kind == "goose":
                gdata = build_goose_data_from_bundle(data)
                out = await render_goose_card(data, gdata, qq_id, ts, force=force)
            else:
                out = await render_role_card(data, qq_id, ts, force=force)
            return {"ok": True, "image_url": f"/renders/{out.name}", "from_cache": from_cache}

        if kind == "zhige":
            role_data, fc1, ts_r = await dashen_api.get_role_bundle(b, force_refresh=force)
            pvp_items, fc2, ts_p = await dashen_api.get_pvp_data(b, force_refresh=force)
            out = await render_dashen_zhige_summary_card(role_data, pvp_items, qq_id, max(ts_r, ts_p), force=force)
            return {"ok": True, "image_url": f"/renders/{out.name}", "from_cache": fc1 and fc2}

        if kind == "baiye":
            club_data, from_cache, ts_b = await dashen_api.get_club_info(b, force_refresh=force)
            out = await render_baiye_card(club_data, qq_id, ts_b, self_role_id=str(b.role_id or ""), force=force)
            return {"ok": True, "image_url": f"/renders/{out.name}", "from_cache": from_cache}

        if kind in ("club_report", "club_report_cur"):
            wo = 0 if kind == "club_report_cur" else 1
            rep_data, club_data, from_cache, ts_w = await dashen_api.get_club_week_report(
                b, week_offset=wo, force_refresh=force
            )
            cur_role = club_data.get("currentRole") if isinstance(club_data.get("currentRole"), dict) else {}
            self_name = str(cur_role.get("roleName") or b.role_name or "")
            out = await render_club_week_report_card(
                rep_data,
                club_data,
                qq_id,
                ts_w,
                week_offset=wo,
                self_role_id=str(b.role_id or ""),
                self_role_name=self_name,
                force=force,
            )
            return {"ok": True, "image_url": f"/renders/{out.name}", "from_cache": from_cache}

        list_data, from_cache, ts_l = await dashen_api.get_pve_battle_list(b, force_refresh=force)
        all_records = list_data.get("records") or []
        if kind == "list":
            out = await render_pve_list_card(
                b.role_name or "无名游侠",
                b.role_avatar,
                all_records,
                list_data,
                qq_id,
                ts_l,
                filter_label="PVE副本",
                cmd_hint="pve",
                force=force,
            )
            return {"ok": True, "image_url": f"/renders/{out.name}", "from_cache": from_cache}

        if kind == "xiajing":
            filtered = [r for r in all_records if "侠境" in str(r.get("wanfa") or "")]
            filter_label = "侠境"
            cmd_hint = "侠境"
        elif kind == "shijian":
            filtered = [r for r in all_records if str(r.get("wanfa") or "") == "试剑"]
            filter_label = "试剑"
            cmd_hint = "试剑"
        else:
            filtered = list(all_records)
            filter_label = "PVE副本"
            cmd_hint = "pve"

        if not filtered:
            raise HTTPException(status_code=400, detail=f"该角色近期暂无【{filter_label}】通关记录")

        chosen = filtered[0]
        detail_data, _, ts_d = await dashen_api.get_pve_battle_detail(b, str(chosen["fbBattleId"]), force_refresh=force)
        liupai_map, kongfu_map = await dashen_api.get_ds_dicts()
        out = await render_pve_battle_card(
            chosen,
            detail_data,
            filtered,
            list_data,
            b.role_id,
            qq_id,
            max(ts_l, ts_d),
            liupai_map=liupai_map,
            kongfu_map=kongfu_map,
            filter_label=filter_label,
            cmd_hint=cmd_hint,
            force=force,
        )
        return {"ok": True, "image_url": f"/renders/{out.name}", "from_cache": from_cache}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/reminder/run")
async def api_run_reminder(ignore_quiet: bool = True) -> dict[str, Any]:
    return await reminder_scheduler.run_once(ignore_quiet=ignore_quiet)


@app.post("/api/game-configs/refresh")
async def api_refresh_game_configs() -> dict[str, Any]:
    res = await game_configs.refresh_all(force=True)
    onebot_client.log(
        "INFO",
        f"[官网字典] 手动刷新完成：{res['loaded_tables']}/{res['total_tables']} 张配置表",
    )
    return {"ok": True, "summary": res}


@app.get("/api/logs")
async def api_logs() -> dict[str, Any]:
    return {"logs": onebot_client.get_logs()}
