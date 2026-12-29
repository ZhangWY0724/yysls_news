from __future__ import annotations

import asyncio
import math
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.baiye_renderer import render_baiye_card
from app.config import BASE_DIR, config_store
from app.dashen_api import DashenApiError, DashenAuthExpiredError, dashen_api
from app.dashen_renderer import render_pve_battle_card, render_pve_list_card
from app.db import UserBinding, db
from app.game_configs import REGION_SCORE_FIELDS
from app.graduation_engine import UnsupportedLiupaiError
from app.graduation_renderer import render_graduation_card
from app.onebot_client import onebot_client
from app.profile_cache import (
    ensure_profiles_backfilled,
    get_all_ranked_boards,
    get_ranked_entries,
    resolve_rank_dimension,
)
from app.renderer import (
    render_equip_attr_card,
    render_explore_card,
    render_goose_card,
    render_role_card,
)
from app.top_renderer import render_rank_card, render_top_overview_card
from app.resource_renderer import render_resource_card
from app.yysls_api import YyslsApiError, decode_jwt_meta, yysls_api
from app.zhige_renderer import (
    render_zhige_card,
    render_zhige_summary_card,
    resolve_zhige_dimension,
    resolve_zhige_mode,
)


def _extract_text_and_at(event: dict[str, Any]) -> tuple[str, list[int]]:
    """
    兼容 OneBot v11 字符串消息与数组消息段，提取纯文本与用户主动 @ 的 QQ 列表。
    支持「@群友 /面板」与「/面板 @群友」两种写法，同时自动忽略 QQ 引用回复时紧跟 reply 段自动附带的 at。
    """
    msg = event.get("message")
    at_list: list[int] = []
    text_parts: list[str] = []

    if isinstance(msg, list):
        skip_reply_auto_at = False
        for seg in msg:
            stype = seg.get("type")
            sdata = seg.get("data") or {}
            if stype == "reply":
                # QQ 引用回复他人消息时，客户端常在 reply 后自动附带一个指向原消息作者的 at
                skip_reply_auto_at = True
                continue
            if stype == "text":
                t = str(sdata.get("text") or "")
                text_parts.append(t)
                if t.strip():
                    skip_reply_auto_at = False
            elif stype == "at":
                if skip_reply_auto_at:
                    skip_reply_auto_at = False
                    continue
                qq = str(sdata.get("qq") or "")
                if qq.isdigit():
                    at_list.append(int(qq))
            else:
                skip_reply_auto_at = False
        return "".join(text_parts).strip(), at_list

    raw = str(event.get("raw_message") or msg or "")
    # 若以 [CQ:reply,...] 开头，剥离其紧随的自动 at
    cleaned_for_at = re.sub(r"^\[CQ:reply,[^\]]+\]\s*\[CQ:at,qq=\d+[^\]]*\]", "", raw)
    for m in re.finditer(r"\[CQ:at,qq=(\d+)[^\]]*\]", cleaned_for_at):
        at_list.append(int(m.group(1)))
    clean = re.sub(r"\[CQ:[^\]]+\]", "", raw).strip()
    return clean, at_list


