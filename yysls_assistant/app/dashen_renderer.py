from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import RENDERS_DIR, ensure_dirs
from app.game_configs import game_configs
from app.renderer import (
    BG_CARD,
    BG_INK,
    BG_INK_CARD,
    BG_PAPER,
    BORDER_LIGHT,
    CARD_W,
    INNER_W,
    PAD,
    RENDER_CACHE_VER,
    RENDER_SCALE,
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
    _tw,
    fonts,
)

# 流派系配色（用于流派标签徽章）
LIUPAI_COLORS: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "鸣金": ((252, 243, 224), (168, 114, 28)),
    "裂石": ((248, 236, 232), (164, 72, 54)),
    "牵丝": ((230, 244, 240), (42, 126, 110)),
    "破竹": ((236, 234, 248), (94, 74, 162)),
}

# 玩法标签配色
WANFA_BADGE_COLORS: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "百业侠境": ((176, 122, 34), (255, 251, 242)),
    "普通侠境": ((66, 108, 152), (255, 255, 255)),
    "试剑": ((54, 124, 112), (255, 255, 255)),
}


def _clip_text(text: str, font: Any, max_w: float) -> str:
    if _tw(text, font) <= max_w:
        return text
    ew = _tw("…", font)
    out = ""
    for ch in text:
        if _tw(out + ch, font) + ew > max_w:
            break
        out += ch
    return out + "…"


def _fmt_num_cn(val: float) -> str:
    """将伤害/治疗格式化为易读中文单位"""
    v = float(val or 0.0)
    if v >= 1e8:
        return f"{v / 1e8:.2f}亿"
    if v >= 1e4:
        return f"{v / 1e4:.1f}万"
    if v >= 1000:
        return f"{int(round(v)):,}"
    return str(int(round(v)))


def _fmt_dps(val: float) -> str:
    v = float(val or 0.0)
    if v >= 1e4:
        return f"{v / 1e4:.2f}万/s"
    return f"{int(round(v)):,}/s"


def _fmt_duration(sec: float) -> str:
    total = max(0, int(round(float(sec or 0.0))))
    m, s = divmod(total, 60)
    if m > 0:
        return f"{m}分{s:02d}秒"
    return f"{s}秒"


def _fmt_logtime_short(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) >= 16:
        return s[5:16]
    return s


def _text_center_xy(text: str, font: Any, cx: float, cy: float) -> tuple[float, float]:
    """根据字体真实墨迹 bbox，将文字几何中心精确对齐到 (cx, cy)"""
    bx0, by0, bx1, by1 = font.getbbox(text)
    tx = cx - (bx0 + bx1) / (2.0 * RENDER_SCALE)
    ty = cy - (by0 + by1) / (2.0 * RENDER_SCALE)
    return tx, ty


def _text_vcenter_y(text: str, font: Any, cy: float) -> float:
    """将文字垂直视觉中心精确对齐到 cy"""
    _, by0, _, by1 = font.getbbox(text)
    return cy - (by0 + by1) / (2.0 * RENDER_SCALE)


def _draw_pill(
    draw: Any,
    x: float,
    y: float,
    text: str,
    font: Any,
    bg_rgb: tuple[int, int, int],
    fg_rgb: tuple[int, int, int],
    pad_x: int = 8,
    height: int = 20,
    radius: int = 6,
    outline: tuple[int, int, int, int] | None = None,
) -> float:
    bx0, _, bx1, _ = font.getbbox(text)
    vis_w = (bx1 - bx0) / RENDER_SCALE
    w = vis_w + pad_x * 2
    draw.rounded_rectangle(
        [(x, y), (x + w, y + height)],
        radius=radius,
        fill=(*bg_rgb, 255),
        outline=outline,
        width=1 if outline is not None else 0,
    )
    tx, ty = _text_center_xy(text, font, x + w / 2.0, y + height / 2.0)
    draw.text((tx, ty), text, font=font, fill=fg_rgb)
    return w


def _resolve_liupai(wuxue_ids: list[Any], liupai_map: dict[str, Any], kongfu_map: dict[str, Any]) -> str:
    if not wuxue_ids:
        return "未知流派"
    ids = [str(x) for x in wuxue_ids]
    if len(ids) >= 2:
        for key in (f"{ids[0]}-{ids[1]}", f"{ids[1]}-{ids[0]}"):
            item = liupai_map.get(key)
            if isinstance(item, dict) and item.get("name"):
                return str(item["name"])
    names: list[str] = []
    for wid in ids:
        kf = kongfu_map.get(wid) or game_configs.get_kongfu(wid) or {}
        if kf.get("name"):
            names.append(str(kf["name"]))
    return "·".join(names[:2]) if names else "未知流派"


def _liupai_badge_style(lp_name: str) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    for prefix, style in LIUPAI_COLORS.items():
        if lp_name.startswith(prefix):
            return style
    return ((236, 234, 228), (92, 96, 104))


def _build_dmg_breakdown(member: dict[str, Any], is_healer_mode: bool) -> list[dict[str, Any]]:
    """构建本人伤害/治疗构成条目（保证各段占比合计 100%）"""
    if is_healer_mode:
        ht = member.get("healTypeStats") or {}
        total_h = float(member.get("heal") or 0.0)
        cri_h = max(0.0, float(ht.get("CRI_HEAL") or 0.0))
        ord_h = max(0.0, float(ht.get("ORD_DMG") or ht.get("ORD_HEAL") or 0.0))
        known = cri_h + ord_h
        base = max(total_h, known, 1.0)
        other = max(0.0, base - known)
        segs = [
            {"label": "会心治疗", "val": cri_h, "color": (52, 152, 126)},
            {"label": "普通治疗", "val": ord_h, "color": (120, 168, 184)},
        ]
        if other / base >= 0.005:
            segs.append({"label": "其他治疗", "val": other, "color": (166, 174, 182)})
        for s in segs:
            s["pct"] = s["val"] / base * 100.0
        return [s for s in segs if s["val"] > 0.5]

    dt = member.get("damageTypeStats") or {}
    total_d = float(member.get("damage") or 0.0)
    cri = max(0.0, float(dt.get("CRI_DMG") or 0.0))
    bash = max(0.0, float(dt.get("BASH_DMG") or 0.0))
    ord_d = max(0.0, float(dt.get("ORD_DMG") or 0.0))
    abr = max(0.0, float(dt.get("ABR_DMG") or 0.0))
    known = cri + bash + ord_d + abr
    base = max(total_d, known, 1.0)
    other = max(0.0, base - known)

    segs = [
        {"label": "会心", "val": cri, "color": (214, 152, 54)},
        {"label": "会意", "val": bash, "color": (196, 82, 74)},
        {"label": "普通", "val": ord_d, "color": (118, 138, 162)},
        {"label": "擦伤", "val": abr, "color": (176, 172, 164)},
    ]
    if other / base >= 0.005:
        segs.append({"label": "特殊/其他", "val": other, "color": (74, 136, 128)})
    for s in segs:
        s["pct"] = s["val"] / base * 100.0
    return [s for s in segs if s["pct"] >= 0.05]


