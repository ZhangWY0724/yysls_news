from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from app.config import RENDERS_DIR, ensure_dirs
from app.game_configs import game_configs, resolve_liupai_label
from app.renderer import (
    BG_INK,
    BORDER_LIGHT,
    CARD_W,
    INNER_W,
    PAD,
    RENDER_CACHE_VER,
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

# 止戈趋势维度映射（已通过 Reqable 抓包确认）
ZHIGE_DIMENSIONS: dict[str, tuple[str, str]] = {
    "10": ("10", "近10场"),
    "近10场": ("10", "近10场"),
    "30": ("30", "近30场"),
    "近30场": ("30", "近30场"),
    "7d": ("7d", "近7天"),
    "7天": ("7d", "近7天"),
    "近7天": ("7d", "近7天"),
    "season": ("season", "赛季"),
    "赛季": ("season", "赛季"),
}

ZHIGE_MODES: dict[int, str] = {
    1001: "论剑·排位",
    1002: "争锋",
    1005: "群策",
    1003: "演武",
    1004: "天下争鸣",
}

ZHIGE_MODE_ALIASES: list[tuple[str, int]] = [
    ("天下争鸣", 1004),
    ("争鸣", 1004),
    ("论剑", 1001),
    ("争锋", 1002),
    ("群策", 1005),
    ("演武", 1003),
]


def resolve_zhige_mode(cmd: str, arg: str) -> tuple[int, str]:
    """根据指令名或参数识别止戈模式（支持论剑/争锋/群策/演武/天下争鸣，默认 1001 论剑）"""
    combined = f"{cmd or ''} {arg or ''}".strip()
    for alias, mid in ZHIGE_MODE_ALIASES:
        if alias in combined:
            return mid, ZHIGE_MODES[mid]
    return 1001, ZHIGE_MODES[1001]

# 燕云十六声止戈通用段位官方表（论剑/争锋/群策/演武/天下争鸣共用，9 大段各分 3 小段 + 无我）
GRADE_NAMES: dict[int, str] = {
    0: "未定级",
    1: "出鞘",
    2: "仗剑",
    3: "游刃",
    4: "开山",
    5: "断水",
    6: "斩风",
    7: "流云",
    8: "藏锋",
    9: "飞花",
    10: "无我",
    11: "无我",
}
SMALL_GRADE_NAMES: dict[int, str] = {1: "一段", 2: "二段", 3: "三段"}


def resolve_zhige_dimension(raw: str) -> tuple[str, str]:
    key = (raw or "").strip().lower()
    if key in ZHIGE_DIMENSIONS:
        return ZHIGE_DIMENSIONS[key]
    for alias, pair in ZHIGE_DIMENSIONS.items():
        if alias in key:
            return pair
    return "10", "近10场"


def _clip_text(text: str, font: Any, max_w: float) -> str:
    if _tw(text, font) <= max_w:
        return text
    ew = _tw("...", font)
    out = ""
    for ch in text:
        if _tw(out + ch, font) + ew > max_w:
            break
        out += ch
    return out + "..."


def _is_wuwo_grade(grade: Any, score: Any, wuwo_score: Any) -> bool:
    """实测未达无我时 wuwoScore 默认值也为 1000，因此需结合 score>=3000 或 grade>=10 判断"""
    try:
        g = int(grade or 0)
        sc = int(score or 0)
        ww = int(wuwo_score or 0)
    except Exception:
        return False
    return g >= 10 or sc >= 3000 or ww > 1000


def _format_grade(grade: Any, small_grade: Any, score: Any, wuwo_score: Any) -> tuple[str, bool]:
    if _is_wuwo_grade(grade, score, wuwo_score):
        return "无我", True
    try:
        g = int(grade or 0)
        sg = int(small_grade or 0)
    except Exception:
        return "--", False
    if g <= 0:
        return "--", False
    base = GRADE_NAMES.get(g, f"{g}段")
    if sg > 0:
        return f"{base}·{SMALL_GRADE_NAMES.get(sg, str(sg))}", False
    return base, False


def _format_win_rate(val: Any) -> str:
    try:
        f = float(val)
    except Exception:
        return "--"
    if f < 0:
        return "--"
    pct = f * 100.0 if f <= 1.0 else f
    return f"{pct:.1f}%"


def _fmt_wan(val: float) -> str:
    if val >= 10000:
        return f"{val / 10000.0:.1f}万"
    return f"{int(round(val)):,}"


def _fmt_ts_short(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 10 and "-" in s:
            return s[5:10]
        if not s.isdigit():
            return s[:10]
        val = int(s)
    try:
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts).strftime("%m-%d")
    except Exception:
        return ""


def _fmt_ts_datetime(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, str):
        s = val.strip()
        if not s.isdigit():
            return s[:16]
        val = int(s)
    try:
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    except Exception:
        return ""


def _draw_lotus_emblem(surface: _HiDPICanvas, cx: float, cy: float, r: float, is_wuwo: bool, has_data: bool) -> None:
    """绘制国风淡金莲花纹段位徽章底座"""
    draw = surface.draw
    petal_col = (238, 224, 188, 255) if has_data else (238, 232, 218, 255)
    ring_col = (212, 178, 110, 255) if is_wuwo else ((188, 162, 114, 255) if has_data else (216, 206, 184, 255))

    for deg in range(0, 360, 45):
        rad = math.radians(deg)
        px = cx + math.cos(rad) * (r * 0.52)
        py = cy + math.sin(rad) * (r * 0.52)
        pr = r * 0.42
        draw.ellipse([(px - pr, py - pr), (px + pr, py + pr)], fill=petal_col)

    inner_r = r * 0.76
    fill_core = (40, 42, 48, 255) if is_wuwo else ((250, 246, 236, 255) if has_data else (246, 243, 236, 255))
    draw.ellipse([(cx - inner_r - 4, cy - inner_r - 4), (cx + inner_r + 4, cy + inner_r + 4)], fill=(248, 242, 226, 255), outline=ring_col, width=2)
    draw.ellipse([(cx - inner_r, cy - inner_r), (cx + inner_r, cy + inner_r)], fill=fill_core, outline=ring_col, width=2)

    for dy in (-inner_r - 4, inner_r + 4):
        draw.polygon([(cx, cy + dy - 5), (cx + 5, cy + dy), (cx, cy + dy + 5), (cx - 5, cy + dy)], fill=(208, 168, 92, 255))


DASHEN_PVP_MODE_MAP: dict[int, int] = {
    1001: 1,  # 论剑
    1002: 3,  # 争锋
    1003: 2,  # 演武
    1004: 5,  # 天下争鸣
    1005: 6,  # 群策
}

DASHEN_PVP_MODE_ORDER: list[tuple[int, int, str, str]] = [
    (1001, 1, "论剑·排位", "/论剑"),
    (1002, 3, "争锋", "/争锋"),
    (1005, 6, "群策", "/群策"),
    (1003, 2, "演武", "/演武"),
    (1004, 5, "天下争鸣", "/天下争鸣"),
]


def _fmt_ds_pvp_period(start_ts: Any, end_ts: Any) -> str:
    try:
        s = int(start_ts or 0)
        e = int(end_ts or 0)
        if s > 0 and e > 0:
            return f"{datetime.fromtimestamp(s).strftime('%Y.%m.%d')} ~ {datetime.fromtimestamp(e).strftime('%Y.%m.%d')}"
    except Exception:
        pass
    return "当前赛季"


def _fmt_ds_pct_str(val: Any) -> str:
    try:
        if val is None or val == "":
            return "--"
        v = float(val)
        return f"{v:.1f}%"
    except Exception:
        return "--"


def _index_ds_pvp(pvp_items: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for it in pvp_items or []:
        if isinstance(it, dict) and it.get("type") is not None:
            try:
                out[int(it["type"])] = it
            except (TypeError, ValueError):
                pass
    return out


async def render_dashen_zhige_summary_card(
    role_data: dict[str, Any],
    pvp_items: list[dict[str, Any]],
    qq_id: int,
    fetched_at: float,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》网易大神止戈五模式汇总长图（/止戈）"""
    ensure_dirs()
    out_path = RENDERS_DIR / f"zhige_summary_{qq_id}.png"
    cache_key = f"{RENDER_CACHE_VER}|ds_zhige_summary_v1|{qq_id}|{fetched_at:.3f}" if fetched_at > 0 else ""
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    await game_configs.ensure_fresh()
    role_name = str(role_data.get("roleName") or "无名游侠")
    avatar_url = game_configs.get_avatar_url(role_data.get("roleAvatar"))
    imgs = await _fetch_cached_images({avatar_url} if avatar_url else set())

    by_type = _index_ds_pvp(pvp_items)

    mode_rows: list[dict[str, Any]] = []
    total_games = 0
    weighted_wins = 0.0
    active_modes = 0
    period_str = "当前赛季"

    for mid, ds_t, mname, cmd_hint in DASHEN_PVP_MODE_ORDER:
        item = by_type.get(ds_t) or {}
        gc = int(item.get("matchNum") or 0)
        has_d = gc > 0 or bool(item.get("highestLevel"))
        wr = float(item.get("totalWinRate") or 0.0) if has_d else 0.0
        rec_wr = float(item.get("recentWinRate") or 0.0) if has_d else 0.0
        hi_lv = str(item.get("highestLevel") or "未定级")
        is_wuwo = "无我" in hi_lv
        rec_list = item.get("recentList") if isinstance(item.get("recentList"), list) else []
        latest_sc = int((rec_list[0] or {}).get("score") or 0) if rec_list else 0
        latest_lv = str((rec_list[0] or {}).get("levelName") or hi_lv) if rec_list else hi_lv

        if item.get("startTime") and item.get("endTime"):
            period_str = _fmt_ds_pvp_period(item.get("startTime"), item.get("endTime"))

        if has_d:
            active_modes += 1
            total_games += gc
            weighted_wins += gc * (wr / 100.0)

        mode_rows.append(
            {
                "mid": mid,
                "name": mname,
                "cmd_hint": cmd_hint,
                "has_data": has_d,
                "games": gc,
                "win_rate": wr,
                "recent_wr": rec_wr,
                "highest_lv": hi_lv,
                "latest_lv": latest_lv,
                "latest_score": latest_sc,
                "is_wuwo": is_wuwo,
                "period": _fmt_ds_pvp_period(item.get("startTime"), item.get("endTime")) if has_d else "",
            }
        )

    overall_wr = (weighted_wins / total_games * 100.0) if total_games > 0 else 0.0

    paper_bg = (242, 239, 233)
    header_h = 86
    kpi_h = 86
    gap = 12
    cards_h = sum((126 if m["has_data"] else 54) for m in mode_rows) + gap * (len(mode_rows) - 1)
    total_h = PAD + header_h + 14 + kpi_h + 16 + 30 + cards_h + 48

    surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
    draw = surface.draw

    # 1. 顶部墨金栏
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    av_im = imgs.get(avatar_url)
    if av_im is not None:
        surface.paste_fit(av_im, (PAD + 16, y + 15), (56, 56), radius=10)
    draw.text((PAD + 86, y + 15), f"{role_name} · 止戈五模式汇总", font=fonts.get(23, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 86, y + 50), f"统计周期：{period_str}  ·  网易大神实时战绩", font=fonts.get(14, bold=False), fill=(185, 189, 198))

    # 2. 顶部 3 格总览 KPI
    y += header_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + kpi_h)], radius=14, fill=(255, 255, 255, 255), outline=(*BORDER_LIGHT, 255), width=1)
    top3 = [
        ("已参与模式", f"{active_modes} / 5", "止戈五大玩法"),
        ("赛季总场次", f"{total_games:,} 场", "五模式合计"),
        ("综合总胜率", f"{overall_wr:.1f}%" if total_games > 0 else "--", "按场次加权"),
    ]
    c3 = INNER_W // 3
    for i, (lbl, val, sub) in enumerate(top3):
        cx = PAD + i * c3 + c3 // 2
        if i > 0:
            draw.line([(PAD + i * c3, y + 16), (PAD + i * c3, y + kpi_h - 16)], fill=(234, 229, 220, 255), width=1)
        lf = fonts.get(13, bold=True)
        vf = fonts.get(23, bold=True)
        sf = fonts.get(12, bold=False)
        draw.text((cx - _tw(lbl, lf) / 2, y + 11), lbl, font=lf, fill=TEXT_SUB)
        draw.text((cx - _tw(val, vf) / 2, y + 32), val, font=vf, fill=TEXT_GOLD_DARK if i == 2 and total_games > 0 else TEXT_DARK)
        draw.text((cx - _tw(sub, sf) / 2, y + 63), sub, font=sf, fill=TEXT_MUTED)

    # 3. 五模式卡片区
    y += kpi_h + 16
    draw.rounded_rectangle([(PAD, y + 3), (PAD + 4, y + 21)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((PAD + 12, y), "各模式赛季表现", font=fonts.get(18, bold=True), fill=TEXT_DARK)
    y += 30

    for m in mode_rows:
        cx1, cy1 = PAD, y
        cx2 = CARD_W - PAD
        if m["has_data"]:
            ch = 126
            draw.rounded_rectangle([(cx1, cy1), (cx2, cy1 + ch)], radius=13, fill=(255, 255, 255, 255), outline=(*BORDER_LIGHT, 255), width=1)
            _draw_lotus_emblem(surface, cx1 + 44, cy1 + 63, 28, m["is_wuwo"], True)

            draw.text((cx1 + 88, cy1 + 16), m["name"], font=fonts.get(18, bold=True), fill=TEXT_DARK)
            g_col = TEXT_GOLD_DARK if m["is_wuwo"] else TEXT_DARK
            draw.text((cx1 + 88, cy1 + 44), f"最高段位：{m['highest_lv']}", font=fonts.get(20, bold=True), fill=g_col)
            sub_s = f"最近段位：{m['latest_lv']}" + (f" ({m['latest_score']}分)" if m["latest_score"] > 0 else "")
            draw.text((cx1 + 88, cy1 + 78), sub_s, font=fonts.get(13, bold=False), fill=TEXT_SUB)
            if m["period"]:
                draw.text((cx1 + 88, cy1 + 98), f"赛季：{m['period']}", font=fonts.get(12, bold=False), fill=TEXT_MUTED)

            # 右侧 3 列数值（场次 / 总胜率 / 近期胜率）
            metrics = [
                ("总场次", f"{m['games']}场", TEXT_DARK),
                ("总胜率", f"{m['win_rate']:.1f}%", (42, 138, 86) if m["win_rate"] >= 55 else TEXT_DARK),
                ("近期胜率", f"{m['recent_wr']:.1f}%", TEXT_GOLD_DARK if m["recent_wr"] >= 60 else TEXT_SUB),
            ]
            mx_end = cx2 - 20
            mw = 96
            for mi, (ml, mv, mc) in enumerate(reversed(metrics)):
                mx_c = mx_end - mi * mw - mw // 2
                draw.text((mx_c - _tw(ml, fonts.get(12)) / 2, cy1 + 32), ml, font=fonts.get(12), fill=TEXT_MUTED)
                draw.text((mx_c - _tw(mv, fonts.get(20, bold=True)) / 2, cy1 + 54), mv, font=fonts.get(20, bold=True), fill=mc)

            hint_f = fonts.get(12)
            draw.text((cx2 - 18 - _tw(f"发 {m['cmd_hint']} 看走势", hint_f), cy1 + 14), f"发 {m['cmd_hint']} 看走势", font=hint_f, fill=TEXT_MUTED)
            y += ch + gap
        else:
            ch = 54
            draw.rounded_rectangle([(cx1, cy1), (cx2, cy1 + ch)], radius=11, fill=(248, 246, 242, 255), outline=(232, 228, 220, 255), width=1)
            draw.rounded_rectangle([(cx1 + 16, cy1 + 18), (cx1 + 20, cy1 + 36)], radius=2, fill=(196, 192, 184, 255))
            draw.text((cx1 + 28, cy1 + 16), m["name"], font=fonts.get(16, bold=True), fill=TEXT_SUB)
            draw.text((cx1 + 132, cy1 + 18), "本赛季暂未参与对局", font=fonts.get(14, bold=False), fill=TEXT_MUTED)
            draw.text((cx2 - 18 - _tw(m["cmd_hint"], fonts.get(12)), cy1 + 19), m["cmd_hint"], font=fonts.get(12), fill=(176, 172, 164))
            y += ch + gap

    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 止戈五模式汇总（网易大神） · 同步于 {ts_str}"
    ff = fonts.get(13)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 32), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path


async def render_dashen_zhige_card(
    role_data: dict[str, Any],
    pvp_items: list[dict[str, Any]],
    qq_id: int,
    fetched_at: float,
    *,
    game_mode: int = 1001,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》网易大神单模式止戈战绩长图（段位 / 每日上分曲线 / 近 10 场明细）"""
    ensure_dirs()
    out_path = RENDERS_DIR / f"zhige_ds_{qq_id}_{game_mode}.png"
    cache_key = f"{RENDER_CACHE_VER}|ds_zhige_v1|{qq_id}|{game_mode}|{fetched_at:.3f}" if fetched_at > 0 else ""
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    await game_configs.ensure_fresh()
    role_name = str(role_data.get("roleName") or "无名游侠")
    avatar_url = game_configs.get_avatar_url(role_data.get("roleAvatar"))
    imgs = await _fetch_cached_images({avatar_url} if avatar_url else set())

    by_type = _index_ds_pvp(pvp_items)
    ds_type = DASHEN_PVP_MODE_MAP.get(game_mode, 1)
    item = by_type.get(ds_type) or {}
    mode_name = ZHIGE_MODES.get(game_mode, "论剑·排位")

    match_num = int(item.get("matchNum") or 0)
    has_data = match_num > 0 or bool(item.get("highestLevel"))
    hi_lv = str(item.get("highestLevel") or "未定级")
    is_wuwo = "无我" in hi_lv
    total_wr = _fmt_ds_pct_str(item.get("totalWinRate")) if has_data else "--"
    recent_wr = _fmt_ds_pct_str(item.get("recentWinRate")) if has_data else "--"
    period_str = _fmt_ds_pvp_period(item.get("startTime"), item.get("endTime"))

    recent_list = [r for r in (item.get("recentList") or []) if isinstance(r, dict)][:10]
    day_points: list[tuple[str, int]] = []
    for dp in item.get("dayCountList") or []:
        if isinstance(dp, dict) and int(dp.get("maxScore") or 0) > 0:
            day_points.append((str(dp.get("dt") or ""), int(dp.get("maxScore") or 0)))
    day_points = day_points[-20:]

    # 高度计算
    paper_bg = (242, 239, 233)
    header_h = 86
    overview_h = 152
    chart_h = 264 if len(day_points) >= 2 else 0
    rec_h = (52 + len(recent_list) * 42 + 12) if recent_list else 110
    total_h = (
        PAD
        + header_h
        + 14
        + overview_h
        + (14 + chart_h if chart_h else 0)
        + 14
        + rec_h
        + 46
    )

    surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
    draw = surface.draw

    # 1. 顶部墨金标题栏
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    av_im = imgs.get(avatar_url)
    if av_im is not None:
        surface.paste_fit(av_im, (PAD + 16, y + 15), (56, 56), radius=10)
    draw.text((PAD + 86, y + 15), f"{role_name} · 止戈 · {mode_name}", font=fonts.get(23, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 86, y + 50), f"赛季周期：{period_str}  ·  网易大神战绩", font=fonts.get(14), fill=(185, 189, 198))

    # 2. 段位与核心指标概览卡
    y += header_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + overview_h)], radius=14, fill=(255, 255, 255, 255), outline=(*BORDER_LIGHT, 255), width=1)
    _draw_lotus_emblem(surface, PAD + 66, y + 76, 42, is_wuwo, has_data)

    draw.text((PAD + 126, y + 24), f"{mode_name} · 赛季最高段位", font=fonts.get(14), fill=TEXT_SUB)
    draw.text((PAD + 126, y + 48), hi_lv, font=fonts.get(30, bold=True), fill=TEXT_GOLD_DARK if is_wuwo else TEXT_DARK)
    latest_info = ""
    if recent_list:
        r0 = recent_list[0]
        latest_info = f"最近对局：{r0.get('levelName') or hi_lv} · {int(r0.get('score') or 0)} 分"
    elif not has_data:
        latest_info = "本赛季暂未参与该模式对局"
    if latest_info:
        draw.text((PAD + 126, y + 96), latest_info, font=fonts.get(14), fill=TEXT_MUTED)

    # 右侧 3 项指标卡
    kpi_items = [
        ("赛季场次", f"{match_num}场" if has_data else "--", TEXT_DARK),
        ("赛季总胜率", total_wr, (42, 138, 86) if has_data and float(item.get("totalWinRate") or 0) >= 55 else TEXT_DARK),
        ("近期胜率", recent_wr, TEXT_GOLD_DARK if has_data else TEXT_MUTED),
    ]
    kx_start = CARD_W - PAD - 330
    kw = 104
    for idx, (kl, kv, kc) in enumerate(kpi_items):
        kx = kx_start + idx * (kw + 8)
        draw.rounded_rectangle([(kx, y + 28), (kx + kw, y + 122)], radius=10, fill=(248, 246, 241, 255), outline=(232, 227, 218, 255), width=1)
        draw.text((kx + (kw - _tw(kl, fonts.get(12, bold=True))) / 2, y + 42), kl, font=fonts.get(12, bold=True), fill=TEXT_SUB)
        draw.text((kx + (kw - _tw(kv, fonts.get(20, bold=True))) / 2, y + 72), kv, font=fonts.get(20, bold=True), fill=kc)

    # 3. 每日最高分上分曲线（dayCountList）
    if chart_h > 0:
        y += overview_h + 14
        draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + chart_h)], radius=14, fill=(255, 255, 255, 255), outline=(*BORDER_LIGHT, 255), width=1)
        draw.rounded_rectangle([(PAD + 16, y + 17), (PAD + 20, y + 35)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((PAD + 28, y + 14), f"每日最高分走势（近 {len(day_points)} 个有对局日）", font=fonts.get(18, bold=True), fill=TEXT_DARK)

        px1, px2 = PAD + 74, CARD_W - PAD - 30
        py1, py2 = y + 62, y + chart_h - 38
        vals = [p[1] for p in day_points]
        vmin, vmax = min(vals), max(vals)
        pad_v = max(20, int((vmax - vmin) * 0.25))
        ylow, yhigh = max(0, vmin - pad_v), vmax + pad_v

        yf = fonts.get(12)
        for gi in range(5):
            frac = gi / 4.0
            gy = py2 - frac * (py2 - py1)
            gv = int(round(ylow + frac * (yhigh - ylow)))
            draw.line([(px1, gy), (px2, gy)], fill=(238, 234, 226, 255), width=1)
            draw.text((px1 - _tw(str(gv), yf) - 10, gy - 7), str(gv), font=yf, fill=TEXT_MUTED)

        n = len(day_points)
        coords = []
        for idx, (_, sc) in enumerate(day_points):
            cx = px1 + (idx / max(1, n - 1)) * (px2 - px1)
            cy = py2 - ((sc - ylow) / max(1, yhigh - ylow)) * (py2 - py1)
            coords.append((cx, cy))

        for i in range(len(coords) - 1):
            draw.line([coords[i], coords[i + 1]], fill=(186, 134, 42, 255), width=3)

        step = max(1, (n - 1) // 6)
        xf = fonts.get(11)
        vf = fonts.get(11, bold=True)
        last_vx = -9999.0
        for idx, ((dt_s, sc), (cx, cy)) in enumerate(zip(day_points, coords)):
            is_last = idx == n - 1
            r = 5 if is_last else 3
            draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], fill=(186, 134, 42, 255))
            draw.ellipse([(cx - 2, cy - 2), (cx + 2, cy + 2)], fill=(255, 255, 255, 255))
            if is_last or idx == 0 or (cx - last_vx >= 58 and (idx % step == 0)):
                sv = str(sc)
                vx = cx - _tw(sv, vf) / 2
                draw.text((vx, cy - 21), sv, font=vf, fill=TEXT_GOLD_DARK if is_last else TEXT_DARK)
                last_vx = vx
            if is_last or idx == 0 or idx % step == 0:
                if not is_last and (coords[-1][0] - cx < 42):
                    continue
                md = f"{dt_s[4:6]}-{dt_s[6:8]}" if len(dt_s) >= 8 else dt_s
                draw.text((cx - _tw(md, xf) / 2, py2 + 10), md, font=xf, fill=TEXT_DARK if is_last else TEXT_SUB)

        y += chart_h
    else:
        y += overview_h

    # 4. 近期对局记录（最多 10 场）
    y += 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + rec_h)], radius=14, fill=(255, 255, 255, 255), outline=(*BORDER_LIGHT, 255), width=1)
    draw.rounded_rectangle([(PAD + 16, y + 17), (PAD + 20, y + 35)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((PAD + 28, y + 14), f"近期对局明细（最近 {len(recent_list)} 场）", font=fonts.get(18, bold=True), fill=TEXT_DARK)

    if not recent_list:
        empty_txt = "本赛季暂无对局记录，快去止戈一展身手吧！"
        ef = fonts.get(15)
        draw.text(((CARD_W - _tw(empty_txt, ef)) / 2, y + 60), empty_txt, font=ef, fill=TEXT_MUTED)
    else:
        ry = y + 50
        for idx, rec in enumerate(recent_list):
            if idx % 2 == 1:
                draw.rounded_rectangle([(PAD + 14, ry), (CARD_W - PAD - 14, ry + 38)], radius=7, fill=(248, 246, 241, 255))
            is_win = int(rec.get("isWin") or 0) == 1
            badge_bg = (232, 247, 238) if is_win else (252, 236, 235)
            badge_fg = (36, 138, 84) if is_win else TEXT_RED
            draw.rounded_rectangle([(PAD + 22, ry + 7), (PAD + 64, ry + 31)], radius=6, fill=badge_bg)
            draw.text((PAD + 33, ry + 10), "胜" if is_win else "负", font=fonts.get(13, bold=True), fill=badge_fg)

            ts_s = _fmt_ts_datetime(rec.get("logTime"))
            draw.text((PAD + 78, ry + 10), ts_s, font=fonts.get(13), fill=TEXT_SUB)

            lv_name = str(rec.get("levelName") or hi_lv)
            draw.text((PAD + 270, ry + 10), lv_name, font=fonts.get(14, bold=True), fill=TEXT_GOLD_DARK if "无我" in lv_name else TEXT_DARK)

            sc_val = int(rec.get("score") or 0)
            delta = rec.get("deltaScore")
            sc_txt = f"{sc_val} 分"
            draw.text((CARD_W - PAD - 150, ry + 10), sc_txt, font=fonts.get(14, bold=True), fill=TEXT_DARK)

            if delta is not None:
                try:
                    dv = int(delta)
                    ds = f"+{dv}" if dv > 0 else str(dv)
                    dc = (36, 138, 84) if dv > 0 else (TEXT_RED if dv < 0 else TEXT_MUTED)
                    df = fonts.get(14, bold=True)
                    draw.text((CARD_W - PAD - 26 - _tw(ds, df), ry + 10), ds, font=df, fill=dc)
                except Exception:
                    pass
            ry += 42

    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 止戈战绩（网易大神） · 同步于 {ts_str}"
    ff = fonts.get(13)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 30), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path
