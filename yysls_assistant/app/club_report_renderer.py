from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

from app.config import RENDERS_DIR, ensure_dirs
from app.game_configs import game_configs
from app.renderer import (
    BG_CARD,
    BG_INK,
    BG_INK_CARD,
    BG_PAPER,
    BG_SUB,
    BORDER_DARK,
    BORDER_LIGHT,
    TEXT_BLUE,
    TEXT_DARK,
    TEXT_GOLD,
    TEXT_GOLD_DARK,
    TEXT_MUTED,
    TEXT_RED,
    TEXT_SUB,
    TEXT_WHITE,
    _HiDPICanvas,
    _fetch_cached_images,
    _render_cache,
    _trunc,
    _tw,
    fonts,
)

CLUB_REPORT_VER = "club_report_2x_v1"
CR_W = 880
CR_PAD = 24
CR_INNER_W = CR_W - CR_PAD * 2
SELF_BG = (254, 247, 228)
SELF_BAR = (196, 146, 48)
GREEN_UP = (42, 142, 86)


def _fmt_dt(raw: Any) -> str:
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}.{s[4:6]}.{s[6:]}"
    return s


def _fmt_sec(sec: Any) -> str:
    try:
        v = max(0, int(float(sec or 0)))
    except Exception:
        v = 0
    return f"{v // 60:02d}:{v % 60:02d}"


def _fmt_wan_val(val: Any) -> str:
    try:
        v = float(val or 0.0)
    except Exception:
        return "--"
    if v <= 0:
        return "--"
    if v >= 100_000_000:
        return f"{v / 100_000_000.0:.2f}亿"
    if v >= 10_000:
        return f"{v / 10_000.0:.1f}万"
    return f"{int(round(v)):,}"


def _fmt_delta(cur: int, prev: int, unit: str) -> tuple[str, tuple[int, int, int]]:
    diff = cur - prev
    if prev <= 0 and cur <= 0:
        return "暂无对比", (142, 146, 156)
    if diff > 0:
        return f"较前周 +{diff}{unit}", (136, 214, 166)
    if diff < 0:
        return f"较前周 {diff}{unit}", (236, 134, 126)
    return "与前周持平", (166, 170, 178)


def _resolve_wuxue_short(wuxue_ids: Any) -> str:
    if not isinstance(wuxue_ids, list) or not wuxue_ids:
        return ""
    lps: list[str] = []
    for wid in wuxue_ids[:2]:
        info = game_configs.get_kongfu(wid)
        lp = str(info.get("liupai_name") or "").strip()
        if lp and lp not in lps:
            lps.append(lp)
    return "/".join(lps)


def _draw_sec_title(d: Any, x: int, y: int, title: str, right_hint: str = "") -> None:
    d.rounded_rectangle([(x, y + 3), (x + 4, y + 20)], radius=2, fill=TEXT_GOLD_DARK)
    d.text((x + 12, y + 1), title, font=fonts.get(16, bold=True), fill=TEXT_DARK)
    if right_hint:
        f_rh = fonts.get(11)
        d.text((CR_W - CR_PAD - _tw(right_hint, f_rh), y + 5), right_hint, font=f_rh, fill=TEXT_MUTED)