def _estimate_full_time(cur: int, maximum: int, minutes_per_point: float, base_ts: float) -> str:
    if cur >= maximum:
        return "已满"
    remain_min = max(0.0, (maximum - cur) * minutes_per_point)
    full_dt = datetime.fromtimestamp(base_ts) + timedelta(minutes=remain_min)
    hours = int(remain_min // 60)
    mins = int(remain_min % 60)
    return f"约 {hours}小时{mins}分 后回满，预计 {full_dt.strftime('%m-%d %H:%M')}"


def _estimate_tili_full_time(
    cur: int,
    maximum: int,
    daily_recover: int,
    reset_hour: int,
    base_ts: float,
) -> str:
    """按游戏真实机制估算体力回满：每天凌晨 reset_hour:00 自动恢复 daily_recover 点（默认每日 05:00 +450）"""
    if cur >= maximum:
        return "已满"
    recover = max(1, int(daily_recover))
    rh = int(reset_hour) % 24
    base_dt = datetime.fromtimestamp(base_ts)
    next_reset = base_dt.replace(hour=rh, minute=0, second=0, microsecond=0)
    if base_dt >= next_reset:
        next_reset += timedelta(days=1)

    days_needed = math.ceil((maximum - cur) / recover)
    full_dt = next_reset + timedelta(days=days_needed - 1)
    next_val = min(maximum, cur + recover)
    if days_needed == 1:
        return f"预计 {full_dt.strftime('%m-%d %H:%M')} 回满（下次 {rh:02d}:00 +{recover}）"
    return f"预计 {full_dt.strftime('%m-%d %H:%M')} 回满（需 {days_needed} 次 {rh:02d}:00 刷新，下次将至 {next_val}）"


def build_help_text(prefix: str) -> str:
    return (
        "【燕云十六声小助手 · 指令指南】\n"
        f"• {prefix}帮助 / {prefix}菜单 / {prefix}指令  查看本使用指南\n"
        f"• {prefix}教程 / {prefix}绑定教程  查看 Token 获取工具下载与绑定步骤\n"
        f"• {prefix}绑定 <token>  仅限私聊，绑定或换绑角色\n"
        f"• {prefix}面板 [@群友]  生成角色名片、武学、心法、奇术与探索长图\n"
        f"• {prefix}装备 / {prefix}属性 [@群友]  生成战斗属性、8件词条统计与装备明细图\n"
        f"• {prefix}毕业率 / {prefix}毕业 [@群友]  计算流派毕业率、满承音潜力与调律收益诊断（支持全13大流派）\n"
        f"• {prefix}词条 / {prefix}毕业词条 / {prefix}流派词条 / {prefix}词条参考  查看 120 阶装备词条配比公式图\n"
        f"• {prefix}体力 / {prefix}心力 / {prefix}日常 [@群友]  生成体力、心力、不肝圆环图表与回满预估\n"
        f"• {prefix}鹅 / {prefix}鹅力 / {prefix}战力 / {prefix}造诣 [@群友]  生成近 8 天造诣折线图与里程碑长图\n"
        f"• {prefix}top / {prefix}排行 / {prefix}榜单  查看造诣/风华/探索/毕业/累充五榜总图（加维度如 {prefix}top 风华 或发 {prefix}风华榜/{prefix}累充榜 查看 TOP 10 与我的排名）\n"
        f"• {prefix}探索 [@群友]  生成八大区域探索度与四项采集明细长图\n"
        f"• {prefix}百业 [刷新] [@群友]  生成所属百业基本信息、社长副社长与全员名单长图\n"
        f"• {prefix}止戈 / {prefix}pvp / {prefix}论剑 / {prefix}争锋 / {prefix}群策 / {prefix}演武 / {prefix}天下争鸣 [10|30|7天|赛季] [@群友]  生成止戈汇总或单模式深度战绩长图\n"
        f"• {prefix}扫码绑定 / {prefix}大神绑定  仅限私聊，网易大神扫码绑定（专用于侠境/试剑 PVE 战报）\n"
        f"• {prefix}pve / {prefix}副本 / {prefix}侠境 / {prefix}试剑 [编号|刷新] [@群友]  默认查副本记录列表（{prefix}pve不区分侠境/试剑），加编号查单场双Boss整场战报\n"
        f"• {prefix}充值 / {prefix}累计充值 [刷新]  仅限私聊，查询当前角色累计充值金额（需先完成大神扫码绑定）\n"
        f"• {prefix}大神解绑  解除网易大神扫码绑定（不影响小程序绑定）\n"
        f"• {prefix}刷新  跳过 30 分钟缓存，立即拉取最新数据\n"
        f"• {prefix}开启提醒 [私聊|群聊] / {prefix}关闭提醒  心力/体力快满自动提醒\n"
        f"• {prefix}解绑  解除角色绑定并清除本地记录\n"
        "说明：心力每 9 分钟 +1，体力每日 05:00 +450；官方小程序数据约有 1 小时延迟，默认本地缓存 30 分钟。"
    )


def build_bind_tutorial_text(prefix: str, download_hint: str = "") -> str:
    dl_line = (
        f"1. 使用电脑端并确保已安装登录微信客户端，下载工具：{download_hint.strip()}\n"
        if download_hint.strip()
        else "1. 使用电脑端并确保已安装登录微信客户端，到群文件（或找管理员）下载 YYSLSTokenHelper.exe。\n"
    )
    return (
        "【燕云十六声小助手 · 绑定教程】\n"
        f"{dl_line}"
        "2. 打开 exe 按界面提示操作，会自动获取并复制绑定指令。\n"
        "3. 直接【私聊机器人】粘贴发送即可（切勿发到群里）。\n"
        f"• 另：查侠境/试剑 PVE 战报无需电脑，直接私聊发送 {prefix}扫码绑定 即可。"
    )


async def bind_token_for_qq(qq_id: int, token: str) -> UserBinding:
    token = token.strip()
    if len(token) < 30 or "." not in token:
        raise ValueError("Token 格式不正确，请使用 YYSLSTokenHelper 工具抓取完整 access_token 后重试。")

    user_info = await yysls_api.verify_token_and_get_user(token)
    role_vo = user_info.get("roleInfoVo") or {}
    jwt_meta = decode_jwt_meta(token)

    existing = db.get_binding(qq_id)
    binding = UserBinding(
        qq_id=qq_id,
        access_token=token,
        role_id=str(role_vo.get("roleId") or ""),
        role_name=str(role_vo.get("roleName") or "无名游侠"),
        role_avatar=str(role_vo.get("roleAvatar") or ""),
        auth_id=str(user_info.get("authId") or jwt_meta.get("auth_id") or ""),
        server_id=str(role_vo.get("serverId") or ""),
        token_exp_ts=int(jwt_meta.get("exp_ts") or 0),
        token_expires_at=str(jwt_meta.get("expires_at") or ""),
        remind_enabled=existing.remind_enabled if existing else True,
        notify_mode=existing.notify_mode if existing else "private",
        notify_group_id=existing.notify_group_id if existing else 0,
        xinli_reminded=False,
        tili_reminded=False,
        token_reminded=False,
    )
    db.upsert_binding(binding)
    db.clear_cache(qq_id)

    # 绑定后立即预拉一次角色数据，确保体力/心力快照就绪
    try:
        await yysls_api.get_regional_data(binding, force_refresh=True)
    except Exception:
        pass
    return db.get_binding(qq_id) or binding


async def handle_onebot_message(event: dict[str, Any]) -> None:
    cfg = config_store.load()
    post_type = str(event.get("post_type") or "message")
    msg_type = str(event.get("message_type") or "")
    sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
    user_id = int(event.get("user_id") or sender.get("user_id") or 0)
    target_id = int(event.get("target_id") or 0)
    group_id = int(event.get("group_id") or 0)
    if user_id <= 0:
        return
    if msg_type == "group":
        if cfg.onebot.require_group_whitelist:
            if group_id not in cfg.onebot.allowed_groups:
                return
        elif cfg.onebot.allowed_groups and group_id not in cfg.onebot.allowed_groups:
            return

    text, at_list = _extract_text_and_at(event)
    if not text:
        return

    prefix = cfg.onebot.command_prefix or "/"
    help_cmds = ("帮助", "菜单", "指令", "功能", "help", "燕云", "燕云帮助", "?", "？")
    tutorial_cmds = ("教程", "绑定教程", "怎么绑定", "如何绑定", "token教程", "抓token", "获取token", "tutorial")
    direct_cmds = help_cmds + tutorial_cmds
    bot_qq = int(event.get("self_id") or onebot_client.get_status().get("self_id") or 0)
    is_at_bot = bool(bot_qq and bot_qq in at_list)

    if text.startswith(prefix):
        body = text[len(prefix):].strip()
    elif msg_type == "private" and re.match(r"^eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}$", text.strip()):
        # 私聊直接发送纯 JWT access_token 时，也自动视为绑定指令
        body = f"绑定 {text.strip()}"
    elif (msg_type == "private" or is_at_bot) and text.strip().lower() in direct_cmds:
        # 私聊或群里 @机器人 时，直接发送「帮助/菜单/教程/绑定教程」也能触发
        body = text.strip()
    else:
        return

    if not body:
        return

    # 兼容用户在「/绑定」后漏打空格、打了冒号或换行的情况（如 /绑定eyJ0eX...、/绑定:eyJ...），但排除「/绑定教程」
    bind_loose = (
        re.match(r"^(绑定|bind)[\s:：,，]*(.+)$", body, flags=re.IGNORECASE | re.DOTALL)
        if body.strip().lower() not in tutorial_cmds
        else None
    )
    if bind_loose:
        cmd = "绑定"
        arg = bind_loose.group(2).strip()
    else:
        parts = body.split(maxsplit=1)
        cmd = parts[0].strip().lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

    # 脱敏记录收到的指令，便于在 WebUI 实时日志中排查连通性
    safe_arg = "***" if cmd in ("绑定", "bind") and arg else arg[:30]
    src_desc = f"群 {group_id} / QQ {user_id}" if msg_type == "group" else f"私聊 QQ {user_id}"
    onebot_client.log("INFO", f"[收到指令] ({post_type}) {src_desc} -> {prefix}{cmd} {safe_arg}".strip())

    # 机器人自身发出的私聊消息（开启上报自身时）回复到会话目标
    reply_private_uid = target_id if (post_type == "message_sent" and target_id > 0) else user_id
    message_id = event.get("message_id")

    async def reply(content: str = "", image_path: Path | None = None, quote: bool = True) -> None:
        if msg_type == "group" and group_id > 0:
            if quote and message_id is not None:
                await onebot_client.send_group(group_id, text=content, image_path=image_path, reply_to=message_id)
            else:
                await onebot_client.send_group(group_id, text=content, image_path=image_path, at_qq=user_id)
        else:
            await onebot_client.send_private(reply_private_uid, text=content, image_path=image_path)

    # 1. 帮助指令
    if cmd in help_cmds:
        await reply(build_help_text(prefix))
        return

    # 1.5 绑定教程指令
    if cmd in tutorial_cmds:
        await reply(build_bind_tutorial_text(prefix, cfg.onebot.token_tool_download_hint))
        return

    # 1.6 江湖风云录五榜总览 & 各维度 TOP 10 分榜（全部读取双渠道隔离公共画像缓存，未绑定用户也可查看）
    if cmd in (
        "top",
        "top10",
        "排行",
        "排行榜",
        "榜单",
        "造诣榜",
        "鹅力榜",
        "战力榜",
        "风华榜",
        "外观榜",
        "探索榜",
        "探索度榜",
        "毕业榜",
        "毕业率榜",
        "累充榜",
        "充值榜",
        "豪侠榜",
        "氪金榜",
    ):
        try:
            await ensure_profiles_backfilled(compute_grad=True)
            dim = resolve_rank_dimension(arg, cmd=cmd)
            now_ts = datetime.now().timestamp()
            if dim is None:
                boards = get_all_ranked_boards()
                if not any(boards.values()):
                    await reply("当前还没有已同步数据的游侠，绑定后发送 /面板 同步一次即可上榜！")
                    return
                img_path = await render_top_overview_card(
                    boards,
                    requester_qq=user_id,
                    generated_at=now_ts,
                )
            else:
                entries = get_ranked_entries(dim)
                img_path = await render_rank_card(
                    dim,
                    entries,
                    requester_qq=user_id,
                    generated_at=now_ts,
                )
            await reply(image_path=img_path)
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染排行榜失败: {exc}")
            await reply(f"生成排行榜出错：{exc}")
        return

    # 1.7 流派毕业词条参考图（静态原图，未绑定用户也可查看）
    if cmd in (
        "词条",
        "毕业词条",
        "流派词条",
        "词条参考",
        "词条配比",
        "词条表",
        "装备词条",
        "调律参考",
        "毕业配比",
        "citiao",
    ):
        citiao_path = BASE_DIR / "assets" / "citiao.jpg"
        if not citiao_path.exists():
            await reply("未找到词条参考图文件（assets/citiao.jpg），请联系管理员补充。")
            return
        await reply(image_path=citiao_path)
        return

    # 2. 绑定指令（强制私聊，保护 Token 不在群里泄漏）
    if cmd in ("绑定", "bind"):
        if msg_type == "group":
            await reply(
                f"为防止你的 Token 泄漏，请不要在群里发送 Token！\n"
                f"请私聊我发送：{prefix}绑定 你的access_token\n"
                f"（不知道怎么获取 Token？发送 {prefix}教程 查看步骤）",
                quote=False,
            )
            return
        if not arg:
            await reply(
                f"请附带 access_token，用法：{prefix}绑定 eyJ0eXAiOiJKV1Qi...\n"
                f"不知道怎么获取 Token？发送 {prefix}教程 查看 1 分钟极简教程。"
            )
            return
        try:
            b = await bind_token_for_qq(user_id, arg)
            onebot_client.log("INFO", f"QQ {user_id} 绑定成功：{b.role_name} ({b.role_id})")
            await reply(
                f"绑定成功！\n"
                f"角色：{b.role_name}（ID：{b.role_id}）\n"
                f"Token 有效期至：{b.token_expires_at or '未知'}\n"
                f"心力/体力快满提醒：已默认开启（私聊通知，可发送 {prefix}关闭提醒 停用）。\n"
                f"现在可以发送 {prefix}面板、{prefix}装备、{prefix}体力 查询啦！"
            )
        except Exception as exc:
            await reply(f"绑定失败：{exc}")
        return

    # 3. 解绑指令
    if cmd in ("解绑", "unbind"):
        if db.delete_binding(user_id):
            onebot_client.log("INFO", f"QQ {user_id} 已解除绑定")
            await reply("已解除你的角色绑定并清除本地缓存与 Token。")
        else:
            await reply("你尚未绑定燕云角色。")
        return

    # 3.5 网易大神独立通道：扫码绑定 / 解绑 / pve / 侠境 / 试剑（与小程序绑定严格隔离，绝不混用）
    if cmd in ("扫码绑定", "大神绑定", "绑定大神", "dsbind"):
        if msg_type == "group":
            await reply(
                f"为防止群内他人误扫导致账号串绑，请不要在群里发起扫码！\n"
                f"请私聊我发送：{prefix}扫码绑定",
                quote=False,
            )
            return
        try:
            session = await dashen_api.start_qr_session(user_id)
            await reply(
                content=(
                    "请打开手机【网易大神 App】-> 首页右上角【扫一扫】扫描下方二维码（3 分钟内有效）：\n"
                    "说明：网易大神扫码仅用于查询【侠境 / 试剑 PVE 战报】，与小程序绑定相互独立、不会互踢。"
                ),
                image_path=session.qr_image_path,
            )
            onebot_client.log("INFO", f"[大神扫码] 已向私聊 QQ {user_id} 发送登录二维码")

            async def _on_scanned() -> None:
                await onebot_client.send_private(
                    reply_private_uid,
                    text="已检测到扫码！请在手机【网易大神 App】上点击【确认登录】...",
                )

            async def _poll_task() -> None:
                try:
                    ds_b = await dashen_api.poll_qr_and_bind(session, timeout_sec=180.0, on_scanned=_on_scanned)
                    onebot_client.log("INFO", f"[大神扫码] QQ {user_id} 绑定成功：{ds_b.role_name} ({ds_b.role_id})")
                    await onebot_client.send_private(
                        reply_private_uid,
                        text=(
                            f"网易大神扫码绑定成功！\n"
                            f"角色：{ds_b.role_name}（ID：{ds_b.role_id}）\n"
                            f"大神昵称：{ds_b.ds_nick or '已绑定'}\n"
                            f"现在可以在群里或私聊发送 {prefix}pve、{prefix}侠境、{prefix}试剑 查看副本记录与单场全队明细啦！\n"
                            f"（也可以私聊发送 {prefix}充值 查询累计充值金额；如需查面板/装备/毕业率/体力/探索/止戈，仍需单独通过 {prefix}绑定 绑定小程序）"
                        ),
                    )
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    onebot_client.log("WARN", f"[大神扫码] QQ {user_id} 扫码未完成: {exc}")
                    await onebot_client.send_private(reply_private_uid, text=f"网易大神扫码绑定未完成：{exc}")

            task = asyncio.create_task(_poll_task(), name=f"ds-qr-bind-{user_id}")
            dashen_api.register_qr_task(user_id, task)
        except Exception as exc:
            onebot_client.log("ERROR", f"[大神扫码] 生成二维码失败: {exc}")
            await reply(f"生成网易大神登录二维码失败：{exc}")
        return

    if cmd in ("大神解绑", "解绑大神", "dsunbind"):
        dashen_api.clear_gmsdk_token_cache(user_id)
        if db.delete_dashen_binding(user_id):
            onebot_client.log("INFO", f"[大神解绑] QQ {user_id} 已解除网易大神绑定")
            await reply("已解除你的网易大神扫码绑定并清除本地会话与战报缓存（不影响小程序绑定）。")
        else:
            await reply("你尚未通过网易大神扫码绑定角色。")
        return

    # 3.6 累计充值金额查询（强制仅限私聊、不支持 @他人，保护个人消费隐私）
    if cmd in ("充值", "累计充值", "查充值", "recharge"):
        if msg_type == "group":
            await reply(
                f"累计充值金额属于个人隐私，请私聊我发送：{prefix}充值",
                quote=False,
            )
            return
        ds_binding = db.get_dashen_binding(user_id)
        if ds_binding is None:
            await reply(
                f"累计充值查询需通过网易大神扫码授权。\n"
                f"请私聊我发送：{prefix}扫码绑定（手机网易大神 App 扫一扫即可，与小程序绑定相互独立）"
            )
            return
        try:
            force = "刷新" in arg
            rdata, from_cache, ts_r = await dashen_api.get_recharge_amount(ds_binding, force_refresh=force)
            amount_text = str(rdata.get("amount_text") or "")
            raw_text = str(rdata.get("raw_text") or "")
            role_name = str(rdata.get("role_name") or ds_binding.role_name or "无名游侠")
            cache_note = "缓存" if from_cache else "最新查询"
            sync_time = datetime.fromtimestamp(ts_r).strftime("%m-%d %H:%M")
            if amount_text:
                await reply(
                    f"【{role_name} · 累计充值】\n"
                    f"当前累计充值：{amount_text}\n"
                    f"数据时间：{sync_time}（{cache_note}，官方数据存在一定延迟）"
                )
            else:
                await reply(
                    f"【{role_name} · 累计充值】\n"
                    f"{raw_text or '未获取到充值信息'}\n"
                    f"数据时间：{sync_time}（{cache_note}）"
                )
        except DashenAuthExpiredError as exc:
            await reply(str(exc))
        except DashenApiError as exc:
            await reply(f"查询累计充值失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"查询累计充值异常: {exc}")
            await reply(f"查询累计充值出错：{exc}")
        return

    if cmd in ("pve", "副本", "侠境", "百业侠境", "试剑", "xiajing", "shijian"):
        other_ats_ds = [q for q in at_list if q != bot_qq]
        ds_target_qq = other_ats_ds[0] if other_ats_ds else user_id
        ds_binding = db.get_dashen_binding(ds_target_qq)
        if ds_binding is None:
            if ds_target_qq != user_id:
                await reply("对方还没有通过网易大神扫码绑定哦。")
            else:
                await reply(
                    f"侠境/试剑 PVE 战报需通过网易大神扫码授权。\n"
                    f"请私聊我发送：{prefix}扫码绑定（手机网易大神 App 扫一扫即可，与小程序绑定相互独立）"
                )
            return

        try:
            force = "刷新" in arg
            num_m = re.search(r"\b(\d{1,2})\b", arg)
            has_num = num_m is not None
            pick_idx = max(1, int(num_m.group(1))) if num_m else 1
            # 统一规则：未带编号时默认输出记录列表，带具体编号（如 /侠境 1、/pve 2）才输出单场明细
            want_list = not has_num or any(k in arg for k in ("列表", "记录", "目录", "list"))

            list_data, _, ts_l = await dashen_api.get_pve_battle_list(ds_binding, force_refresh=force)
            all_records = list_data.get("records") or []
            if cmd in ("侠境", "百业侠境", "xiajing"):
                if cmd == "百业侠境":
                    filtered = [r for r in all_records if str(r.get("wanfa") or "") == "百业侠境"]
                    filter_label = "百业侠境"
                    cmd_hint = "百业侠境"
                else:
                    filtered = [r for r in all_records if "侠境" in str(r.get("wanfa") or "")]
                    filter_label = "侠境"
                    cmd_hint = "侠境"
            elif cmd in ("试剑", "shijian"):
                filtered = [r for r in all_records if str(r.get("wanfa") or "") == "试剑"]
                filter_label = "试剑"
                cmd_hint = "试剑"
            else:
                # /pve /副本 默认查询全部副本记录，不区分侠境与试剑
                filtered = list(all_records)
                filter_label = "PVE副本"
                cmd_hint = "pve"

            if not filtered:
                await reply(f"近期暂无【{filter_label}】通关记录（可发送 {prefix}pve 查看全部 PVE 记录）。")
                return

            if want_list:
                img_path = await render_pve_list_card(
                    ds_binding.role_name or "无名游侠",
                    ds_binding.role_avatar,
                    filtered,
                    list_data,
                    ds_binding.qq_id,
                    ts_l,
                    filter_label=filter_label,
                    cmd_hint=cmd_hint,
                    force=force,
                )
                await reply(image_path=img_path)
                return

            if pick_idx > len(filtered):
                await reply(f"近期仅有 {len(filtered)} 场【{filter_label}】记录，请输入 1~{len(filtered)} 之间的编号。")
                return

            chosen = filtered[pick_idx - 1]
            bid = str(chosen.get("fbBattleId") or "")
            if not bid:
                await reply("该场记录缺少战报 ID，暂时无法查看明细。")
                return

            detail_data, _, ts_d = await dashen_api.get_pve_battle_detail(ds_binding, bid, force_refresh=force)
            liupai_map, kongfu_map = await dashen_api.get_ds_dicts()
            img_path = await render_pve_battle_card(
                chosen,
                detail_data,
                filtered,
                list_data,
                ds_binding.role_id,
                ds_binding.qq_id,
                max(ts_l, ts_d),
                liupai_map=liupai_map,
                kongfu_map=kongfu_map,
                filter_label=filter_label,
                cmd_hint=cmd_hint,
                force=force,
            )
            await reply(image_path=img_path)
        except DashenAuthExpiredError as exc:
            await reply(str(exc))
        except DashenApiError as exc:
            await reply(f"查询战报失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染 PVE 战报失败: {exc}")
            await reply(f"生成 PVE 战报图出错：{exc}")
        return

    # 4. 提醒开关指令
    if cmd in ("开启提醒", "打开提醒"):
        b = db.get_binding(user_id)
        if not b:
            await reply(f"你还没有绑定角色，请先私聊我发送 {prefix}绑定 <token>")
            return
        mode = b.notify_mode
        gid = b.notify_group_id
        if "群" in arg and msg_type == "group" and group_id > 0:
            mode = "group"
            gid = group_id
        elif "私聊" in arg:
            mode = "private"
        elif msg_type == "group" and group_id > 0 and not gid:
            # 群里直接发开启提醒但未指定方式时，保持默认私聊，记录群号备用
            gid = group_id
        db.update_binding_fields(user_id, remind_enabled=True, notify_mode=mode, notify_group_id=gid)
        target_desc = f"本群 ({gid}) @你" if mode == "group" and gid else "私聊"
        await reply(
            f"已开启心力/体力主动提醒（通知方式：{target_desc}）。\n"
            f"当前阈值：心力 ≥ {cfg.reminder.xinli_threshold} / 体力 ≥ {cfg.reminder.tili_threshold}"
        )
        return

    if cmd in ("关闭提醒", "停止提醒"):
        b = db.get_binding(user_id)
        if not b:
            await reply("你尚未绑定燕云角色。")
            return
        db.update_binding_fields(user_id, remind_enabled=False)
        await reply("已关闭你的心力/体力主动提醒。")
        return

    # 其余查询指令：支持「@群友 /面板」与「/面板 @群友」两种写法，自动过滤 @机器人 自身与引用回复自动附带的 at
    other_ats = [q for q in at_list if q != bot_qq]
    other_at_cmds = (
        "面板", "角色", "名片", "备战",
        "装备", "属性", "词条", "战斗属性",
        "毕业率", "毕业", "byl", "graduation",
        "体力", "心力", "日常", "不肝",
        "鹅", "鹅力", "战力", "造诣", "鹅值", "goose",
        "探索", "探索度", "区域",
        "百业",
        "止戈", "论剑", "争锋", "群策", "演武", "天下争鸣", "争鸣", "pvp", "zhige",
    )
    target_qq = other_ats[0] if (other_ats and cmd in other_at_cmds) else user_id
    if target_qq != user_id:
        onebot_client.log("INFO", f"[查询他人] 发送者 QQ {user_id} -> 目标 QQ {target_qq} ({prefix}{cmd})")

    binding = db.get_binding(target_qq)
    if binding is None:
        if target_qq != user_id:
            await reply("对方还没有绑定燕云角色哦。")
        else:
            await reply(
                f"你尚未绑定角色，请先私聊我发送：{prefix}绑定 你的access_token\n"
                f"（不知道怎么获取 Token？发送 {prefix}教程 查看绑定步骤）"
            )
        return

    # 5. 强制刷新缓存
    if cmd in ("刷新", "同步", "refresh"):
        try:
            data, _, ts = await yysls_api.get_regional_data(binding, force_refresh=True)
            m = data.get("merge1Vo") or {}
            await reply(
                f"已强制同步最新小程序数据（{datetime.fromtimestamp(ts).strftime('%H:%M:%S')}）：\n"
                f"角色：{data.get('roleName')} | 造诣：{int(data.get('xiuWeiKungFu') or 0)/10000:.3f}鹅\n"
                f"心力：{m.get('xinliVal', 0)}/{m.get('xinliMaxVal', 600)} | 体力：{m.get('tiliVal', 0)}/{m.get('tiliMaxVal', 2500)}\n"
                "（注：网易官方小程序数据源本身约有 1 小时延迟）"
            )
        except Exception as exc:
            await reply(f"刷新失败：{exc}")
        return

    # 6. 角色面板长图
    if cmd in ("面板", "角色", "名片", "备战"):
        try:
            force = "刷新" in arg
            data, _, ts = await yysls_api.get_regional_data(binding, force_refresh=force)
            img_path = await render_role_card(data, binding.qq_id, ts)
            await reply(image_path=img_path)
        except YyslsApiError as exc:
            await reply(f"查询失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染角色面板失败: {exc}")
            await reply(f"生成面板图出错：{exc}")
        return

    # 7. 完整装备与战斗属性长图
    if cmd in ("装备", "属性", "词条", "战斗属性"):
        try:
            force = "刷新" in arg
            data, _, ts = await yysls_api.get_regional_data(binding, force_refresh=force)
            img_path = await render_equip_attr_card(data, binding.qq_id, ts)
            await reply(image_path=img_path)
        except YyslsApiError as exc:
            await reply(f"查询失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染装备属性失败: {exc}")
            await reply(f"生成装备属性图出错：{exc}")
        return

    # 8. 体力 / 心力 / 日常资源图表
    if cmd in ("体力", "心力", "日常", "不肝"):
        try:
            force = "刷新" in arg
            data, from_cache, ts = await yysls_api.get_regional_data(binding, force_refresh=force)
            try:
                img_path = await render_resource_card(
                    data,
                    binding.qq_id,
                    ts,
                    from_cache=from_cache,
                    remind_enabled=bool(binding.remind_enabled),
                    notify_mode=str(binding.notify_mode or "private"),
                    reminder_cfg=cfg.reminder,
                    force=force,
                )
                await reply(image_path=img_path)
            except Exception as render_exc:
                onebot_client.log("ERROR", f"渲染体力心力图失败，回退文本输出: {render_exc}")
                m = data.get("merge1Vo") or {}
                xl_v, xl_m = int(m.get("xinliVal") or 0), int(m.get("xinliMaxVal") or 600)
                tl_v, tl_m = int(m.get("tiliVal") or 0), int(m.get("tiliMaxVal") or 2500)
                bg_v = int(m.get("buganVal") or 0)
                xl_est = _estimate_full_time(xl_v, xl_m, cfg.reminder.xinli_minutes_per_point, ts)
                tl_est = _estimate_tili_full_time(
                    tl_v,
                    tl_m,
                    cfg.reminder.tili_daily_recover,
                    cfg.reminder.tili_reset_hour,
                    ts,
                )
                cache_note = "缓存" if from_cache else "最新拉取"
                await reply(
                    f"【{data.get('roleName')} · 日常资源】\n"
                    f"• 心力：{xl_v} / {xl_m}（{xl_est}）\n"
                    f"• 体力：{tl_v} / {tl_m}（{tl_est}）\n"
                    f"• 不肝(么玉)：{bg_v}\n"
                    f"同步于 {datetime.fromtimestamp(ts).strftime('%H:%M')}（{cache_note}，官方约 1 小时延迟）"
                )
        except YyslsApiError as exc:
            await reply(f"查询失败：{exc}")
        except Exception as exc:
            await reply(f"查询失败：{exc}")
        return

    # 9. 鹅 / 鹅力 / 战力 / 造诣历史长图
    if cmd in ("鹅", "鹅力", "战力", "造诣", "鹅值", "goose"):
        try:
            force = "刷新" in arg
            role_data, _, ts_r = await yysls_api.get_regional_data(binding, force_refresh=force)
            gdata, _, ts_g = await yysls_api.get_goose_data(binding, force_refresh=force)
            img_path = await render_goose_card(role_data, gdata, binding.qq_id, max(ts_r, ts_g))
            await reply(image_path=img_path)
        except YyslsApiError as exc:
            await reply(f"查询造诣失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染造诣趋势图失败: {exc}")
            await reply(f"生成造诣趋势图出错：{exc}")
        return

    # 10. 区域探索度长图
    if cmd in ("探索", "探索度", "区域"):
        try:
            force = "刷新" in arg
            role_data, _, ts_r = await yysls_api.get_regional_data(binding, force_refresh=force)
            explore_data: dict[str, Any] | None = None
            ts_e = ts_r
            try:
                explore_data, _, ts_e = await yysls_api.get_exploration_data(binding, force_refresh=force)
            except Exception as exp_exc:
                onebot_client.log("WARN", f"[探索度] explorationV2 拉取降级，使用主数据兜底: {exp_exc}")
            img_path = await render_explore_card(role_data, explore_data, binding.qq_id, max(ts_r, ts_e))
            await reply(image_path=img_path)
        except YyslsApiError as exc:
            await reply(f"查询探索度失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染探索度长图失败: {exc}")
            await reply(f"生成探索度图出错：{exc}")
        return

    # 11. 流派属性毕业率长图
    if cmd in ("毕业率", "毕业", "byl", "graduation"):
        try:
            force = "刷新" in arg
            role_data, _, ts = await yysls_api.get_regional_data(binding, force_refresh=force)
            img_path, _ = await render_graduation_card(role_data, binding.qq_id, ts)
            await reply(image_path=img_path)
        except UnsupportedLiupaiError as exc:
            await reply(str(exc))
        except YyslsApiError as exc:
            await reply(f"查询毕业率失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染毕业率长图失败: {exc}")
            await reply(f"生成毕业率图出错：{exc}")
        return

    # 12. 止戈深度战绩长图（/止戈 自动五模式汇总+主力深度报告；指定模式则出独立深度报告）
    if cmd in ("止戈", "论剑", "争锋", "群策", "演武", "天下争鸣", "争鸣", "pvp", "zhige"):
        try:
            force = "刷新" in arg
            dim_key, _ = resolve_zhige_dimension(arg)
            role_data, _, ts_r = await yysls_api.get_regional_data(binding, force_refresh=force)

            explicit_mode = cmd not in ("止戈", "pvp", "zhige") or any(
                k in arg for k in ("论剑", "争锋", "群策", "演武", "天下争鸣", "争鸣")
            )
            if explicit_mode:
                game_mode, _ = resolve_zhige_mode(cmd, arg)
                zdata, _, ts_z = await yysls_api.get_zhige_data(
                    binding,
                    game_mode=game_mode,
                    dimension=dim_key,
                    force_refresh=force,
                )
                img_path = await render_zhige_card(
                    role_data,
                    zdata.get("season"),
                    zdata.get("overview"),
                    zdata.get("trend"),
                    zdata.get("records"),
                    binding.qq_id,
                    max(ts_r, ts_z),
                    game_mode=game_mode,
                    dimension=dim_key,
                )
            else:
                zdata, _, ts_z = await yysls_api.get_zhige_summary_data(
                    binding,
                    force_refresh=force,
                )
                all_ov_raw = zdata.get("all_overviews") or {}
                all_ov = {int(k): v for k, v in all_ov_raw.items() if isinstance(v, dict)}
                img_path = await render_zhige_summary_card(
                    role_data,
                    zdata.get("season"),
                    all_ov,
                    binding.qq_id,
                    max(ts_r, ts_z),
                )
            await reply(image_path=img_path)
        except YyslsApiError as exc:
            await reply(f"查询止戈战绩失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染止戈战绩图失败: {exc}")
            await reply(f"生成止戈战绩图出错：{exc}")
        return

    # 13. 百业基本信息、社长副社长与全员名单长图
    if cmd == "百业":
        try:
            force = "刷新" in arg
            baiye_data, _, ts_b = await yysls_api.get_baiye_basic(binding, force_refresh=force)
            img_path = await render_baiye_card(
                baiye_data,
                binding.qq_id,
                ts_b,
                self_role_id=str(binding.role_id or ""),
                force=force,
            )
            await reply(image_path=img_path)
        except YyslsApiError as exc:
            await reply(f"查询百业信息失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染百业信息图失败: {exc}")
            await reply(f"生成百业信息图出错：{exc}")
        return
