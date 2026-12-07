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

# 燕云论剑大段位对照（实测 grade=8, smallGrade=1 对应 2152 分；score>=3000 进入无我）
GRADE_NAMES: dict[int, str] = {
    0: "未定级",
    1: "无名",
    2: "初试",
    3: "略懂",
    4: "登堂",
    5: "炉火",
    6: "出神",
    7: "宗师",
    8: "绝世",
    9: "化境",
    10: "无我",
    11: "无我",
}
SMALL_GRADE_NAMES: dict[int, str] = {1: "一阶", 2: "二阶", 3: "三阶", 4: "四阶", 5: "五阶"}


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


def _resolve_wuxue_pair(item: Any) -> dict[str, Any] | None:
    """将 ownWuxueTop1 / opponentWuxueTop3 里的 wuxueid1/wuxueid2 翻译成流派名、双武学名与图标 URL"""
    if not isinstance(item, dict):
        return None
    w1 = item.get("wuxueid1")
    w2 = item.get("wuxueid2")
    if not w1 and not w2:
        return None
    kf1 = game_configs.get_kongfu(w1) or {}
    kf2 = game_configs.get_kongfu(w2) or {}
    n1 = str(kf1.get("name") or (f"武学{w1}" if w1 else ""))
    n2 = str(kf2.get("name") or (f"武学{w2}" if w2 else ""))
    lp1 = str(kf1.get("liupai_name") or "")
    lp2 = str(kf2.get("liupai_name") or "")
    lp_label = resolve_liupai_label(lp1, lp2)
    pair_name = f"{n1} · {n2}" if (n1 and n2) else (n1 or n2)
    return {
        "pair_name": pair_name,
        "liupai": lp_label,
        "pic1": str(kf1.get("pic_url") or ""),
        "pic2": str(kf2.get("pic_url") or ""),
        "games": int(item.get("gameCount") or 0),
        "wins": int(item.get("winCount") or 0),
        "win_rate": float(item.get("winRate") or 0.0),
    }


def _extract_trend_points(trend_data: dict[str, Any] | None) -> list[dict[str, Any]]:
    raw_pts = (trend_data or {}).get("points") or []
    if not isinstance(raw_pts, list):
        return []
    out: list[dict[str, Any]] = []
    for p in raw_pts:
        if not isinstance(p, dict):
            continue
        sc = p.get("score")
        ww = int(p.get("wuwoScore") or 0)
        if sc is None:
            continue
        score_f = float(sc)
        is_ww = score_f >= 3000 or ww > 1000
        out.append(
            {
                "score": score_f,
                "wuwo_score": ww,
                "date": _fmt_ts_short(p.get("date")),
                "is_wuwo": is_ww,
            }
        )
    return out