async def render_club_week_report_card(
    report_data: dict[str, Any],
    club_info: dict[str, Any],
    qq_id: int,
    fetched_ts: float,
    *,
    week_offset: int = 1,
    self_role_id: str = "",
    self_role_name: str = "",
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》百业周报长图（总活跃 / 侠境环比 / 活跃榜 / 黑工榜 / 破军榜 / 双 Boss 三榜）"""
    ensure_dirs()
    await game_configs.ensure_fresh()

    wo = 0 if int(week_offset) == 0 else 1
    out_path = RENDERS_DIR / f"club_report_{qq_id}_w{wo}.png"
    sig_raw = (
        f"{CLUB_REPORT_VER}|{club_info.get('clubId')}|{wo}|{report_data.get('weekStartDt')}|"
        f"{report_data.get('totalLiveness')}|{report_data.get('totalInstanceCount')}|"
        f"{self_role_id}|{int(fetched_ts)}"
    )
    cache_key = hashlib.md5(sig_raw.encode("utf-8")).hexdigest()
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    club_name = str(club_info.get("clubName") or "未知百业").strip()
    club_icon = club_info.get("clubIcon") if isinstance(club_info.get("clubIcon"), dict) else {}
    flag_text = str(club_icon.get("text") or (club_name[0] if club_name else "业")).strip()[:2]
    period_label = "本周实时" if wo == 0 else "上周完整"
    s_dt = _fmt_dt(report_data.get("weekStartDt"))
    e_dt = _fmt_dt(report_data.get("weekEndDt"))
    date_range = f"{s_dt} ~ {e_dt}" if (s_dt and e_dt) else period_label

    # 1. 解析各板块数据
    act_raw = [x for x in (report_data.get("activityRank") or []) if isinstance(x, dict)]
    act_top10 = act_raw[:10]
    my_act_rank = 0
    my_act_val = 0
    for idx, row in enumerate(act_raw, start=1):
        if self_role_name and str(row.get("roleName") or "") == self_role_name:
            my_act_rank = idx
            my_act_val = int(row.get("liveness") or 0)
            break

    total_liveness = int(report_data.get("totalLiveness") or 0) or sum(int(x.get("liveness") or 0) for x in act_raw)
    inst_cnt = int(report_data.get("totalInstanceCount") or 0)
    inst_prev = int(report_data.get("totalInstanceCountLastWeek") or 0)
    pve_cnt = int(report_data.get("pveParticipants") or 0)
    pve_prev = int(report_data.get("pveParticipantsLastWeek") or 0)

    black_workers = [x for x in (report_data.get("topBlackWorkers") or []) if isinstance(x, dict)][:3]
    pojun_list = [x for x in (report_data.get("pojunRank") or []) if isinstance(x, dict)][:2]
    boss_list = [x for x in (report_data.get("bossRankList") or []) if isinstance(x, dict)]

    # 并发拉取黑工头像
    av_urls: set[str] = set()
    for bw in black_workers:
        u = game_configs.get_avatar_url(bw.get("avatarId"))
        if u:
            bw["_avatar_url"] = u
            av_urls.add(u)
    imgs: dict[str, Image.Image] = await _fetch_cached_images(av_urls) if av_urls else {}

    # 2. 动态高度计算
    header_h = 190
    sec_gap = 18
    sec_title_h = 28

    # 中部双栏高度：左栏活跃榜（10行 + 本人栏） vs 右栏（黑工卡 + 破军卡）
    act_rows = max(5, len(act_top10))
    left_box_h = 40 + act_rows * 32 + 44

    bw_card_h = 122 if black_workers else 84
    pojun_max_players = max((len((p.get("players") or [])[:5]) for p in pojun_list), default=0)
    pojun_card_h = (64 + max(3, pojun_max_players) * 30 + 12) if pojun_list else 112
    right_box_h = bw_card_h + 12 + pojun_card_h
    mid_box_h = max(left_box_h, right_box_h)

    # 下部双 Boss 三榜区
    boss_card_h = 264  # 顶栏 42 + 三列表头 28 + 5行*30 + 底部本人行 34 + 内边距 10
    boss_gap = 14
    boss_block_h = (
        sec_title_h + len(boss_list) * boss_card_h + max(0, len(boss_list) - 1) * boss_gap
        if boss_list
        else (sec_title_h + 88)
    )

    footer_h = 40
    total_h = (
        CR_PAD
        + header_h
        + sec_gap
        + sec_title_h
        + mid_box_h
        + sec_gap
        + boss_block_h
        + footer_h
    )

    surface = _HiDPICanvas(CR_W, total_h, (*BG_PAPER, 255))
    d = surface.draw

    x0, x1 = CR_PAD, CR_W - CR_PAD
    y = CR_PAD

    # ==================== 板块一：顶部墨金周报头卡 ====================
    d.rounded_rectangle([(x0, y), (x1, y + header_h)], radius=14, fill=BG_INK, outline=BORDER_DARK, width=1)
    d.line([(x0 + 18, y + 1), (x1 - 18, y + 1)], fill=(196, 156, 82), width=2)

    # 左侧旗帜印章
    fx, fy, fw, fh = x0 + 20, y + 18, 62, 62
    d.rounded_rectangle([(fx, fy), (fx + fw, fy + fh)], radius=12, fill=(138, 42, 38), outline=(222, 182, 108), width=2)
    f_flag = fonts.get(28 if len(flag_text) == 1 else 20, bold=True)
    d.text((fx + (fw - _tw(flag_text, f_flag)) / 2, fy + 12), flag_text, font=f_flag, fill=(252, 236, 198))

    tx = fx + fw + 16
    f_title = fonts.get(24, bold=True)
    title_s = _trunc(f"{club_name} · 百业周报", f_title, 480)
    d.text((tx, y + 18), title_s, font=f_title, fill=TEXT_WHITE)

    # 周期胶囊
    f_pill = fonts.get(12, bold=True)
    p_bg = (46, 98, 76) if wo == 0 else (92, 72, 38)
    p_fg = (210, 248, 224) if wo == 0 else TEXT_GOLD
    pw = _tw(period_label, f_pill) + 16
    px = tx + _tw(title_s, f_title) + 12
    d.rounded_rectangle([(px, y + 23), (px + pw, y + 45)], radius=11, fill=p_bg, outline=p_fg, width=1)
    d.text((px + 8, y + 26), period_label, font=f_pill, fill=p_fg)

    d.text((tx, y + 54), f"统计周期：{date_range}", font=fonts.get(13), fill=(186, 190, 198))

    # 右上角同步时间
    sync_s = datetime.fromtimestamp(fetched_ts).strftime("%m-%d %H:%M 同步")
    d.text((x1 - 20 - _tw(sync_s, fonts.get(11)), y + 24), sync_s, font=fonts.get(11), fill=(154, 158, 166))

    # 底部 3 项核心 KPI 条
    sy1, sy2 = y + 98, y + 172
    sx1, sx2 = x0 + 18, x1 - 18
    d.rounded_rectangle([(sx1, sy1), (sx2, sy2)], radius=10, fill=BG_INK_CARD, outline=(58, 62, 70), width=1)

    inst_delta, inst_dc = _fmt_delta(inst_cnt, inst_prev, "次")
    pve_delta, pve_dc = _fmt_delta(pve_cnt, pve_prev, "人")
    kpis = [
        ("全员总活跃度", f"{total_liveness:,}", f"上榜 {len(act_raw)} 位活跃成员", (164, 168, 176), TEXT_GOLD),
        ("侠境 BOSS 击杀", f"{inst_cnt} 次", inst_delta, inst_dc, TEXT_WHITE),
        ("侠境参与成员", f"{pve_cnt} 人", pve_delta, pve_dc, TEXT_WHITE),
    ]
    cw3 = (sx2 - sx1) / 3.0
    for idx, (kl, kv, ks, ksc, kvc) in enumerate(kpis):
        kx1 = sx1 + idx * cw3
        if idx > 0:
            d.line([(kx1, sy1 + 12), (kx1, sy2 - 12)], fill=(66, 70, 78), width=1)
        d.text((kx1 + 18, sy1 + 9), kl, font=fonts.get(12), fill=(164, 168, 176))
        d.text((kx1 + 18, sy1 + 29), kv, font=fonts.get(22, bold=True), fill=kvc)
        d.text((kx1 + cw3 - 16 - _tw(ks, fonts.get(12)), sy1 + 48), ks, font=fonts.get(12), fill=ksc)

    y += header_h + sec_gap

    # ==================== 板块二：活跃榜 TOP 10 + 黑工榜 + 破军竞速 ====================
    _draw_sec_title(d, x0, y, "周度荣誉风云榜", "活跃 · 劳模黑工 · 破军竞速")
    y += sec_title_h

    col_gap = 16
    left_w = 396
    right_w = CR_INNER_W - left_w - col_gap
    lx1, lx2 = x0, x0 + left_w
    rx1, rx2 = lx2 + col_gap, x1

    # ----- 左栏：周活跃度 TOP 10 -----
    d.rounded_rectangle([(lx1, y), (lx2, y + mid_box_h)], radius=12, fill=BG_CARD, outline=BORDER_LIGHT, width=1)
    d.rounded_rectangle([(lx1 + 1, y + 1), (lx2 - 1, y + 38)], radius=11, fill=(244, 241, 234))
    d.rectangle([(lx1 + 1, y + 28), (lx2 - 1, y + 38)], fill=(244, 241, 234))
    d.line([(lx1 + 1, y + 38), (lx2 - 1, y + 38)], fill=BORDER_LIGHT, width=1)
    d.text((lx1 + 16, y + 10), "周活跃度排行榜 TOP 10", font=fonts.get(14, bold=True), fill=TEXT_DARK)
    d.text((lx2 - 16 - _tw("活跃值", fonts.get(12)), y + 12), "活跃值", font=fonts.get(12), fill=TEXT_SUB)

    ay = y + 40
    if not act_top10:
        d.text((lx1 + 120, ay + 60), "本周暂无活跃排行数据", font=fonts.get(14), fill=TEXT_MUTED)
    else:
        for idx, row in enumerate(act_top10, start=1):
            rname = str(row.get("roleName") or "无名游侠")
            rval = int(row.get("liveness") or 0)
            is_me = bool(self_role_name and rname == self_role_name)
            if is_me:
                d.rectangle([(lx1 + 1, ay), (lx2 - 1, ay + 32)], fill=SELF_BG)
                d.rectangle([(lx1 + 1, ay + 4), (lx1 + 4, ay + 28)], fill=SELF_BAR)
            elif idx % 2 == 0:
                d.rectangle([(lx1 + 1, ay), (lx2 - 1, ay + 32)], fill=BG_SUB)

            # 排名徽章
            if idx <= 3:
                medal_cols = [(186, 134, 42), (138, 146, 158), (168, 108, 68)]
                d.rounded_rectangle([(lx1 + 14, ay + 6), (lx1 + 36, ay + 26)], radius=5, fill=medal_cols[idx - 1])
                d.text((lx1 + 21, ay + 8), str(idx), font=fonts.get(12, bold=True), fill=TEXT_WHITE)
            else:
                s_idx = f"{idx:02d}"
                d.text((lx1 + 16, ay + 8), s_idx, font=fonts.get(12), fill=TEXT_MUTED)

            d.text(
                (lx1 + 48, ay + 7),
                _trunc(rname, fonts.get(13, bold=is_me or idx <= 3), left_w - 140),
                font=fonts.get(13, bold=is_me or idx <= 3),
                fill=TEXT_GOLD_DARK if is_me else TEXT_DARK,
            )
            vs = f"{rval:,}"
            vf = fonts.get(13, bold=idx <= 3 or is_me)
            d.text((lx2 - 16 - _tw(vs, vf), ay + 7), vs, font=vf, fill=TEXT_GOLD_DARK if idx <= 3 else TEXT_SUB)
            ay += 32

    # 左栏底部：本人活跃排名固定条
    me_y = y + mid_box_h - 40
    d.line([(lx1 + 12, me_y), (lx2 - 12, me_y)], fill=BORDER_LIGHT, width=1)
    d.rounded_rectangle([(lx1 + 1, me_y + 1), (lx2 - 1, y + mid_box_h - 1)], radius=11, fill=SELF_BG)
    me_lbl = f"我的活跃排名：第 {my_act_rank} 名" if my_act_rank > 0 else "我的活跃排名：暂未上榜"
    d.text((lx1 + 16, me_y + 11), me_lbl, font=fonts.get(13, bold=True), fill=TEXT_GOLD_DARK)
    me_vs = f"{my_act_val:,}" if my_act_rank > 0 else "--"
    d.text((lx2 - 16 - _tw(me_vs, fonts.get(14, bold=True)), me_y + 10), me_vs, font=fonts.get(14, bold=True), fill=TEXT_GOLD_DARK)

    # ----- 右栏上：黑工劳模榜 -----
    d.rounded_rectangle([(rx1, y), (rx2, y + bw_card_h)], radius=12, fill=BG_CARD, outline=BORDER_LIGHT, width=1)
    d.rounded_rectangle([(rx1 + 1, y + 1), (rx2 - 1, y + 36)], radius=11, fill=(244, 241, 234))
    d.rectangle([(rx1 + 1, y + 26), (rx2 - 1, y + 36)], fill=(244, 241, 234))
    d.line([(rx1 + 1, y + 36), (rx2 - 1, y + 36)], fill=BORDER_LIGHT, width=1)
    d.text((rx1 + 14, y + 9), "百业黑工劳模榜", font=fonts.get(14, bold=True), fill=TEXT_DARK)
    d.text((rx2 - 14 - _tw("侠境带队/出勤最高", fonts.get(11)), y + 11), "侠境带队/出勤最高", font=fonts.get(11), fill=TEXT_MUTED)

    if not black_workers:
        d.text((rx1 + 128, y + 52), "本周期暂无黑工劳模记录", font=fonts.get(13), fill=TEXT_MUTED)
    else:
        n_bw = len(black_workers)
        bw_item_w = (right_w - 24 - max(0, n_bw - 1) * 10) // max(1, n_bw)
        for bi, bw in enumerate(black_workers):
            bx1 = rx1 + 12 + bi * (bw_item_w + 10)
            by1 = y + 46
            d.rounded_rectangle([(bx1, by1), (bx1 + bw_item_w, by1 + 66)], radius=9, fill=BG_SUB, outline=(232, 227, 218), width=1)
            av_im = imgs.get(bw.get("_avatar_url", ""))
            if av_im is not None:
                surface.paste_fit(av_im, (bx1 + 10, by1 + 11), (44, 44), radius=8)
            else:
                d.rounded_rectangle([(bx1 + 10, by1 + 11), (bx1 + 54, by1 + 55)], radius=8, fill=(224, 218, 206))
            bname = str(bw.get("roleName") or "无名游侠")
            bcnt = int(bw.get("count") or 0)
            d.text((bx1 + 62, by1 + 12), _trunc(bname, fonts.get(13, bold=True), bw_item_w - 72), font=fonts.get(13, bold=True), fill=TEXT_DARK)
            d.text((bx1 + 62, by1 + 36), f"出勤 {bcnt} 次", font=fonts.get(13, bold=True), fill=TEXT_RED)

    # ----- 右栏下：破军竞速榜 -----
    py = y + bw_card_h + 12
    pj_h = mid_box_h - bw_card_h - 12
    d.rounded_rectangle([(rx1, py), (rx2, py + pj_h)], radius=12, fill=BG_CARD, outline=BORDER_LIGHT, width=1)
    d.rounded_rectangle([(rx1 + 1, py + 1), (rx2 - 1, py + 36)], radius=11, fill=(244, 241, 234))
    d.rectangle([(rx1 + 1, py + 26), (rx2 - 1, py + 36)], fill=(244, 241, 234))
    d.line([(rx1 + 1, py + 36), (rx2 - 1, py + 36)], fill=BORDER_LIGHT, width=1)
    d.text((rx1 + 14, py + 9), "破军竞速榜", font=fonts.get(14, bold=True), fill=TEXT_DARK)
    d.text((rx2 - 14 - _tw("最快击杀用时", fonts.get(11)), py + 11), "最快击杀用时", font=fonts.get(11), fill=TEXT_MUTED)

    if not pojun_list:
        d.text((rx1 + 116, py + pj_h // 2 - 4), "本周期暂无破军竞速记录", font=fonts.get(13), fill=TEXT_MUTED)
    else:
        n_pj = len(pojun_list)
        sub_w = (right_w - 24 - (n_pj - 1) * 12) // n_pj
        for pi, pj in enumerate(pojun_list):
            px1 = rx1 + 12 + pi * (sub_w + 12)
            px2 = px1 + sub_w
            sts = int(pj.get("sessionTs") or 0)
            s_lbl = datetime.fromtimestamp(sts).strftime("%m/%d 破军场") if sts > 0 else f"破军第 {pi + 1} 场"
            d.text((px1 + 4, py + 44), s_lbl, font=fonts.get(12, bold=True), fill=TEXT_GOLD_DARK)
            d.line([(px1, py + 62), (px2, py + 62)], fill=(234, 229, 220), width=1)
            players = [pl for pl in (pj.get("players") or []) if isinstance(pl, dict)][:5]
            pry = py + 68
            for pl in players:
                rk = int(pl.get("rank") or 0)
                pn = str(pl.get("roleName") or "无名游侠")
                pt = _fmt_sec(pl.get("time"))
                is_me = bool(self_role_id and str(pl.get("roleId") or "") == self_role_id)
                if is_me:
                    d.rounded_rectangle([(px1, pry - 2), (px2, pry + 24)], radius=5, fill=SELF_BG)
                d.text((px1 + 4, pry + 2), f"{rk}.", font=fonts.get(12, bold=rk <= 3), fill=TEXT_GOLD_DARK if rk <= 3 else TEXT_MUTED)
                d.text((px1 + 24, pry + 2), _trunc(pn, fonts.get(12, bold=is_me), sub_w - 72), font=fonts.get(12, bold=is_me), fill=TEXT_GOLD_DARK if is_me else TEXT_DARK)
                d.text((px2 - 4 - _tw(pt, fonts.get(12, bold=True)), pry + 2), pt, font=fonts.get(12, bold=True), fill=GREEN_UP if rk == 1 else TEXT_SUB)
                pry += 30

    y += mid_box_h + sec_gap

    # ==================== 板块三：双 Boss 战力三榜（输出 / 治疗 / 承伤） ====================
    _draw_sec_title(d, x0, y, "侠境首领三榜（总输出 · 总治疗 · 总承伤）", "每人单场最高纪录")
    y += sec_title_h

    if not boss_list:
        d.rounded_rectangle([(x0, y), (x1, y + 88)], radius=12, fill=BG_CARD, outline=BORDER_LIGHT, width=1)
        empty_b = "本周期暂无百业侠境首领榜单记录"
        d.text(((CR_W - _tw(empty_b, fonts.get(14))) / 2, y + 34), empty_b, font=fonts.get(14), fill=TEXT_MUTED)
        y += 88
    else:
        for bi, boss in enumerate(boss_list):
            by1, by2 = y, y + boss_card_h
            d.rounded_rectangle([(x0, by1), (x1, by2)], radius=13, fill=BG_CARD, outline=BORDER_LIGHT, width=1)
            # Boss 标题头条
            d.rounded_rectangle([(x0 + 1, by1 + 1), (x1 - 1, by1 + 40)], radius=12, fill=(40, 44, 52))
            d.rectangle([(x0 + 1, by1 + 30), (x1 - 1, by1 + 40)], fill=(40, 44, 52))
            fb_name = str(boss.get("fbName") or f"首领 #{bi + 1}")
            d.text((x0 + 18, by1 + 10), f"BOSS · {fb_name}", font=fonts.get(16, bold=True), fill=TEXT_GOLD)
            d.text((x1 - 18 - _tw("TOP 5 战力榜", fonts.get(12)), by1 + 13), "TOP 5 战力榜", font=fonts.get(12), fill=(182, 186, 196))

            cur_u = boss.get("currentUser") if isinstance(boss.get("currentUser"), dict) else {}
            cols_spec = [
                ("总输出榜", boss.get("damageRank") or [], cur_u.get("damageRank"), cur_u.get("damageVal"), (184, 62, 54)),
                ("总治疗榜", boss.get("healRank") or [], cur_u.get("healRank"), cur_u.get("healVal"), (42, 138, 92)),
                ("总承伤榜", boss.get("injureRank") or [], cur_u.get("injureRank"), cur_u.get("injureVal"), TEXT_BLUE),
            ]
            col3_w = (CR_INNER_W - 24 - 20) // 3  # 每列约 262px
            for ci, (ctitle, clist, my_rk, my_val, accent_c) in enumerate(cols_spec):
                cx1 = x0 + 12 + ci * (col3_w + 10)
                cx2 = cx1 + col3_w
                cy_top = by1 + 48
                cy_bot = by2 - 10
                d.rounded_rectangle([(cx1, cy_top), (cx2, cy_bot)], radius=9, fill=BG_SUB, outline=(232, 227, 218), width=1)
                # 列小标题
                d.rounded_rectangle([(cx1 + 10, cy_top + 9), (cx1 + 14, cy_top + 23)], radius=2, fill=accent_c)
                d.text((cx1 + 20, cy_top + 7), ctitle, font=fonts.get(13, bold=True), fill=TEXT_DARK)
                d.line([(cx1 + 8, cy_top + 29), (cx2 - 8, cy_top + 29)], fill=(232, 227, 218), width=1)

                rows5 = [r for r in clist if isinstance(r, dict)][:5]
                ry = cy_top + 34
                if not rows5:
                    d.text((cx1 + 78, ry + 48), "暂无上榜记录", font=fonts.get(12), fill=TEXT_MUTED)
                else:
                    for ri, rec in enumerate(rows5, start=1):
                        rn = str(rec.get("roleName") or "无名游侠")
                        rv = _fmt_wan_val(rec.get("value"))
                        lp = _resolve_wuxue_short(rec.get("wuxueIds"))
                        is_me = bool(self_role_id and str(rec.get("roleId") or "") == self_role_id)
                        if is_me:
                            d.rounded_rectangle([(cx1 + 4, ry - 2), (cx2 - 4, ry + 24)], radius=5, fill=SELF_BG)
                        d.text((cx1 + 10, ry + 2), f"{ri}.", font=fonts.get(12, bold=ri <= 3), fill=accent_c if ri <= 3 else TEXT_MUTED)
                        name_txt = f"{rn}" + (f"·{lp}" if lp else "")
                        val_w = _tw(rv, fonts.get(12, bold=True))
                        d.text(
                            (cx1 + 28, ry + 2),
                            _trunc(name_txt, fonts.get(12, bold=is_me), int(col3_w - 42 - val_w)),
                            font=fonts.get(12, bold=is_me),
                            fill=TEXT_GOLD_DARK if is_me else TEXT_DARK,
                        )
                        d.text((cx2 - 10 - val_w, ry + 2), rv, font=fonts.get(12, bold=True), fill=accent_c if ri == 1 else TEXT_DARK)
                        ry += 28

                # 每列底部：我的成绩
                my_bar_y = cy_bot - 30
                d.line([(cx1 + 8, my_bar_y), (cx2 - 8, my_bar_y)], fill=(230, 224, 212), width=1)
                if my_rk and int(my_rk) > 0:
                    ml = f"我：第{int(my_rk)}名"
                    mv = _fmt_wan_val(my_val)
                    d.text((cx1 + 10, my_bar_y + 7), ml, font=fonts.get(12, bold=True), fill=TEXT_GOLD_DARK)
                    d.text((cx2 - 10 - _tw(mv, fonts.get(12, bold=True)), my_bar_y + 7), mv, font=fonts.get(12, bold=True), fill=TEXT_GOLD_DARK)
                else:
                    d.text((cx1 + 10, my_bar_y + 7), "我：暂未上榜", font=fonts.get(11), fill=TEXT_MUTED)

            y += boss_card_h + (boss_gap if bi < len(boss_list) - 1 else 0)

    # ==================== 页脚 ====================
    foot = (
        f"燕云小助手 · 百业周报（{period_label}） · "
        f"发送 /百业周报 本周 看实时榜  ·  发送 /百业周报 看上周完整榜"
    )
    ff = fonts.get(11)
    d.text(((CR_W - _tw(foot, ff)) / 2, total_h - 26), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path
