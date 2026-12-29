from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from app.baiye_renderer import render_baiye_card
from app.club_report_renderer import render_club_week_report_card
from app.config import BASE_DIR, config_store
from app.dashen_adapter import build_goose_data_from_bundle
from app.dashen_api import DashenApiError, DashenAuthExpiredError, dashen_api
from app.dashen_renderer import render_pve_battle_card, render_pve_list_card
from app.db import UserBinding, db
from app.graduation_engine import UnsupportedLiupaiError
from app.graduation_renderer import render_graduation_card
from app.help_renderer import render_help_menu_card
from app.onebot_client import onebot_client
from app.profile_cache import (
    ensure_profiles_backfilled,
    get_all_ranked_boards,
    get_ranked_entries,
    resolve_rank_dimension,
    sync_from_graduation,
    sync_full_dashen_profile,
)
from app.renderer import (
    render_equip_attr_card,
    render_explore_card,
    render_goose_card,
    render_role_card,
)
from app.top_renderer import render_rank_card, render_top_overview_card
from app.yysls_api import decode_jwt_meta, yysls_api
from app.zhige_renderer import (
    render_dashen_zhige_card,
    render_dashen_zhige_summary_card,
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
    cleaned_for_at = re.sub(r"^\[CQ:reply,[^\]]+\]\s*\[CQ:at,qq=\d+[^\]]*\]", "", raw)
    for m in re.finditer(r"\[CQ:at,qq=(\d+)[^\]]*\]", cleaned_for_at):
        at_list.append(int(m.group(1)))
    clean = re.sub(r"\[CQ:[^\]]+\]", "", raw).strip()
    return clean, at_list


def build_help_text(prefix: str) -> str:
    """纯文本帮助兜底（正常情况均直接发送长久缓存的 2x 国风帮助菜单图）"""
    return (
        "【燕云十六声小助手 · 指令指南（网易大神直连版）】\n"
        f"• {prefix}扫码绑定 / {prefix}绑定  仅限私聊，网易大神 App 扫码一键绑定\n"
        f"• {prefix}面板 / {prefix}装备 / {prefix}属性 / {prefix}毕业率 / {prefix}鹅 [@群友]\n"
        f"• {prefix}词条  查看 120 阶装备词条配比参考图\n"
        f"• {prefix}top / {prefix}排行  查看造诣/风华/探索/毕业/累充五榜及单榜\n"
        f"• {prefix}探索 / {prefix}止戈 / {prefix}论剑 / {prefix}争锋 / {prefix}群策 / {prefix}演武 / {prefix}天下争鸣 [@群友]\n"
        f"• {prefix}百业 / {prefix}百业周报 [本周|刷新] [@群友]\n"
        f"• {prefix}pve / {prefix}侠境 / {prefix}试剑 [编号|刷新] [@群友]\n"
        f"• {prefix}充值  仅限私聊查询累计充值金额\n"
        f"• {prefix}刷新 / {prefix}解绑"
    )


async def bind_token_for_qq(qq_id: int, token: str) -> UserBinding:
    """保留历史小程序 Token 绑定函数以兼容旧工具/脚本调用，线上机器人统一走网易大神扫码绑定。"""
    token = token.strip()
    if len(token) < 30 or "." not in token:
        raise ValueError("Token 格式不正确。")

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
    )
    db.upsert_binding(binding)
    db.clear_cache(qq_id)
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
    bind_cmds = ("扫码绑定", "大神绑定", "绑定大神", "绑定", "bind", "dsbind", "教程", "绑定教程", "怎么绑定", "如何绑定")
    direct_cmds = help_cmds + ("扫码绑定", "绑定", "教程", "绑定教程", "怎么绑定", "如何绑定")
    bot_qq = int(event.get("self_id") or onebot_client.get_status().get("self_id") or 0)
    is_at_bot = bool(bot_qq and bot_qq in at_list)

    if text.startswith(prefix):
        body = text[len(prefix):].strip()
    elif (msg_type == "private" or is_at_bot) and text.strip().lower() in direct_cmds:
        body = text.strip()
    else:
        return

    if not body:
        return

    parts = body.split(maxsplit=1)
    cmd = parts[0].strip().lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    safe_arg = "***" if cmd in ("绑定", "bind") and len(arg) > 30 else arg[:30]
    src_desc = f"群 {group_id} / QQ {user_id}" if msg_type == "group" else f"私聊 QQ {user_id}"
    onebot_client.log("INFO", f"[收到指令] ({post_type}) {src_desc} -> {prefix}{cmd} {safe_arg}".strip())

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

    # 1. 帮助菜单（发送长久缓存的 2x 国风指令菜单图）
    if cmd in help_cmds:
        try:
            menu_img = await asyncio.to_thread(render_help_menu_card, prefix)
            await reply(image_path=menu_img)
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染帮助菜单图失败，回退文本: {exc}")
            await reply(build_help_text(prefix))
        return

    # 1.5 已精简下线指令友好提示（心力/体力/定时提醒）
    if cmd in ("体力", "心力", "日常", "不肝", "开启提醒", "打开提醒", "关闭提醒", "停止提醒"):
        await reply(
            f"小助手已全面升级为网易大神纯手机扫码直连，体力/心力查询与定时提醒已精简下线。\n"
            f"发送 {prefix}帮助 查看全部可用功能菜单！"
        )
        return

    # 1.6 江湖风云录五榜总览 & 各维度 TOP 10 分榜（未绑定用户也可查看）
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
                    await reply(f"当前还没有已同步数据的游侠，私聊发送 {prefix}扫码绑定 后查一次 {prefix}面板 即可上榜！")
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

    # 2. 统一网易大神扫码绑定（兼容 /绑定 /扫码绑定 /大神绑定 /教程）
    if cmd in bind_cmds:
        if msg_type == "group":
            await reply(
                f"为防止群内他人误扫导致账号串绑，请不要在群里发起扫码！\n"
                f"请私聊我发送：{prefix}扫码绑定（或 {prefix}绑定），用手机【网易大神 App】扫一扫即可完成绑定。",
                quote=False,
            )
            return
        try:
            session = await dashen_api.start_qr_session(user_id)
            await reply(
                content=(
                    "请打开手机【网易大神 App】-> 首页右上角【扫一扫】扫描下方二维码（3 分钟内有效）：\n"
                    "绑定后即可在群聊或私聊使用面板、装备、毕业率、探索、止戈、百业、百业周报、PVE 战报及累充等全部功能（不会互踢游戏或 App）。"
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
                    # 绑定后立即预拉角色与毕业率，并异步补齐脱敏累充，确保全五榜开箱即用
                    try:
                        await dashen_api.get_role_bundle(ds_b, force_refresh=True)
                    except Exception:
                        pass
                    asyncio.create_task(
                        sync_full_dashen_profile(ds_b, force_role=False, force_recharge=True),
                        name=f"ds-profile-warmup-{user_id}",
                    )
                    await onebot_client.send_private(
                        reply_private_uid,
                        text=(
                            f"网易大神扫码绑定成功！\n"
                            f"角色：{ds_b.role_name}（ID：{ds_b.role_id}）\n"
                            f"大神昵称：{ds_b.ds_nick or '已绑定'}\n"
                            f"现在可以在群里或私聊发送 {prefix}面板、{prefix}装备、{prefix}毕业率、{prefix}百业、{prefix}百业周报、{prefix}pve 等全部指令啦！\n"
                            f"（发送 {prefix}帮助 可查看完整图文菜单）"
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

    # 3. 统一解绑指令（清理网易大神绑定与缓存）
    if cmd in ("解绑", "unbind", "大神解绑", "解绑大神", "dsunbind"):
        dashen_api.clear_gmsdk_token_cache(user_id)
        if db.delete_dashen_binding(user_id):
            onebot_client.log("INFO", f"[解绑] QQ {user_id} 已解除网易大神绑定")
            await reply("已解除你的网易大神扫码绑定并清除本地会话与缓存数据。")
        else:
            await reply("你尚未绑定燕云角色。")
        return

    # 4. 累计充值金额查询（强制仅限私聊、不支持 @他人）
    if cmd in ("充值", "累计充值", "查充值", "recharge"):
        if msg_type == "group":
            await reply(
                f"累计充值金额属于个人隐私，请私聊我发送：{prefix}充值",
                quote=False,
            )
            return
        ds_binding = db.get_dashen_binding(user_id)
        if ds_binding is None:
            await reply(f"你尚未绑定角色，请先私聊我发送：{prefix}扫码绑定（手机网易大神 App 扫一扫即可）")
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

    # 5. 其余所有查询指令统一走网易大神绑定（支持 @群友 查询他人）
    other_ats = [q for q in at_list if q != bot_qq]
    other_at_cmds = (
        "面板", "角色", "名片", "备战",
        "装备", "属性", "战斗属性",
        "毕业率", "毕业", "byl", "graduation",
        "鹅", "鹅力", "战力", "造诣", "鹅值", "goose",
        "探索", "探索度", "区域",
        "止戈", "论剑", "争锋", "群策", "演武", "天下争鸣", "争鸣", "pvp", "zhige",
        "百业", "百业周报", "周报", "clubreport",
        "pve", "副本", "侠境", "百业侠境", "试剑", "xiajing", "shijian",
    )
    if cmd not in other_at_cmds and cmd not in ("刷新", "同步", "refresh"):
        return

    target_qq = other_ats[0] if (other_ats and cmd in other_at_cmds) else user_id
    if target_qq != user_id:
        onebot_client.log("INFO", f"[查询他人] 发送者 QQ {user_id} -> 目标 QQ {target_qq} ({prefix}{cmd})")

    ds_binding = db.get_dashen_binding(target_qq)
    if ds_binding is None:
        if target_qq != user_id:
            await reply("对方还没有通过网易大神扫码绑定哦。")
        else:
            await reply(
                f"你尚未绑定角色，请先私聊我发送：{prefix}扫码绑定\n"
                f"（手机【网易大神 App】扫一扫即可完成绑定，无需电脑）"
            )
        return

    # 6. 强制刷新缓存
    if cmd in ("刷新", "同步", "refresh"):
        try:
            data, _, ts = await dashen_api.get_role_bundle(ds_binding, force_refresh=True)
            club_note = ""
            try:
                club_d, _, _ = await dashen_api.get_club_info(ds_binding, force_refresh=True)
                club_note = f" | 百业：{club_d.get('clubName')}（活跃 {int(club_d.get('liveness') or 0):,}）"
            except Exception:
                pass
            # 顺手后台刷新累充缓存，确保五榜数据全部最新
            asyncio.create_task(
                sync_full_dashen_profile(ds_binding, force_role=False, force_recharge=True),
                name=f"ds-refresh-rc-{ds_binding.qq_id}",
            )
            await reply(
                f"已强制同步最新网易大神数据（{datetime.fromtimestamp(ts).strftime('%H:%M:%S')}）：\n"
                f"角色：{data.get('roleName')} | 造诣：{int(data.get('xiuWeiKungFu') or 0) / 10000:.3f}鹅\n"
                f"风华：{int(data.get('fashionScore') or 0):,} | 探索造诣：{int(data.get('xiuweiExplore') or 0):,}{club_note}\n"
                "（注：网易官方数据源本身约有 1 小时延迟，五榜与累充已同步更新）"
            )
        except DashenAuthExpiredError as exc:
            await reply(str(exc))
        except Exception as exc:
            await reply(f"刷新失败：{exc}")
        return

    # 7. 角色面板长图
    if cmd in ("面板", "角色", "名片", "备战"):
        try:
            force = "刷新" in arg
            data, _, ts = await dashen_api.get_role_bundle(ds_binding, force_refresh=force)
            img_path = await render_role_card(data, ds_binding.qq_id, ts, force=force)
            await reply(image_path=img_path)
        except (DashenAuthExpiredError, DashenApiError) as exc:
            await reply(f"查询失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染角色面板失败: {exc}")
            await reply(f"生成面板图出错：{exc}")
        return

    # 8. 完整装备与战斗属性长图
    if cmd in ("装备", "属性", "战斗属性"):
        try:
            force = "刷新" in arg
            data, _, ts = await dashen_api.get_role_bundle(ds_binding, force_refresh=force)
            img_path = await render_equip_attr_card(data, ds_binding.qq_id, ts, force=force)
            await reply(image_path=img_path)
        except (DashenAuthExpiredError, DashenApiError) as exc:
            await reply(f"查询失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染装备属性失败: {exc}")
            await reply(f"生成装备属性图出错：{exc}")
        return

    # 9. 流派属性毕业率长图
    if cmd in ("毕业率", "毕业", "byl", "graduation"):
        try:
            force = "刷新" in arg
            role_data, _, ts = await dashen_api.get_role_bundle(ds_binding, force_refresh=force)
            img_path, report = await render_graduation_card(role_data, ds_binding.qq_id, ts, force=force)
            if report is not None:
                sync_from_graduation(ds_binding.qq_id, report, ts)
            await reply(image_path=img_path)
        except UnsupportedLiupaiError as exc:
            await reply(str(exc))
        except (DashenAuthExpiredError, DashenApiError) as exc:
            await reply(f"查询毕业率失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染毕业率长图失败: {exc}")
            await reply(f"生成毕业率图出错：{exc}")
        return

    # 10. 鹅 / 鹅力 / 战力 / 造诣近 30 日走势长图
    if cmd in ("鹅", "鹅力", "战力", "造诣", "鹅值", "goose"):
        try:
            force = "刷新" in arg
            role_data, _, ts = await dashen_api.get_role_bundle(ds_binding, force_refresh=force)
            gdata = build_goose_data_from_bundle(role_data)
            img_path = await render_goose_card(role_data, gdata, ds_binding.qq_id, ts, force=force)
            await reply(image_path=img_path)
        except (DashenAuthExpiredError, DashenApiError) as exc:
            await reply(f"查询造诣失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染造诣趋势图失败: {exc}")
            await reply(f"生成造诣趋势图出错：{exc}")
        return

    # 11. 区域探索度长图（网易大神版：总探索造诣 + 八域探索分 + 宝箱/蹊跷）
    if cmd in ("探索", "探索度", "区域"):
        try:
            force = "刷新" in arg
            role_data, _, ts = await dashen_api.get_role_bundle(ds_binding, force_refresh=force)
            img_path = await render_explore_card(role_data, None, ds_binding.qq_id, ts, force=force)
            await reply(image_path=img_path)
        except (DashenAuthExpiredError, DashenApiError) as exc:
            await reply(f"查询探索度失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染探索度长图失败: {exc}")
            await reply(f"生成探索度图出错：{exc}")
        return

    # 12. 止戈战绩长图（网易大神 5 模式汇总或单模式每日上分走势与近期明细）
    if cmd in ("止戈", "论剑", "争锋", "群策", "演武", "天下争鸣", "争鸣", "pvp", "zhige"):
        try:
            force = "刷新" in arg
            role_data, _, ts_r = await dashen_api.get_role_bundle(ds_binding, force_refresh=force)
            pvp_items, _, ts_p = await dashen_api.get_pvp_data(ds_binding, force_refresh=force)

            explicit_mode = cmd not in ("止戈", "pvp", "zhige") or any(
                k in arg for k in ("论剑", "争锋", "群策", "演武", "天下争鸣", "争鸣")
            )
            if explicit_mode:
                game_mode, _ = resolve_zhige_mode(cmd, arg)
                img_path = await render_dashen_zhige_card(
                    role_data,
                    pvp_items,
                    ds_binding.qq_id,
                    max(ts_r, ts_p),
                    game_mode=game_mode,
                    force=force,
                )
            else:
                img_path = await render_dashen_zhige_summary_card(
                    role_data,
                    pvp_items,
                    ds_binding.qq_id,
                    max(ts_r, ts_p),
                    force=force,
                )
            await reply(image_path=img_path)
        except (DashenAuthExpiredError, DashenApiError) as exc:
            await reply(f"查询止戈战绩失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染止戈战绩图失败: {exc}")
            await reply(f"生成止戈战绩图出错：{exc}")
        return

    # 13. 百业基本信息、公告、社长副社长与全员花名册（按活跃度排序，低活跃标红）
    if cmd == "百业":
        try:
            force = "刷新" in arg
            club_data, _, ts_b = await dashen_api.get_club_info(ds_binding, force_refresh=force)
            img_path = await render_baiye_card(
                club_data,
                ds_binding.qq_id,
                ts_b,
                self_role_id=str(ds_binding.role_id or ""),
                force=force,
            )
            await reply(image_path=img_path)
        except (DashenAuthExpiredError, DashenApiError) as exc:
            await reply(f"查询百业信息失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染百业信息图失败: {exc}")
            await reply(f"生成百业信息图出错：{exc}")
        return

    # 14. 百业周报（默认查上周完整版 weekOffset=1，带「本周/这周/当周/实时」查本周实时版 weekOffset=0）
    if cmd in ("百业周报", "周报", "clubreport"):
        try:
            force = "刷新" in arg
            want_cur = any(k in arg for k in ("本周", "这周", "当周", "实时", "今周"))
            wo = 0 if want_cur else 1
            rep_data, club_data, _, ts_w = await dashen_api.get_club_week_report(
                ds_binding,
                week_offset=wo,
                force_refresh=force,
            )
            cur_role = club_data.get("currentRole") if isinstance(club_data.get("currentRole"), dict) else {}
            self_name = str(cur_role.get("roleName") or ds_binding.role_name or "")
            img_path = await render_club_week_report_card(
                rep_data,
                club_data,
                ds_binding.qq_id,
                ts_w,
                week_offset=wo,
                self_role_id=str(ds_binding.role_id or ""),
                self_role_name=self_name,
                force=force,
            )
            await reply(image_path=img_path)
        except (DashenAuthExpiredError, DashenApiError) as exc:
            await reply(f"查询百业周报失败：{exc}")
        except Exception as exc:
            onebot_client.log("ERROR", f"渲染百业周报失败: {exc}")
            await reply(f"生成百业周报图出错：{exc}")
        return

    # 15. PVE 侠境 / 试剑战报
    if cmd in ("pve", "副本", "侠境", "百业侠境", "试剑", "xiajing", "shijian"):
        try:
            force = "刷新" in arg
            num_m = re.search(r"\b(\d{1,2})\b", arg)
            has_num = num_m is not None
            pick_idx = max(1, int(num_m.group(1))) if num_m else 1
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