def _prune_old_pve_renders(qq_id: int, keep_max: int = 8) -> None:
    """保留单用户最近 keep_max 张 PVE 战报缓存图，既保证切换常用场次秒出图，又防止磁盘无限增长"""
    try:
        files = sorted(
            RENDERS_DIR.glob(f"pve_{qq_id}_*.png"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[keep_max:]:
            try:
                old.unlink()
            except Exception:
                pass
    except Exception:
        pass


async def render_pve_battle_card(
    battle_record: dict[str, Any],
    battle_detail: dict[str, Any],
    recent_records: list[dict[str, Any]],
    list_meta: dict[str, Any],
    target_role_id: str,
    qq_id: int,
    fetched_at: float,
    *,
    liupai_map: dict[str, Any],
    kongfu_map: dict[str, Any],
    filter_label: str = "侠境",
    cmd_hint: str | None = None,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》单场侠境/试剑全队战报长图（单/双/多首领自适应整场合图）"""
    ensure_dirs()
    cmd_name = (cmd_hint or filter_label).strip()
    bid = str(battle_record.get("fbBattleId") or "latest")
    bid_hash = hashlib.md5(bid.encode("utf-8")).hexdigest()[:12]
    recent_sig = ",".join(str(r.get("fbBattleId") or "") for r in recent_records[:6])
    xj_cnt_sig = int(list_meta.get("xiajingPassCount") or 0)
    club_xj_sig = int(list_meta.get("clubXiajingPassCount") or 0)
    out_path = RENDERS_DIR / f"pve_{qq_id}_{filter_label}_{bid_hash}.png"
    # 基于内容指纹生成缓存键：即使列表接口 30 分钟后重新拉取，只要近期场次与计数未变，绝不重复生图
    cache_key = (
        f"{RENDER_CACHE_VER}|pve_v3|{qq_id}|{target_role_id}|{filter_label}|{cmd_name}|{bid_hash}|"
        f"{recent_sig}|{xj_cnt_sig}|{club_xj_sig}"
    )
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    await game_configs.ensure_fresh()

    boss_groups: list[dict[str, Any]] = battle_detail.get("bossGroups") or []
    fb_name = str(battle_record.get("fbName") or (boss_groups[0].get("fbName") if boss_groups else "秘境战报"))
    wanfa = str(battle_record.get("wanfa") or filter_label)
    logtime = str(battle_record.get("logtime") or "")
    total_cost = float(battle_record.get("costTime") or sum(float(g.get("costTime") or 0) for g in boss_groups))

    parsed_groups: list[dict[str, Any]] = []
    need_urls: set[str] = set()

    my_total_dmg = 0.0
    my_total_heal = 0.0
    my_total_inj = 0.0
    all_team_dmg = 0.0
    all_team_heal = 0.0
    my_name = "无名游侠"
    my_avatar_url = ""
    my_liupai = ""
    my_goose = 0.0

    for g_idx, g in enumerate(boss_groups):
        mems_raw = list(g.get("members") or [])
        mems_sorted = sorted(mems_raw, key=lambda x: float(x.get("dps") or 0.0), reverse=True)
        team_dmg = sum(float(m.get("damage") or 0.0) for m in mems_sorted) or 1.0
        team_heal = sum(float(m.get("heal") or 0.0) for m in mems_sorted)
        all_team_dmg += team_dmg
        all_team_heal += team_heal

        max_dps = max((float(m.get("dps") or 0.0) for m in mems_sorted), default=1.0) or 1.0
        top_healer_id = ""
        if team_heal > 0:
            th = max(mems_sorted, key=lambda x: float(x.get("heal") or 0.0))
            if float(th.get("heal") or 0.0) > 0:
                top_healer_id = str(th.get("roleId") or "")
        top_tank_id = ""
        if mems_sorted:
            tt = max(mems_sorted, key=lambda x: float(x.get("injure") or 0.0))
            if float(tt.get("injure") or 0.0) > 0:
                top_tank_id = str(tt.get("roleId") or "")

        me_obj: dict[str, Any] | None = None
        me_rank = 0
        parsed_mems: list[dict[str, Any]] = []
        for r_idx, m in enumerate(mems_sorted, start=1):
            rid = str(m.get("roleId") or "")
            is_me = rid == str(target_role_id)
            av_url = game_configs.get_avatar_url(m.get("avatarId"))
            if av_url:
                need_urls.add(av_url)
            lp = _resolve_liupai(m.get("wuxueIds") or [], liupai_map, kongfu_map)
            dmg = float(m.get("damage") or 0.0)
            heal = float(m.get("heal") or 0.0)
            inj = float(m.get("injure") or 0.0)
            dps = float(m.get("dps") or 0.0)
            goose = float(m.get("goose") or 0.0)

            pm = {
                "rank": r_idx,
                "role_id": rid,
                "name": str(m.get("roleName") or "未知游侠"),
                "avatar_url": av_url,
                "liupai": lp,
                "goose": goose,
                "dps": dps,
                "dps_ratio": min(1.0, dps / max_dps),
                "dmg": dmg,
                "dmg_share": dmg / team_dmg * 100.0,
                "heal": heal,
                "inj": inj,
                "is_me": is_me,
                "is_top_dps": r_idx == 1 and dps > 0,
                "is_top_heal": rid == top_healer_id and heal > 0,
                "is_top_tank": rid == top_tank_id and inj > 0,
                "raw": m,
            }
            parsed_mems.append(pm)
            if is_me:
                me_obj = pm
                me_rank = r_idx
                my_total_dmg += dmg
                my_total_heal += heal
                my_total_inj += inj
                my_name = pm["name"]
                my_avatar_url = av_url or my_avatar_url
                my_liupai = lp
                my_goose = goose

        if me_obj is None and parsed_mems:
            me_obj = parsed_mems[0]
            me_rank = 1

        is_healer = bool(
            me_obj
            and me_obj["heal"] > me_obj["dmg"] * 1.2
            and ((me_obj["raw"].get("skillStats") or {}).get("heal"))
        )
        raw_skills = ((me_obj["raw"].get("skillStats") or {}).get("heal" if is_healer else "damage") or []) if me_obj else []
        top_skills = sorted(raw_skills, key=lambda x: float(x.get("total") or 0.0), reverse=True)[:8]
        breakdown = _build_dmg_breakdown(me_obj["raw"], is_healer) if me_obj else []

        g_cost = float(g.get("costTime") or 0.0)
        parsed_groups.append(
            {
                "index": g_idx + 1,
                "boss_name": str(g.get("fbBossName") or f"首领 {g_idx + 1}"),
                "cost_time": g_cost,
                "team_dmg": team_dmg,
                "team_dps": team_dmg / max(1.0, g_cost),
                "members": parsed_mems,
                "me": me_obj,
                "me_rank": me_rank,
                "is_healer": is_healer,
                "skills": top_skills,
                "breakdown": breakdown,
            }
        )

    imgs = await _fetch_cached_images(need_urls)

    # ==================== 动态计算画布总高度 ====================
    header_h = 152
    group_gap = 16
    boss_heights: list[int] = []
    for pg in parsed_groups:
        n_sk = len(pg["skills"])
        skill_sec_h = (36 + n_sk * 27 + 10) if n_sk > 0 else 0
        breakdown_h = 56 if pg["breakdown"] else 0
        me_sec_h = 64 + breakdown_h + skill_sec_h
        team_sec_h = 34 + len(pg["members"]) * 42 + 12
        bh = 52 + me_sec_h + 12 + team_sec_h + 6
        boss_heights.append(bh)

    show_recent = recent_records[:6]
    recent_rows = (len(show_recent) + 1) // 2
    recent_h = (48 + recent_rows * 46 + 10) if show_recent else 0

    total_h = PAD + header_h + 14 + sum(boss_heights) + max(0, len(boss_heights) - 1) * group_gap
    if recent_h > 0:
        total_h += 14 + recent_h
    total_h += 42

    surface = _HiDPICanvas(CARD_W, total_h, (*BG_PAPER, 255))
    draw = surface.draw

    # ==================== 1. 顶部墨金整场总览卡 ====================
    y = PAD
    hx1, hy1, hx2, hy2 = PAD, y, CARD_W - PAD, y + header_h
    draw.rounded_rectangle([(hx1, hy1), (hx2, hy2)], radius=14, fill=(*BG_INK, 255))
    draw.rounded_rectangle([(hx1 + 16, hy1), (hx2 - 16, hy1 + 3)], radius=2, fill=(*TEXT_GOLD, 220))

    av_im = imgs.get(my_avatar_url)
    if av_im is not None:
        surface.paste_fit(av_im, (hx1 + 18, hy1 + 16), (56, 56), radius=10)
        draw.rounded_rectangle([(hx1 + 18, hy1 + 16), (hx1 + 74, hy1 + 72)], radius=10, outline=(214, 176, 102, 200), width=1.5)

    title_f = fonts.get(23, bold=True)
    title_cy = hy1 + 30
    draw.text((hx1 + 88, _text_vcenter_y(fb_name, title_f, title_cy)), fb_name, font=title_f, fill=TEXT_WHITE)
    title_w = _tw(fb_name, title_f)
    wf_bg, wf_fg = WANFA_BADGE_COLORS.get(wanfa, ((140, 110, 58), TEXT_WHITE))
    wf_x = hx1 + 88 + title_w + 12
    wf_w = _draw_pill(draw, wf_x, title_cy - 11, wanfa, fonts.get(12, bold=True), wf_bg, wf_fg, pad_x=9, height=22, radius=6)
    if len(parsed_groups) == 2:
        _draw_pill(draw, wf_x + wf_w + 6, title_cy - 11, "整场双Boss合图", fonts.get(11, bold=False), (58, 62, 72), (218, 206, 180), pad_x=8, height=22, radius=6)
    elif len(parsed_groups) >= 3:
        _draw_pill(draw, wf_x + wf_w + 6, title_cy - 11, f"共 {len(parsed_groups)} 场首领合图", fonts.get(11, bold=False), (58, 62, 72), (218, 206, 180), pad_x=8, height=22, radius=6)

    sub_parts = [my_name]
    if my_liupai:
        sub_parts.append(f"{my_liupai} · {my_goose:.3f}鹅")
    if logtime:
        sub_parts.append(_fmt_logtime_short(logtime))
    sub_parts.append(f"总耗时 {_fmt_duration(total_cost)}")
    sub_f = fonts.get(13, bold=False)
    sub_str = "  ·  ".join(sub_parts)
    draw.text((hx1 + 88, _text_vcenter_y(sub_str, sub_f, hy1 + 57)), sub_str, font=sub_f, fill=(186, 190, 198))

    xj_cnt = int(list_meta.get("xiajingPassCount") or 0)
    club_xj_cnt = int(list_meta.get("clubXiajingPassCount") or 0)
    badge_r = f"赛季通关：侠境 {xj_cnt} 次 · 百业 {club_xj_cnt} 次"
    bf_r = fonts.get(11, bold=True)
    bx0_r, _, bx1_r, _ = bf_r.getbbox(badge_r)
    bw_r = (bx1_r - bx0_r) / RENDER_SCALE + 22
    _draw_pill(
        draw,
        hx2 - 18 - bw_r,
        title_cy - 12,
        badge_r,
        bf_r,
        (50, 54, 62),
        TEXT_GOLD,
        pad_x=11,
        height=24,
        radius=12,
        outline=(212, 176, 102, 150),
    )

    sum_y1 = hy1 + 86
    sum_h = 52
    box_gap = 10
    box_w = (INNER_W - 36 - box_gap * 3) / 4.0
    my_overall_dps = my_total_dmg / max(1.0, total_cost)
    if my_total_heal >= 1000:
        heal_inj_lbl = "整场治疗 / 承伤"
        heal_inj_val = f"{_fmt_num_cn(my_total_heal)} / {_fmt_num_cn(my_total_inj)}"
    else:
        heal_inj_lbl = "整场总承伤"
        heal_inj_val = _fmt_num_cn(my_total_inj)
    if my_total_heal > my_total_dmg * 1.2 and all_team_heal > 0:
        share_lbl = "整场治疗占比"
        share_val = f"{my_total_heal / all_team_heal * 100.0:.1f}%"
    else:
        share_lbl = "整场团队伤害占比"
        share_val = f"{my_total_dmg / max(1.0, all_team_dmg) * 100.0:.1f}%"

    summary_cells = [
        ("整场综合秒伤", _fmt_dps(my_overall_dps), TEXT_GOLD),
        ("整场合计伤害", _fmt_num_cn(my_total_dmg), TEXT_WHITE),
        (heal_inj_lbl, heal_inj_val, (178, 214, 206)),
        (share_lbl, share_val, (124, 214, 152)),
    ]
    for idx, (lbl, val, col) in enumerate(summary_cells):
        bx1 = hx1 + 18 + idx * (box_w + box_gap)
        bx2 = bx1 + box_w
        draw.rounded_rectangle([(bx1, sum_y1), (bx2, sum_y1 + sum_h)], radius=9, fill=(*BG_INK_CARD, 255), outline=(66, 70, 78, 255), width=1)
        vf = fonts.get(17 if len(val) <= 10 else 14, bold=True)
        lf = fonts.get(11, bold=False)
        draw.text((bx1 + 12, _text_vcenter_y(lbl, lf, sum_y1 + 15)), lbl, font=lf, fill=(162, 166, 174))
        draw.text((bx1 + 12, _text_vcenter_y(val, vf, sum_y1 + 36)), val, font=vf, fill=col)

    y = hy2 + 14

    # ==================== 2. 逐 Boss 完整战报卡片 ====================
    is_two_distinct = len(parsed_groups) == 2 and parsed_groups[0]["boss_name"] != parsed_groups[1]["boss_name"]
    for pg, bh in zip(parsed_groups, boss_heights):
        cx1, cy1, cx2, cy2 = PAD, y, CARD_W - PAD, y + bh
        draw.rounded_rectangle([(cx1, cy1), (cx2, cy2)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)

        # ---- A. Boss 标题栏 ----
        draw.rounded_rectangle([(cx1, cy1), (cx2, cy1 + 48)], radius=14, fill=(248, 245, 238, 255))
        draw.rectangle([(cx1, cy1 + 34), (cx2, cy1 + 48)], fill=(248, 245, 238, 255))
        draw.line([(cx1, cy1 + 48), (cx2, cy1 + 48)], fill=(*BORDER_LIGHT, 255), width=1)
        accent_col = TEXT_GOLD_DARK if pg["index"] % 2 == 1 else (164, 72, 62)
        draw.rounded_rectangle([(cx1 + 16, cy1 + 13), (cx1 + 21, cy1 + 35)], radius=2, fill=(*accent_col, 255))

        idx_num = pg["index"]
        if len(parsed_groups) == 1:
            stage_prefix = "首领 · "
        elif is_two_distinct:
            stage_prefix = "上半场 · " if idx_num == 1 else "下半场 · "
        else:
            stage_prefix = f"第 {idx_num} 场 · "
        boss_title = f"{stage_prefix}{pg['boss_name']}"
        btf = fonts.get(19, bold=True)
        draw.text((cx1 + 30, _text_vcenter_y(boss_title, btf, cy1 + 24)), boss_title, font=btf, fill=TEXT_DARK)

        right_meta = f"耗时 {_fmt_duration(pg['cost_time'])}  |  全队总伤 {_fmt_num_cn(pg['team_dmg'])}  |  团队秒伤 {_fmt_dps(pg['team_dps'])}"
        rmf = fonts.get(12, bold=False)
        draw.text((cx2 - 18 - _tw(right_meta, rmf), _text_vcenter_y(right_meta, rmf, cy1 + 24)), right_meta, font=rmf, fill=TEXT_SUB)

        cur_y = cy1 + 58
        me = pg["me"]

        # ---- B. 本人战斗核心指标行 ----
        if me is not None:
            m_bg = (252, 249, 242)
            draw.rounded_rectangle([(cx1 + 16, cur_y), (cx2 - 16, cur_y + 54)], radius=10, fill=(*m_bg, 255), outline=(232, 218, 190, 255), width=1)
            role_tag = "本人治疗剖析" if pg["is_healer"] else "本人输出剖析"
            pill_w = _draw_pill(draw, cx1 + 26, cur_y + 15, role_tag, fonts.get(12, bold=True), (182, 134, 48), TEXT_WHITE, pad_x=10, height=24, radius=6)

            me_4th_lbl = "治疗 / 承伤" if me["heal"] >= 1000 else "本场承伤"
            me_4th_val = f"{_fmt_num_cn(me['heal'])} / {_fmt_num_cn(me['inj'])}" if me["heal"] >= 1000 else _fmt_num_cn(me["inj"])
            me_metrics = [
                ("秒伤 DPS", _fmt_dps(me["dps"]), TEXT_GOLD_DARK),
                ("总伤害 / 占比", f"{_fmt_num_cn(me['dmg'])} ({me['dmg_share']:.1f}%)", TEXT_DARK),
                ("队内排名", f"第 {pg['me_rank']} / {len(pg['members'])}", TEXT_RED if pg["me_rank"] == 1 else TEXT_DARK),
                (me_4th_lbl, me_4th_val, TEXT_SUB),
            ]
            mx_start = cx1 + 26 + pill_w + 22
            mw_each = (cx2 - 20 - mx_start) / len(me_metrics)
            mlf = fonts.get(11, bold=False)
            mvf = fonts.get(15, bold=True)
            for mi, (ml, mv, mc) in enumerate(me_metrics):
                mx = mx_start + mi * mw_each
                draw.text((mx, _text_vcenter_y(ml, mlf, cur_y + 16)), ml, font=mlf, fill=TEXT_MUTED)
                draw.text((mx, _text_vcenter_y(mv, mvf, cur_y + 37)), mv, font=mvf, fill=mc)
            cur_y += 64

        # ---- B2. 伤害 / 治疗构成堆叠进度条 ----
        breakdown = pg["breakdown"]
        if breakdown:
            sec_lbl = "治疗构成" if pg["is_healer"] else "伤害构成"
            slf = fonts.get(13, bold=True)
            bar_x1 = cx1 + 88
            bar_x2 = cx2 - 18
            bar_w = bar_x2 - bar_x1
            bar_y = cur_y + 4
            bar_h = 16
            draw.text((cx1 + 18, _text_vcenter_y(sec_lbl, slf, bar_y + bar_h / 2.0)), sec_lbl, font=slf, fill=TEXT_DARK)
            draw.rounded_rectangle([(bar_x1, bar_y), (bar_x2, bar_y + bar_h)], radius=8, fill=(234, 232, 226, 255))

            n_seg = len(breakdown)
            gap_px = 1.0
            avail_w = max(0.0, bar_w - gap_px * max(0, n_seg - 1))
            acc_x = bar_x1
            for bi, seg in enumerate(breakdown):
                if acc_x >= bar_x2:
                    break
                sw = max(2.0, avail_w * (max(0.0, float(seg["pct"])) / 100.0))
                nx = bar_x2 if bi == n_seg - 1 else min(bar_x2, acc_x + sw)
                if nx > acc_x:
                    draw.rounded_rectangle([(acc_x, bar_y), (nx, bar_y + bar_h)], radius=4, fill=(*seg["color"], 255))
                acc_x = nx + gap_px

            leg_x = cx1 + 18
            leg_cy = cur_y + 35
            lf = fonts.get(11, bold=False)
            for seg in breakdown:
                draw.rounded_rectangle([(leg_x, leg_cy - 5), (leg_x + 10, leg_cy + 5)], radius=3, fill=(*seg["color"], 255))
                ltxt = f"{seg['label']} {seg['pct']:.1f}% ({_fmt_num_cn(seg['val'])})"
                draw.text((leg_x + 14, _text_vcenter_y(ltxt, lf, leg_cy)), ltxt, font=lf, fill=TEXT_SUB)
                leg_x += 14 + _tw(ltxt, lf) + 16
            cur_y += 56

        # ---- B3. 本人技能明细表（Top 8） ----
        skills = pg["skills"]
        if skills:
            sk_title = "核心治疗技能明细（Top 8）" if pg["is_healer"] else "核心技能伤害明细（Top 8）"
            draw.text((cx1 + 18, cur_y), sk_title, font=fonts.get(13, bold=True), fill=TEXT_DARK)
            cur_y += 22

            sx1, sx2 = cx1 + 16, cx2 - 16
            draw.rounded_rectangle([(sx1, cur_y), (sx2, cur_y + 24)], radius=6, fill=(244, 241, 235, 255))
            hf = fonts.get(11, bold=True)
            h_cy = cur_y + 12
            draw.text((sx1 + 10, _text_vcenter_y("技能名称", hf, h_cy)), "技能名称", font=hf, fill=TEXT_SUB)
            draw.text((sx1 + 165, _text_vcenter_y("占比", hf, h_cy)), "占比", font=hf, fill=TEXT_SUB)
            tot_h_lbl = "总伤害" if not pg["is_healer"] else "总治疗"
            avg_h_lbl = "均伤" if not pg["is_healer"] else "均疗"
            draw.text((sx1 + 370, _text_vcenter_y(tot_h_lbl, hf, h_cy)), tot_h_lbl, font=hf, fill=TEXT_SUB)
            draw.text((sx1 + 472, _text_vcenter_y("次数", hf, h_cy)), "次数", font=hf, fill=TEXT_SUB)
            draw.text((sx1 + 540, _text_vcenter_y(avg_h_lbl, hf, h_cy)), avg_h_lbl, font=hf, fill=TEXT_SUB)
            draw.text((sx1 + 632, _text_vcenter_y("最高单跳", hf, h_cy)), "最高单跳", font=hf, fill=TEXT_SUB)
            cur_y += 24

            max_pct = max((float(sk.get("percent") or 0.0) for sk in skills), default=0.01) or 0.01
            for si, sk in enumerate(skills):
                ry = cur_y + si * 27
                rcy = ry + 13.5
                if si % 2 == 1:
                    draw.rectangle([(sx1, ry), (sx2, ry + 27)], fill=(250, 249, 246, 255))
                sf_n = fonts.get(12, bold=(si < 2))
                sname = _clip_text(str(sk.get("name") or "未知技能"), sf_n, 146)
                pct = float(sk.get("percent") or 0.0) * 100.0
                stotal = float(sk.get("total") or 0.0)
                scnt = int(sk.get("count") or 0)
                savg = float(sk.get("avg") or 0.0)
                smax = float(sk.get("max") or 0.0)

                draw.text((sx1 + 10, _text_vcenter_y(sname, sf_n, rcy)), sname, font=sf_n, fill=TEXT_DARK if si < 3 else TEXT_SUB)

                pb_x1 = sx1 + 165
                pb_w = 135
                draw.rounded_rectangle([(pb_x1, rcy - 3.5), (pb_x1 + pb_w, rcy + 3.5)], radius=3, fill=(234, 231, 224, 255))
                fill_w = max(3.0, pb_w * min(1.0, (float(sk.get("percent") or 0.0) / max_pct)))
                bar_col = (196, 134, 42) if si == 0 else ((56, 134, 122) if pg["is_healer"] else (122, 148, 174))
                draw.rounded_rectangle([(pb_x1, rcy - 3.5), (pb_x1 + fill_w, rcy + 3.5)], radius=3, fill=(*bar_col, 255))
                pf_s = fonts.get(12, bold=(si == 0))
                pct_s = f"{pct:.1f}%"
                draw.text((pb_x1 + pb_w + 8, _text_vcenter_y(pct_s, pf_s, rcy)), pct_s, font=pf_s, fill=TEXT_GOLD_DARK if si == 0 else TEXT_DARK)

                nf = fonts.get(12, bold=False)
                t_s, c_s, a_s, m_s = _fmt_num_cn(stotal), f"{scnt}次", _fmt_num_cn(savg), _fmt_num_cn(smax)
                draw.text((sx1 + 370, _text_vcenter_y(t_s, pf_s, rcy)), t_s, font=pf_s, fill=TEXT_DARK)
                draw.text((sx1 + 472, _text_vcenter_y(c_s, nf, rcy)), c_s, font=nf, fill=TEXT_SUB)
                draw.text((sx1 + 540, _text_vcenter_y(a_s, nf, rcy)), a_s, font=nf, fill=TEXT_SUB)
                draw.text((sx1 + 632, _text_vcenter_y(m_s, nf, rcy)), m_s, font=nf, fill=TEXT_GOLD_DARK if si == 0 else TEXT_SUB)

            cur_y += len(skills) * 27 + 12

        # ---- C. 全队数据榜（5/10人） ----
        draw.line([(cx1 + 16, cur_y), (cx2 - 16, cur_y)], fill=(*BORDER_LIGHT, 255), width=1)
        cur_y += 10
        tx1, tx2 = cx1 + 16, cx2 - 16
        draw.rounded_rectangle([(tx1, cur_y), (tx2, cur_y + 26)], radius=6, fill=(40, 43, 50, 255))
        thf = fonts.get(11, bold=True)
        th_cy = cur_y + 13
        draw.text((tx1 + 10, _text_vcenter_y("#", thf, th_cy)), "#", font=thf, fill=(210, 212, 218))
        team_h_s = f"全队战绩榜（{len(pg['members'])}人）"
        draw.text((tx1 + 36, _text_vcenter_y(team_h_s, thf, th_cy)), team_h_s, font=thf, fill=TEXT_GOLD)
        draw.text((tx1 + 258, _text_vcenter_y("鹅力", thf, th_cy)), "鹅力", font=thf, fill=(210, 212, 218))
        draw.text((tx1 + 322, _text_vcenter_y("秒伤 DPS", thf, th_cy)), "秒伤 DPS", font=thf, fill=TEXT_GOLD)
        draw.text((tx1 + 468, _text_vcenter_y("总伤 (占比)", thf, th_cy)), "总伤 (占比)", font=thf, fill=(210, 212, 218))
        draw.text((tx1 + 568, _text_vcenter_y("治疗", thf, th_cy)), "治疗", font=thf, fill=(210, 212, 218))
        draw.text((tx1 + 650, _text_vcenter_y("承伤", thf, th_cy)), "承伤", font=thf, fill=(210, 212, 218))
        cur_y += 28

        for mi, pm in enumerate(pg["members"]):
            ry = cur_y + mi * 42
            row_h = 40
            row_cy = ry + 20.5
            if pm["is_me"]:
                draw.rounded_rectangle([(tx1, ry + 1), (tx2, ry + row_h)], radius=7, fill=(252, 245, 228, 255), outline=(218, 178, 102, 220), width=1)
                draw.rounded_rectangle([(tx1, ry + 5), (tx1 + 4, ry + row_h - 4)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
            elif mi % 2 == 1:
                draw.rounded_rectangle([(tx1, ry + 1), (tx2, ry + row_h)], radius=6, fill=(249, 248, 245, 255))

            rk_col = TEXT_GOLD_DARK if pm["rank"] == 1 else ((136, 94, 48) if pm["rank"] <= 3 else TEXT_MUTED)
            rk_f = fonts.get(13, bold=(pm["rank"] <= 3))
            rk_s = f"{pm['rank']}"
            draw.text((tx1 + 10, _text_vcenter_y(rk_s, rk_f, row_cy)), rk_s, font=rk_f, fill=rk_col)

            im_m = imgs.get(pm["avatar_url"])
            if im_m is not None:
                surface.paste_fit(im_m, (tx1 + 32, ry + 6), (28, 28), radius=6)
            else:
                draw.rounded_rectangle([(tx1 + 32, ry + 6), (tx1 + 60, ry + 34)], radius=6, fill=(226, 222, 214, 255))

            name_f = fonts.get(12, bold=(pm["is_me"] or pm["rank"] == 1))
            badges: list[tuple[str, tuple[int, int, int]]] = []
            if pm["is_top_dps"]:
                badges.append(("输出#1", (192, 74, 62)))
            if pm["is_top_heal"]:
                badges.append(("治疗#1", (46, 134, 114)))
            if pm["is_top_tank"]:
                badges.append(("承伤#1", (74, 108, 152)))

            # 根据徽章数量动态预留名称宽度，确保与右侧鹅力列零重叠
            badge_f = fonts.get(9, bold=True)
            badges_total_w = 0.0
            for b_txt, _ in badges:
                bb0, _, bb1, _ = badge_f.getbbox(b_txt)
                badges_total_w += (bb1 - bb0) / RENDER_SCALE + 10 + 5
            max_nw = max(72.0, 184.0 - badges_total_w)
            nm_txt = _clip_text(pm["name"], name_f, max_nw)
            nm_cy = ry + 12
            draw.text((tx1 + 66, _text_vcenter_y(nm_txt, name_f, nm_cy)), nm_txt, font=name_f, fill=TEXT_DARK)
            badge_x = tx1 + 66 + _tw(nm_txt, name_f) + 6
            for b_txt, b_col in badges:
                bw = _draw_pill(draw, badge_x, nm_cy - 8, b_txt, badge_f, b_col, TEXT_WHITE, pad_x=5, height=16, radius=4)
                badge_x += bw + 4

            lp_bg, lp_fg = _liupai_badge_style(pm["liupai"])
            _draw_pill(draw, tx1 + 66, ry + 22, pm["liupai"], fonts.get(10, bold=False), lp_bg, lp_fg, pad_x=6, height=16, radius=4)

            gf = fonts.get(12, bold=False)
            gs = f"{pm['goose']:.2f}鹅"
            draw.text((tx1 + 258, _text_vcenter_y(gs, gf, row_cy)), gs, font=gf, fill=TEXT_SUB)

            dps_x = tx1 + 322
            dps_txt = _fmt_dps(pm["dps"])
            dps_f = fonts.get(12, bold=(pm["is_me"] or pm["rank"] == 1))
            draw.text((dps_x, _text_vcenter_y(dps_txt, dps_f, ry + 12)), dps_txt, font=dps_f, fill=TEXT_GOLD_DARK if pm["rank"] == 1 else TEXT_DARK)
            dbar_w = 128
            draw.rounded_rectangle([(dps_x, ry + 24), (dps_x + dbar_w, ry + 31)], radius=3, fill=(234, 231, 224, 255))
            if pm["dps_ratio"] > 0:
                df_w = max(5.0, dbar_w * pm["dps_ratio"])
                dbar_col = (196, 134, 42) if pm["is_me"] else ((188, 78, 66) if pm["rank"] == 1 else (106, 134, 162))
                draw.rounded_rectangle([(dps_x, ry + 24), (dps_x + df_w, ry + 31)], radius=3, fill=(*dbar_col, 255))

            dm_f = fonts.get(12, bold=False)
            dm_s = _fmt_num_cn(pm["dmg"])
            sh_f = fonts.get(10, bold=False)
            sh_s = f"占 {pm['dmg_share']:.1f}%"
            draw.text((tx1 + 468, _text_vcenter_y(dm_s, dm_f, ry + 13)), dm_s, font=dm_f, fill=TEXT_DARK)
            draw.text((tx1 + 468, _text_vcenter_y(sh_s, sh_f, ry + 29)), sh_s, font=sh_f, fill=TEXT_MUTED)

            h_txt = _fmt_num_cn(pm["heal"]) if pm["heal"] >= 1000 else "-"
            h_col = (42, 132, 108) if pm["heal"] >= 1e5 else TEXT_MUTED
            hf_m = fonts.get(12, bold=(pm["is_top_heal"]))
            draw.text((tx1 + 568, _text_vcenter_y(h_txt, hf_m, row_cy)), h_txt, font=hf_m, fill=h_col)

            inj_f = fonts.get(12 if pm["is_top_tank"] else 11, bold=pm["is_top_tank"])
            inj_col = (64, 98, 142) if pm["is_top_tank"] else TEXT_SUB
            inj_s = _fmt_num_cn(pm["inj"])
            draw.text((tx1 + 650, _text_vcenter_y(inj_s, inj_f, row_cy)), inj_s, font=inj_f, fill=inj_col)

        y = cy2 + group_gap

    # ==================== 3. 底部近期通关记录编号索引 ====================
    if show_recent:
        y -= (group_gap - 14)
        rx1, ry1, rx2, ry2 = PAD, y, CARD_W - PAD, y + recent_h
        draw.rounded_rectangle([(rx1, ry1), (rx2, ry2)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)
        draw.rounded_rectangle([(rx1 + 16, ry1 + 14), (rx1 + 20, ry1 + 30)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        recent_title = f"近期{filter_label}记录速查（发 /{cmd_name} 编号 切换查看）"
        rtf = fonts.get(14, bold=True)
        draw.text((rx1 + 28, _text_vcenter_y(recent_title, rtf, ry1 + 22)), recent_title, font=rtf, fill=TEXT_DARK)

        col_w = (INNER_W - 32 - 12) / 2.0
        cur_bid = str(battle_record.get("fbBattleId") or "")
        for idx, rec in enumerate(show_recent):
            r_row = idx // 2
            r_col = idx % 2
            bx1 = rx1 + 16 + r_col * (col_w + 12)
            by1 = ry1 + 42 + r_row * 46
            bx2 = bx1 + col_w
            by2 = by1 + 38
            is_cur = str(rec.get("fbBattleId") or "") == cur_bid
            draw.rounded_rectangle(
                [(bx1, by1), (bx2, by2)],
                radius=8,
                fill=(252, 246, 232, 255) if is_cur else (247, 246, 242, 255),
                outline=(212, 174, 98, 220) if is_cur else (*BORDER_LIGHT, 255),
                width=1,
            )
            num_bg = TEXT_GOLD_DARK if is_cur else (120, 124, 132)
            _draw_pill(draw, bx1 + 8, by1 + 9, f"#{idx + 1}", fonts.get(11, bold=True), num_bg, TEXT_WHITE, pad_x=6, height=20, radius=5)
            rwf = str(rec.get("wanfa") or "")
            rname = str(rec.get("fbName") or "")
            rf_t = fonts.get(12, bold=is_cur)
            rt_str = _clip_text(f"[{rwf}] {rname}", rf_t, col_w - 115)
            draw.text((bx1 + 42, _text_vcenter_y(rt_str, rf_t, by1 + 13)), rt_str, font=rf_t, fill=TEXT_DARK)
            rf_sub = fonts.get(10, bold=False)
            rsub_str = _fmt_logtime_short(str(rec.get("logtime") or ""))
            draw.text((bx1 + 42, _text_vcenter_y(rsub_str, rf_sub, by1 + 28)), rsub_str, font=rf_sub, fill=TEXT_MUTED)
            dur_s = _fmt_duration(float(rec.get("costTime") or 0))
            df = fonts.get(11, bold=True)
            draw.text((bx2 - 10 - _tw(dur_s, df), _text_vcenter_y(dur_s, df, by1 + 19)), dur_s, font=df, fill=TEXT_GOLD_DARK if is_cur else TEXT_SUB)
        y = ry2

    footer_txt = f"燕云十六声小助手 · PVE 秘境战报  |  数据来源：网易大神  |  生成于 {datetime.now().strftime('%m-%d %H:%M')}"
    ff = fonts.get(11, bold=False)
    draw.text(((CARD_W - _tw(footer_txt, ff)) / 2, _text_vcenter_y(footer_txt, ff, total_h - 20)), footer_txt, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    _prune_old_pve_renders(qq_id, keep_max=8)
    return out_path


async def render_pve_list_card(
    role_name: str,
    role_avatar: str,
    records: list[dict[str, Any]],
    list_meta: dict[str, Any],
    qq_id: int,
    fetched_at: float,
    *,
    filter_label: str = "PVE副本",
    cmd_hint: str | None = None,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》侠境/试剑通关记录总览列表长图"""
    ensure_dirs()
    cmd_name = (cmd_hint or filter_label).strip()
    show_recs = records[:20]
    sig = ",".join(str(r.get("fbBattleId") or "") for r in show_recs)
    xj_cnt_sig = int(list_meta.get("xiajingPassCount") or 0)
    club_xj_sig = int(list_meta.get("clubXiajingPassCount") or 0)
    out_path = RENDERS_DIR / f"pve_list_{qq_id}_{filter_label}.png"
    cache_key = f"{RENDER_CACHE_VER}|pve_list_v2|{qq_id}|{role_name}|{filter_label}|{cmd_name}|{sig}|{xj_cnt_sig}|{club_xj_sig}"
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    await game_configs.ensure_fresh()

    av_url = game_configs.get_avatar_url(role_avatar)
    imgs = await _fetch_cached_images({av_url} if av_url else set())

    header_h = 88
    row_h = 44
    list_h = 56 + max(1, len(show_recs)) * row_h + 14
    total_h = PAD + header_h + 14 + list_h + 40

    surface = _HiDPICanvas(CARD_W, total_h, (*BG_PAPER, 255))
    draw = surface.draw

    # 1. 顶栏
    hx1, hy1, hx2, hy2 = PAD, PAD, CARD_W - PAD, PAD + header_h
    draw.rounded_rectangle([(hx1, hy1), (hx2, hy2)], radius=14, fill=(*BG_INK, 255))
    draw.rounded_rectangle([(hx1 + 16, hy1), (hx2 - 16, hy1 + 3)], radius=2, fill=(*TEXT_GOLD, 220))
    av_im = imgs.get(av_url)
    if av_im is not None:
        surface.paste_fit(av_im, (hx1 + 18, hy1 + 16), (56, 56), radius=10)
    tf = fonts.get(21, bold=True)
    title = f"{role_name} · {filter_label}通关记录"
    draw.text((hx1 + 88, _text_vcenter_y(title, tf, hy1 + 32)), title, font=tf, fill=TEXT_WHITE)
    sf = fonts.get(12, bold=False)
    sub = f"共 {len(show_recs)} 场记录  ·  发送 /{cmd_name} 编号（如 /{cmd_name} 1）查看单场全队与技能明细"
    draw.text((hx1 + 88, _text_vcenter_y(sub, sf, hy1 + 58)), sub, font=sf, fill=(184, 188, 196))

    xj_cnt = int(list_meta.get("xiajingPassCount") or 0)
    club_xj_cnt = int(list_meta.get("clubXiajingPassCount") or 0)
    badge_r = f"赛季通关：侠境 {xj_cnt} 次 · 百业 {club_xj_cnt} 次"
    bf_r = fonts.get(11, bold=True)
    bx0_r, _, bx1_r, _ = bf_r.getbbox(badge_r)
    bw_r = (bx1_r - bx0_r) / RENDER_SCALE + 22
    _draw_pill(draw, hx2 - 18 - bw_r, hy1 + 20, badge_r, bf_r, (50, 54, 62), TEXT_GOLD, pad_x=11, height=24, radius=12, outline=(212, 176, 102, 150))

    # 2. 列表主卡
    ly1 = hy2 + 14
    lx1, lx2, ly2 = PAD, CARD_W - PAD, ly1 + list_h
    draw.rounded_rectangle([(lx1, ly1), (lx2, ly2)], radius=14, fill=(*BG_CARD, 255), outline=(*BORDER_LIGHT, 255), width=1)

    tx1, tx2 = lx1 + 16, lx2 - 16
    draw.rounded_rectangle([(tx1, ly1 + 14), (tx2, ly1 + 42)], radius=6, fill=(40, 43, 50, 255))
    thf = fonts.get(11, bold=True)
    th_cy = ly1 + 28
    draw.text((tx1 + 14, _text_vcenter_y("编号", thf, th_cy)), "编号", font=thf, fill=TEXT_GOLD)
    draw.text((tx1 + 76, _text_vcenter_y("玩法", thf, th_cy)), "玩法", font=thf, fill=(210, 212, 218))
    draw.text((tx1 + 186, _text_vcenter_y("副本名称", thf, th_cy)), "副本名称", font=thf, fill=TEXT_GOLD)
    draw.text((tx1 + 450, _text_vcenter_y("通关时间", thf, th_cy)), "通关时间", font=thf, fill=(210, 212, 218))
    draw.text((tx1 + 630, _text_vcenter_y("总耗时", thf, th_cy)), "总耗时", font=thf, fill=TEXT_GOLD)

    if not show_recs:
        ef = fonts.get(14, bold=False)
        et = f"近期暂无{filter_label}通关记录"
        draw.text(((CARD_W - _tw(et, ef)) / 2, _text_vcenter_y(et, ef, ly1 + 72)), et, font=ef, fill=TEXT_MUTED)
    else:
        for idx, rec in enumerate(show_recs):
            ry = ly1 + 48 + idx * row_h
            rcy = ry + row_h / 2.0
            if idx % 2 == 1:
                draw.rounded_rectangle([(tx1, ry + 2), (tx2, ry + row_h - 2)], radius=6, fill=(249, 248, 245, 255))

            num_bg = TEXT_GOLD_DARK if idx == 0 else (120, 124, 132)
            _draw_pill(draw, tx1 + 10, rcy - 10, f"#{idx + 1}", fonts.get(11, bold=True), num_bg, TEXT_WHITE, pad_x=7, height=20, radius=5)

            wf = str(rec.get("wanfa") or "秘境")
            w_bg, w_fg = WANFA_BADGE_COLORS.get(wf, ((110, 114, 124), TEXT_WHITE))
            _draw_pill(draw, tx1 + 76, rcy - 10, wf, fonts.get(11, bold=True), w_bg, w_fg, pad_x=8, height=20, radius=5)

            fb = str(rec.get("fbName") or "未知副本")
            fbf = fonts.get(14, bold=(idx == 0))
            draw.text((tx1 + 186, _text_vcenter_y(fb, fbf, rcy)), fb, font=fbf, fill=TEXT_DARK)

            lt = str(rec.get("logtime") or "")
            ltf = fonts.get(12, bold=False)
            draw.text((tx1 + 450, _text_vcenter_y(lt, ltf, rcy)), lt, font=ltf, fill=TEXT_SUB)

            dur = _fmt_duration(float(rec.get("costTime") or 0))
            df = fonts.get(13, bold=True)
            draw.text((tx1 + 630, _text_vcenter_y(dur, df, rcy)), dur, font=df, fill=TEXT_GOLD_DARK if idx == 0 else TEXT_DARK)

    footer_txt = f"燕云十六声小助手 · PVE 秘境战报列表  |  数据来源：网易大神  |  生成于 {datetime.now().strftime('%m-%d %H:%M')}"
    ff = fonts.get(11, bold=False)
    draw.text(((CARD_W - _tw(footer_txt, ff)) / 2, _text_vcenter_y(footer_txt, ff, total_h - 19)), footer_txt, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path