def _analyze_records(records_list: list[dict[str, Any]]) -> dict[str, Any]:
    """从分页拉取的近期真实战绩中聚合深度 PVP 画像指标"""
    if not records_list:
        return {"count": 0}

    damages: list[float] = []
    dmg_rates: list[float] = []
    injures: list[float] = []
    heals: list[float] = []
    win_gains: list[int] = []
    lose_losses: list[int] = []
    max_streak = 0
    mvp_in_sample = 0

    # 按 4 个作战时段统计活跃与胜率
    slots: dict[str, dict[str, int]] = {
        "清晨 (06-12点)": {"games": 0, "wins": 0},
        "午后 (12-18点)": {"games": 0, "wins": 0},
        "晚间 (18-24点)": {"games": 0, "wins": 0},
        "深夜 (00-06点)": {"games": 0, "wins": 0},
    }

    parsed_rows: list[dict[str, Any]] = []
    for rec in records_list:
        if not isinstance(rec, dict):
            continue
        is_win = int(rec.get("win") or 0) == 1
        raw_change = abs(int(rec.get("scoreChange") or 0))
        signed_change = raw_change if is_win else -raw_change
        if is_win:
            if raw_change > 0:
                win_gains.append(raw_change)
        else:
            if raw_change > 0:
                lose_losses.append(raw_change)

        streak = int(rec.get("winningStreak") or 0)
        if streak > max_streak:
            max_streak = streak

        is_mvp = bool(rec.get("isMvp"))
        if is_mvp:
            mvp_in_sample += 1

        # 玩家本场战斗数据
        players = rec.get("players") or []
        p0 = players[0] if (isinstance(players, list) and players and isinstance(players[0], dict)) else {}
        dmg = float(p0.get("damage") or 0)
        dmg_r = float(p0.get("damageRate") or 0)
        inj = float(p0.get("injure") or 0)
        heal = float(p0.get("heal") or 0)
        if dmg > 0:
            damages.append(dmg)
        if dmg_r > 0:
            dmg_rates.append(dmg_r)
        if inj > 0:
            injures.append(inj)
        if heal > 0:
            heals.append(heal)

        ctime = rec.get("ctime")
        if ctime:
            try:
                ts = float(ctime) / (1000.0 if float(ctime) > 1e12 else 1.0)
                hr = datetime.fromtimestamp(ts).hour
                if 6 <= hr < 12:
                    sk = "清晨 (06-12点)"
                elif 12 <= hr < 18:
                    sk = "午后 (12-18点)"
                elif 18 <= hr < 24:
                    sk = "晚间 (18-24点)"
                else:
                    sk = "深夜 (00-06点)"
                slots[sk]["games"] += 1
                if is_win:
                    slots[sk]["wins"] += 1
            except Exception:
                pass

        grade_txt, _ = _format_grade(rec.get("grade"), rec.get("smallGrade"), rec.get("score"), rec.get("wuwoScore"))
        parsed_rows.append(
            {
                "is_win": is_win,
                "signed_change": signed_change,
                "score": int(rec.get("score") or 0),
                "grade_txt": grade_txt,
                "streak": streak,
                "is_mvp": is_mvp,
                "damage": dmg,
                "damage_rate": dmg_r,
                "injure": inj,
                "heal": heal,
                "time": _fmt_ts_datetime(ctime),
            }
        )

    avg_dmg = sum(damages) / len(damages) if damages else 0.0
    max_dmg = max(damages) if damages else 0.0
    avg_inj = sum(injures) / len(injures) if injures else 0.0
    avg_heal = sum(heals) / len(heals) if heals else 0.0
    dmg_inj_ratio = (avg_dmg / avg_inj) if avg_inj > 0 else 0.0
    avg_win_gain = sum(win_gains) / len(win_gains) if win_gains else 0.0
    avg_lose_loss = sum(lose_losses) / len(lose_losses) if lose_losses else 0.0

    # 最活跃时段 & 最高胜率时段（至少 3 场才评高胜时段）
    active_slot = max(slots.items(), key=lambda kv: kv[1]["games"])
    valid_wr_slots = [(k, v) for k, v in slots.items() if v["games"] >= 3]
    best_slot = max(valid_wr_slots, key=lambda kv: (kv[1]["wins"] / kv[1]["games"], kv[1]["games"])) if valid_wr_slots else active_slot

    return {
        "count": len(parsed_rows),
        "rows": parsed_rows,
        "avg_dmg": avg_dmg,
        "max_dmg": max_dmg,
        "avg_inj": avg_inj,
        "avg_heal": avg_heal,
        "dmg_inj_ratio": dmg_inj_ratio,
        "max_streak": max_streak,
        "mvp_in_sample": mvp_in_sample,
        "avg_win_gain": avg_win_gain,
        "avg_lose_loss": avg_lose_loss,
        "active_slot": active_slot,
        "best_slot": best_slot,
    }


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


async def render_zhige_card(
    role_data: dict[str, Any],
    season_info: dict[str, Any] | None,
    overview_data: dict[str, Any] | None,
    trend_data: dict[str, Any] | None,
    records_list: list[dict[str, Any]] | None,
    qq_id: int,
    fetched_at: float,
    *,
    game_mode: int = 1001,
    dimension: str = "10",
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》止戈论剑深度战绩分析长图"""
    ensure_dirs()
    dim_key, dim_label = resolve_zhige_dimension(dimension)
    season_id = int((season_info or {}).get("seasonId") or 0)
    out_path = RENDERS_DIR / f"zhige_{qq_id}_{game_mode}_{dim_key}.png"
    cache_key = f"{RENDER_CACHE_VER}|zhige_v2|{qq_id}|{season_id}|{game_mode}|{dim_key}|{fetched_at:.3f}" if fetched_at > 0 else ""
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    if not game_configs.is_ready():
        await game_configs.refresh_all()

    role_name = str(role_data.get("roleName") or "无名游侠")
    avatar_url = game_configs.get_avatar_url(role_data.get("roleAvatar"))

    ov = overview_data or {}
    has_data = bool(ov.get("hasData") or int(ov.get("gameCount") or 0) > 0)
    season_name = str((season_info or {}).get("name") or "当前赛季")
    mode_name = ZHIGE_MODES.get(game_mode, "论剑·排位")

    cur_grade_txt, cur_is_wuwo = _format_grade(
        ov.get("currentGrade"), ov.get("currentSmallGrade"), ov.get("currentScore"), ov.get("currentWuwoScore")
    )
    max_grade_txt, max_is_wuwo = _format_grade(
        ov.get("maxGrade"), ov.get("maxSmallGrade"), ov.get("maxScore"), ov.get("maxWuwoScore")
    )
    cur_score = int(ov.get("currentWuwoScore") if cur_is_wuwo else (ov.get("currentScore") or 0))
    game_count = int(ov.get("gameCount") or 0)
    win_rate = float(ov.get("winRate") or 0.0)
    latest10_wr = float(ov.get("latest10WinRate") or 0.0)
    win_rate_txt = _format_win_rate(win_rate) if has_data else "--"
    latest10_txt = _format_win_rate(latest10_wr) if has_data else "--"
    mvp_count = int(ov.get("mvpCount") or 0)
    mvp_rate_txt = f"{(mvp_count / game_count * 100.0):.1f}%" if game_count > 0 else "--"
    rank_val = ov.get("rank")
    rank_txt = f"第 {rank_val} 名" if rank_val not in (None, "", 0) else "--"

    # 解析本命流派与对手流派对阵 Top3
    own_wx = _resolve_wuxue_pair(ov.get("ownWuxueTop1"))
    opp_wx_list = [p for p in (_resolve_wuxue_pair(x) for x in (ov.get("opponentWuxueTop3") or [])) if p is not None]

    # 收集需要下载的头像与武学图标
    need_urls: set[str] = set()
    if avatar_url:
        need_urls.add(avatar_url)
    if own_wx:
        for u in (own_wx["pic1"], own_wx["pic2"]):
            if u:
                need_urls.add(u)
    for op in opp_wx_list:
        for u in (op["pic1"], op["pic2"]):
            if u:
                need_urls.add(u)
    imgs = await _fetch_cached_images(need_urls)

    points = _extract_trend_points(trend_data)
    analytics = _analyze_records(records_list or [])
    show_rows = (analytics.get("rows") or [])[:6]

    # 判断状态评语（手感诊断）
    if not has_data:
        mood_tag, mood_col = "待首战", TEXT_MUTED
    elif latest10_wr >= 0.7:
        mood_tag, mood_col = "手感火热", (46, 128, 84)
    elif latest10_wr >= win_rate + 0.05:
        mood_tag, mood_col = "状态回升", (46, 128, 84)
    elif latest10_wr <= 0.35:
        mood_tag, mood_col = "连败渡劫中", TEXT_RED
    else:
        mood_tag, mood_col = "稳健上分", TEXT_GOLD_DARK

    # 动态布局高度计算
    paper_bg = (242, 239, 233)
    header_h = 86
    overview_h = 224
    # 增强模块 1：流派对阵 & 天敌克制
    has_matchup = bool(own_wx or opp_wx_list)
    matchup_h = (64 + (62 if own_wx else 0) + len(opp_wx_list) * 56 + 14) if has_matchup else 0
    # 增强模块 2：深度战斗画像（场均伤害/承伤/连胜/分差/黄金时段）
    has_analytics = analytics.get("count", 0) > 0
    analytics_h = 196 if has_analytics else 0
    # 近期趋势折线
    trend_h = 248 if points else 156
    # 近期战绩明细
    rec_row_h = 56
    rec_gap = 8
    records_h = (70 + len(show_rows) * rec_row_h + max(0, len(show_rows) - 1) * rec_gap) if show_rows else 136

    total_h = PAD + header_h + 14 + overview_h + 14
    if has_matchup:
        total_h += matchup_h + 14
    if has_analytics:
        total_h += analytics_h + 14
    total_h += trend_h + 14 + records_h + 46

    surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
    draw = surface.draw

    # ==================== 1. 顶部墨金标题栏 ====================
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    av_im = imgs.get(avatar_url)
    if av_im is not None:
        surface.paste_fit(av_im, (PAD + 16, y + 15), (56, 56), radius=10)
    draw.text((PAD + 86, y + 15), f"{role_name} · 止戈论剑深度报告", font=fonts.get(23, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 86, y + 50), f"{season_name}  ·  {mode_name}", font=fonts.get(15, bold=False), fill=(185, 189, 198))

    pill_txt = f"全服 {rank_txt}" if rank_txt != "--" else f"状态：{mood_tag}"
    pf_top = fonts.get(15, bold=True)
    pw_top = int(_tw(pill_txt, pf_top)) + 24
    draw.rounded_rectangle(
        [(CARD_W - PAD - 16 - pw_top, y + 26), (CARD_W - PAD - 16, y + 60)],
        radius=17,
        fill=(54, 58, 66, 255),
        outline=(212, 178, 110, 175),
        width=1,
    )
    draw.text((CARD_W - PAD - 16 - pw_top + 12, y + 33), pill_txt, font=pf_top, fill=TEXT_GOLD)

    # ==================== 2. 论剑·排位 总览卡片 ====================
    y += header_h + 14
    ox1, oy1, ox2, oy2 = PAD, y, CARD_W - PAD, y + overview_h
    draw.rounded_rectangle([(ox1, oy1), (ox2, oy2)], radius=14, fill=(252, 250, 247, 255), outline=(*BORDER_LIGHT, 255), width=1)

    draw.rounded_rectangle([(ox1 + 18, oy1 + 18), (ox1 + 22, oy1 + 38)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((ox1 + 30, oy1 + 15), mode_name, font=fonts.get(20, bold=True), fill=TEXT_DARK)
    sf_r = fonts.get(14, bold=False)
    draw.text((ox2 - 20 - _tw(season_name, sf_r), oy1 + 19), season_name, font=sf_r, fill=TEXT_SUB)

    emblem_cx = ox1 + 122
    emblem_cy = oy1 + 114
    _draw_lotus_emblem(surface, emblem_cx, emblem_cy, 56, cur_is_wuwo, has_data)

    if has_data:
        gf = fonts.get(24 if len(cur_grade_txt) <= 2 else 17, bold=True)
        g_col = (242, 214, 152) if cur_is_wuwo else TEXT_DARK
        draw.text((emblem_cx - _tw(cur_grade_txt, gf) / 2, emblem_cy - 13), cur_grade_txt, font=gf, fill=g_col)

        sub_grade = f"无我 · {cur_score}" if cur_is_wuwo else f"当前 {cur_score} 分"
        sgf = fonts.get(15, bold=True)
        draw.text((emblem_cx - _tw(sub_grade, sgf) / 2, oy1 + 178), sub_grade, font=sgf, fill=TEXT_GOLD_DARK if cur_is_wuwo else TEXT_DARK)
    else:
        gf = fonts.get(18, bold=True)
        draw.text((emblem_cx - _tw("--", gf) / 2, emblem_cy - 12), "--", font=gf, fill=TEXT_MUTED)
        tip_u = "赛季首场比赛后更新"
        tf_u = fonts.get(13, bold=False)
        draw.text((emblem_cx - _tw(tip_u, tf_u) / 2, oy1 + 180), tip_u, font=tf_u, fill=TEXT_MUTED)

    stats_x1 = ox1 + 242
    stats_w = ox2 - 20 - stats_x1
    col3_w = stats_w / 3.0
    stat_cells = [
        ("最高段位", max_grade_txt if has_data else "--", max_is_wuwo),
        ("对局数", str(game_count) if has_data else "--", False),
        ("总胜率", win_rate_txt, has_data and win_rate >= 0.55),
        ("近10场胜率", latest10_txt, has_data and latest10_wr >= 0.60),
        ("MVP / 占比", f"{mvp_count} ({mvp_rate_txt})" if has_data else "--", False),
        ("当前状态", mood_tag, has_data),
    ]
    for idx, (lbl, val, hi) in enumerate(stat_cells):
        r, c = idx // 3, idx % 3
        cx = stats_x1 + c * col3_w + col3_w / 2.0
        cy = oy1 + 64 + r * 72
        vf = fonts.get(22 if len(val) <= 6 else 17, bold=True)
        v_col = mood_col if idx == 5 else (TEXT_GOLD_DARK if hi else TEXT_DARK)
        draw.text((cx - _tw(val, vf) / 2, cy), val, font=vf, fill=v_col)

        lf = fonts.get(13, bold=False)
        lw = int(_tw(lbl, lf)) + 18
        draw.rounded_rectangle([(cx - lw / 2, cy + 32), (cx + lw / 2, cy + 53)], radius=6, fill=(239, 232, 217, 255))
        draw.text((cx - _tw(lbl, lf) / 2, cy + 34), lbl, font=lf, fill=(104, 92, 74))

    y += overview_h + 14

    # ==================== 3. 增强模块：流派对阵 & 天敌克制 ====================
    if has_matchup:
        mx1, my1, mx2, my2 = PAD, y, CARD_W - PAD, y + matchup_h
        draw.rounded_rectangle([(mx1, my1), (mx2, my2)], radius=14, fill=(252, 250, 247, 255), outline=(*BORDER_LIGHT, 255), width=1)
        draw.rounded_rectangle([(mx1 + 18, my1 + 18), (mx1 + 22, my1 + 38)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((mx1 + 30, my1 + 15), "流派对阵与克制分析", font=fonts.get(20, bold=True), fill=TEXT_DARK)
        draw.text((mx2 - 20 - _tw("官方武学组合胜率统计", fonts.get(13, bold=False)), my1 + 20), "官方武学组合胜率统计", font=fonts.get(13, bold=False), fill=TEXT_MUTED)

        cy = my1 + 54
        if own_wx:
            draw.rounded_rectangle([(mx1 + 18, cy), (mx2 - 18, cy + 52)], radius=10, fill=(246, 241, 230, 255), outline=(224, 210, 180, 255), width=1)
            ix = mx1 + 28
            for pu in (own_wx["pic1"], own_wx["pic2"]):
                im = imgs.get(pu)
                if im is not None:
                    draw.rounded_rectangle([(ix, cy + 9), (ix + 34, cy + 43)], radius=7, fill=(44, 46, 52, 255), outline=(202, 176, 124, 255), width=1)
                    surface.paste_fit(im, (ix + 2, cy + 11), (30, 30), radius=5)
                    ix += 40
            lp_tag = f"本命流派 · {own_wx['liupai']}" if own_wx["liupai"] else "本命武学"
            draw.text((ix + 6, cy + 7), lp_tag, font=fonts.get(13, bold=True), fill=TEXT_GOLD_DARK)
            draw.text((ix + 6, cy + 27), own_wx["pair_name"], font=fonts.get(15, bold=True), fill=TEXT_DARK)

            right_s = f"{own_wx['games']}场 {own_wx['wins']}胜 · 胜率 {_format_win_rate(own_wx['win_rate'])}"
            rf = fonts.get(15, bold=True)
            draw.text((mx2 - 30 - _tw(right_s, rf), cy + 16), right_s, font=rf, fill=TEXT_GOLD_DARK)
            cy += 62

        # 找出胜率最低的作为“最大天敌”
        nemesis_idx = -1
        if opp_wx_list:
            min_wr = min(op["win_rate"] for op in opp_wx_list)
            if min_wr < 0.45:
                nemesis_idx = min(range(len(opp_wx_list)), key=lambda i: opp_wx_list[i]["win_rate"])

        for oi, op in enumerate(opp_wx_list):
            draw.rounded_rectangle([(mx1 + 18, cy), (mx2 - 18, cy + 48)], radius=10, fill=(249, 248, 245, 255), outline=(232, 228, 220, 255), width=1)
            ix = mx1 + 28
            for pu in (op["pic1"], op["pic2"]):
                im = imgs.get(pu)
                if im is not None:
                    draw.rounded_rectangle([(ix, cy + 8), (ix + 32, cy + 40)], radius=6, fill=(48, 50, 56, 255), outline=(188, 178, 160, 255), width=1)
                    surface.paste_fit(im, (ix + 2, cy + 10), (28, 28), radius=4)
                    ix += 38

            title_txt = f"vs {op['liupai']}" if op["liupai"] else "vs 热门对手"
            draw.text((ix + 6, cy + 6), title_txt, font=fonts.get(14, bold=True), fill=TEXT_DARK)
            draw.text((ix + 6, cy + 26), _clip_text(op["pair_name"], fonts.get(12, bold=False), 210), font=fonts.get(12, bold=False), fill=TEXT_SUB)

            # 克制标签
            if oi == nemesis_idx:
                tf_n = fonts.get(11, bold=True)
                tw_n = int(_tw("最大天敌", tf_n)) + 12
                nx = ix + 14 + int(_tw(title_txt, fonts.get(14, bold=True)))
                draw.rounded_rectangle([(nx, cy + 6), (nx + tw_n, cy + 23)], radius=5, fill=(252, 232, 232, 255), outline=(232, 168, 168, 255), width=1)
                draw.text((nx + 6, cy + 8), "最大天敌", font=tf_n, fill=TEXT_RED)
            elif op["win_rate"] >= 0.60:
                tf_n = fonts.get(11, bold=True)
                tw_n = int(_tw("优势对局", tf_n)) + 12
                nx = ix + 14 + int(_tw(title_txt, fonts.get(14, bold=True)))
                draw.rounded_rectangle([(nx, cy + 6), (nx + tw_n, cy + 23)], radius=5, fill=(230, 244, 234, 255), outline=(168, 212, 180, 255), width=1)
                draw.text((nx + 6, cy + 8), "优势对局", font=tf_n, fill=(46, 128, 84))

            # 右侧横向胜率条 + 数据
            bar_x1 = mx2 - 255
            bar_x2 = mx2 - 115
            bar_y = cy + 20
            draw.rounded_rectangle([(bar_x1, bar_y), (bar_x2, bar_y + 8)], radius=4, fill=(230, 226, 218, 255))
            wr_ratio = min(1.0, max(0.04, op["win_rate"]))
            bar_col = (46, 136, 88) if op["win_rate"] >= 0.55 else ((184, 142, 70) if op["win_rate"] >= 0.40 else (192, 72, 72))
            draw.rounded_rectangle([(bar_x1, bar_y), (bar_x1 + int((bar_x2 - bar_x1) * wr_ratio), bar_y + 8)], radius=4, fill=(*bar_col, 255))

            wr_s = _format_win_rate(op["win_rate"])
            cnt_s = f"{op['wins']}胜/{op['games']}场"
            draw.text((mx2 - 28 - _tw(wr_s, fonts.get(15, bold=True)), cy + 7), wr_s, font=fonts.get(15, bold=True), fill=bar_col)
            draw.text((mx2 - 28 - _tw(cnt_s, fonts.get(11, bold=False)), cy + 27), cnt_s, font=fonts.get(11, bold=False), fill=TEXT_MUTED)
            cy += 56

        y += matchup_h + 14

    # ==================== 4. 增强模块：深度实战画像 ====================
    if has_analytics:
        ax1, ay1, ax2, ay2 = PAD, y, CARD_W - PAD, y + analytics_h
        draw.rounded_rectangle([(ax1, ay1), (ax2, ay2)], radius=14, fill=(252, 250, 247, 255), outline=(*BORDER_LIGHT, 255), width=1)
        draw.rounded_rectangle([(ax1 + 18, ay1 + 18), (ax1 + 22, ay1 + 38)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((ax1 + 30, ay1 + 15), "实战战斗画像", font=fonts.get(20, bold=True), fill=TEXT_DARK)
        is_full_season = game_count > 0 and analytics["count"] >= game_count
        sample_tip = (
            f"基于全赛季 {analytics['count']} 场实战数据全量聚合"
            if is_full_season
            else f"基于近 {analytics['count']} 场实战数据聚合分析"
        )
        draw.text((ax2 - 20 - _tw(sample_tip, fonts.get(13, bold=False)), ay1 + 20), sample_tip, font=fonts.get(13, bold=False), fill=TEXT_MUTED)

        # 4 列核心战斗指标卡片
        box_gap = 10
        box_w = (INNER_W - 36 - box_gap * 3) // 4
        box_y = ay1 + 54
        box_h = 84
        gain_txt = f"+{analytics['avg_win_gain']:.1f} / -{analytics['avg_lose_loss']:.1f}" if (analytics["avg_win_gain"] or analytics["avg_lose_loss"]) else "--"
        mvp_sub = f"全赛季 {analytics['mvp_in_sample']}次MVP" if is_full_season else f"近{analytics['count']}场 {analytics['mvp_in_sample']}次MVP"
        cards4 = [
            ("场均输出", _fmt_wan(analytics["avg_dmg"]), f"峰值 {_fmt_wan(analytics['max_dmg'])}", TEXT_GOLD_DARK),
            ("场均承伤", _fmt_wan(analytics["avg_inj"]), f"伤承比 {analytics['dmg_inj_ratio']:.2f}", TEXT_DARK),
            ("最高连胜", f"{analytics['max_streak']} 连胜", mvp_sub, (46, 128, 84)),
            ("胜负均分差", gain_txt, "胜加分 / 负扣分", TEXT_DARK),
        ]
        for ci, (cl, cv, cs, ccol) in enumerate(cards4):
            bx = ax1 + 18 + ci * (box_w + box_gap)
            draw.rounded_rectangle([(bx, box_y), (bx + box_w, box_y + box_h)], radius=10, fill=(247, 244, 238, 255), outline=(232, 226, 216, 255), width=1)
            draw.text((bx + 12, box_y + 10), cl, font=fonts.get(12, bold=False), fill=TEXT_SUB)
            vf_c = fonts.get(20 if len(cv) <= 7 else 16, bold=True)
            draw.text((bx + 12, box_y + 31), cv, font=vf_c, fill=ccol)
            draw.text((bx + 12, box_y + 60), cs, font=fonts.get(11, bold=False), fill=TEXT_MUTED)

        # 底部黄金作战时段条
        act_name, act_d = analytics["active_slot"]
        best_name, best_d = analytics["best_slot"]
        best_wr = (best_d["wins"] / best_d["games"] * 100.0) if best_d["games"] > 0 else 0.0
        slot_y = ay1 + 150
        draw.rounded_rectangle([(ax1 + 18, slot_y), (ax2 - 18, slot_y + 34)], radius=8, fill=(246, 242, 234, 255))
        slot_txt = f"最常出战时段：{act_name}（{act_d['games']}场）    |    高胜率时段：{best_name}（胜率 {best_wr:.1f}%）"
        draw.text((ax1 + 30, slot_y + 8), slot_txt, font=fonts.get(13, bold=False), fill=(96, 86, 70))

        y += analytics_h + 14

    # ==================== 5. 近期趋势 折线面积图 ====================
    tx1, ty1, tx2, ty2 = PAD, y, CARD_W - PAD, y + trend_h
    draw.rounded_rectangle([(tx1, ty1), (tx2, ty2)], radius=14, fill=(252, 250, 247, 255), outline=(*BORDER_LIGHT, 255), width=1)

    draw.rounded_rectangle([(tx1 + 18, ty1 + 18), (tx1 + 22, ty1 + 38)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((tx1 + 30, ty1 + 15), "近期积分趋势", font=fonts.get(20, bold=True), fill=TEXT_DARK)

    df_tag = fonts.get(13, bold=True)
    dw_tag = int(_tw(dim_label, df_tag)) + 20
    draw.rounded_rectangle(
        [(tx2 - 20 - dw_tag, ty1 + 16), (tx2 - 20, ty1 + 39)],
        radius=11,
        fill=(244, 239, 228, 255),
        outline=(216, 202, 174, 255),
        width=1,
    )
    draw.text((tx2 - 20 - dw_tag + 10, ty1 + 19), dim_label, font=df_tag, fill=(138, 106, 48))

    if points:
        gx1, gy1, gx2, gy2 = tx1 + 36, ty1 + 80, tx2 - 36, ty2 - 42
        scores = [p["score"] for p in points]
        s_min, s_max = min(scores), max(scores)
        if s_max - s_min < 20:
            s_min -= 10
            s_max += 10
        span = s_max - s_min

        for frac in (0.0, 0.5, 1.0):
            ly = gy1 + (gy2 - gy1) * frac
            draw.line([(gx1, ly), (gx2, ly)], fill=(236, 232, 224, 255), width=1)

        coords: list[tuple[float, float]] = []
        n = len(points)
        for i, p in enumerate(points):
            px = gx1 + (gx2 - gx1) * (i / max(1, n - 1)) if n > 1 else (gx1 + gx2) / 2.0
            py = gy2 - (gy2 - gy1) * ((p["score"] - s_min) / span)
            coords.append((px, py))

        s = surface.s
        overlay = Image.new("RGBA", surface.image.size, (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        poly_pts = [(coords[0][0] * s, gy2 * s)] + [(x * s, yy * s) for x, yy in coords] + [(coords[-1][0] * s, gy2 * s)]
        od.polygon(poly_pts, fill=(214, 178, 108, 48))
        surface.image.alpha_composite(overlay)

        if len(coords) >= 2:
            draw.line(coords, fill=(184, 146, 78, 255), width=3)
        for idx, (px, py) in enumerate(coords):
            if n <= 16 or idx in (0, n - 1) or idx % max(1, n // 10) == 0:
                r_dot = 4.5 if idx in (0, n - 1) else 3.2
                draw.ellipse([(px - r_dot, py - r_dot), (px + r_dot, py + r_dot)], fill=(252, 250, 247, 255), outline=(176, 134, 58, 255), width=2)

        first_p, last_p = points[0], points[-1]
        nf = fonts.get(14, bold=True)
        df_axis = fonts.get(13, bold=False)

        f_val = f"无我·{first_p['wuwo_score']}" if first_p["is_wuwo"] else f"{int(first_p['score'])}分"
        draw.text((gx1, max(ty1 + 54, coords[0][1] - 24)), f_val, font=nf, fill=TEXT_SUB)
        if first_p["date"]:
            draw.text((gx1, gy2 + 10), first_p["date"], font=df_axis, fill=TEXT_MUTED)

        l_val = f"无我·{last_p['wuwo_score']}" if last_p["is_wuwo"] else f"{int(last_p['score'])}分"
        diff_sc = int(last_p["score"] - first_p["score"])
        diff_s = f"区间净变化 {'+' if diff_sc >= 0 else ''}{diff_sc}分"
        diff_f = fonts.get(13, bold=True)
        draw.text((tx2 - 20 - dw_tag - 14 - _tw(diff_s, diff_f), ty1 + 19), diff_s, font=diff_f, fill=(46, 128, 84) if diff_sc >= 0 else TEXT_RED)
        l_val_y = max(ty1 + 56, coords[-1][1] - 24)
        draw.text((gx2 - _tw(l_val, nf), l_val_y), l_val, font=nf, fill=TEXT_GOLD_DARK)
        if last_p["date"]:
            draw.text((gx2 - _tw(last_p["date"], df_axis), gy2 + 10), last_p["date"], font=df_axis, fill=TEXT_MUTED)
    else:
        ef = fonts.get(16, bold=False)
        et = "当前赛季暂未查询到对局趋势信息~"
        draw.text(((CARD_W - _tw(et, ef)) / 2, ty1 + 84), et, font=ef, fill=TEXT_MUTED)

    # ==================== 6. 近期战绩明细 ====================
    y += trend_h + 14
    rx1, ry1, rx2, ry2 = PAD, y, CARD_W - PAD, y + records_h
    draw.rounded_rectangle([(rx1, ry1), (rx2, ry2)], radius=14, fill=(252, 250, 247, 255), outline=(*BORDER_LIGHT, 255), width=1)

    draw.rounded_rectangle([(rx1 + 18, ry1 + 18), (rx1 + 22, ry1 + 38)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((rx1 + 30, ry1 + 15), "近期战绩明细", font=fonts.get(20, bold=True), fill=TEXT_DARK)
    if show_rows:
        cnt_s = f"最近 {len(show_rows)} 场（共 {game_count} 场）"
        cf_r = fonts.get(13, bold=False)
        draw.text((rx2 - 20 - _tw(cnt_s, cf_r), ry1 + 20), cnt_s, font=cf_r, fill=TEXT_MUTED)

        cur_y = ry1 + 54
        for rec in show_rows:
            is_win = rec["is_win"]
            row_bg = (247, 249, 246, 255) if is_win else (251, 246, 246, 255)
            row_bd = (218, 230, 218, 255) if is_win else (238, 220, 220, 255)
            draw.rounded_rectangle([(rx1 + 18, cur_y), (rx2 - 18, cur_y + rec_row_h)], radius=10, fill=row_bg, outline=row_bd, width=1)

            tag_bg = (58, 132, 92, 255) if is_win else (188, 72, 72, 255)
            draw.rounded_rectangle([(rx1 + 30, cur_y + 12), (rx1 + 64, cur_y + 44)], radius=8, fill=tag_bg)
            wf_r = fonts.get(16, bold=True)
            wt = "胜" if is_win else "负"
            draw.text((rx1 + 47 - _tw(wt, wf_r) / 2, cur_y + 17), wt, font=wf_r, fill=TEXT_WHITE)

            # 第一行：段位 + 积分 + MVP / 连胜标签
            head_txt = f"{rec['grade_txt']} · {rec['score']}分"
            hf = fonts.get(15, bold=True)
            draw.text((rx1 + 78, cur_y + 9), head_txt, font=hf, fill=TEXT_DARK)
            bx = rx1 + 78 + int(_tw(head_txt, hf)) + 10
            if rec["is_mvp"]:
                mf = fonts.get(11, bold=True)
                mw = int(_tw("MVP", mf)) + 12
                draw.rounded_rectangle([(bx, cur_y + 10), (bx + mw, cur_y + 27)], radius=5, fill=(246, 234, 204, 255), outline=(212, 174, 98, 255), width=1)
                draw.text((bx + 6, cur_y + 12), "MVP", font=mf, fill=TEXT_GOLD_DARK)
                bx += mw + 6
            if rec["streak"] >= 2:
                sf_st = fonts.get(11, bold=True)
                st_s = f"{rec['streak']}连胜"
                sw = int(_tw(st_s, sf_st)) + 12
                draw.rounded_rectangle([(bx, cur_y + 10), (bx + sw, cur_y + 27)], radius=5, fill=(230, 244, 234, 255), outline=(168, 212, 180, 255), width=1)
                draw.text((bx + 6, cur_y + 12), st_s, font=sf_st, fill=(46, 128, 84))

            # 第二行：输出 / 承伤 / 治疗明细
            perf_parts = [f"输出 {_fmt_wan(rec['damage'])} ({rec['damage_rate']*100:.0f}%)", f"承伤 {_fmt_wan(rec['injure'])}"]
            if rec["heal"] > 0:
                perf_parts.append(f"治疗 {_fmt_wan(rec['heal'])}")
            draw.text((rx1 + 78, cur_y + 32), "  ·  ".join(perf_parts), font=fonts.get(12, bold=False), fill=TEXT_SUB)

            # 右侧积分变化 + 时间
            sc_ch = rec["signed_change"]
            d_str = f"+{sc_ch}" if sc_ch > 0 else str(sc_ch)
            df_d = fonts.get(18, bold=True)
            d_col = (46, 128, 84) if sc_ch >= 0 else TEXT_RED
            draw.text((rx2 - 32 - _tw(d_str, df_d), cur_y + 8), d_str, font=df_d, fill=d_col)
            if rec["time"]:
                tf_t = fonts.get(12, bold=False)
                draw.text((rx2 - 32 - _tw(rec["time"], tf_t), cur_y + 34), rec["time"], font=tf_t, fill=TEXT_MUTED)

            cur_y += rec_row_h + rec_gap
    else:
        ef = fonts.get(16, bold=False)
        et = "暂未查询到对局战绩记录~"
        draw.text(((CARD_W - _tw(et, ef)) / 2, ry1 + 72), et, font=ef, fill=TEXT_MUTED)

    # 页脚
    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 止戈{mode_name}深度报告 · 同步于 {ts_str}（支持 论剑/争锋/群策/演武/天下争鸣 · 10/30/7天/赛季）"
    ff = fonts.get(13, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 32), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path
