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
    """从全赛季战绩中深度挖掘实战战斗画像、胜负归因、心态韧性与单日战神指标"""
    if not records_list:
        return {"count": 0}

    # 按时间正序做连胜/连败/反弹/单日等序列分析
    recs_asc = sorted(
        [r for r in records_list if isinstance(r, dict)],
        key=lambda x: float(x.get("ctime") or 0),
    )
    if not recs_asc:
        return {"count": 0}

    damages: list[float] = []
    injures: list[float] = []
    win_dmgs: list[float] = []
    lose_dmgs: list[float] = []
    win_injs: list[float] = []
    lose_injs: list[float] = []
    win_gains: list[int] = []
    lose_losses: list[int] = []

    max_win_streak = cur_w = 0
    max_lose_streak = cur_l = 0
    prev_l = 0
    rebound_games = 0
    rebound_wins = 0
    zero_inj_wins = 0
    carry_losses = 0
    mvp_in_sample = 0

    slots: dict[str, dict[str, int]] = {
        "清晨 06-12": {"games": 0, "wins": 0},
        "午后 12-18": {"games": 0, "wins": 0},
        "晚间 18-24": {"games": 0, "wins": 0},
        "深夜 00-06": {"games": 0, "wins": 0},
    }
    days: dict[str, dict[str, int]] = {}

    for rec in recs_asc:
        is_win = int(rec.get("win") or 0) == 1
        raw_change = abs(int(rec.get("scoreChange") or 0))
        if prev_l >= 2:
            rebound_games += 1
            if is_win:
                rebound_wins += 1

        if is_win:
            cur_w += 1
            cur_l = 0
            max_win_streak = max(max_win_streak, cur_w)
            if raw_change > 0:
                win_gains.append(raw_change)
        else:
            cur_l += 1
            cur_w = 0
            max_lose_streak = max(max_lose_streak, cur_l)
            if raw_change > 0:
                lose_losses.append(raw_change)
        prev_l = cur_l

        if bool(rec.get("isMvp")):
            mvp_in_sample += 1

        players = rec.get("players") or []
        p0 = players[0] if (isinstance(players, list) and players and isinstance(players[0], dict)) else {}
        dmg = float(p0.get("damage") or 0)
        dmg_r = float(p0.get("damageRate") or 0)
        inj = float(p0.get("injure") or 0)
        if dmg > 0:
            damages.append(dmg)
        if inj >= 0:
            injures.append(inj)

        if is_win:
            win_dmgs.append(dmg)
            win_injs.append(inj)
            if inj == 0 and dmg > 0:
                zero_inj_wins += 1
        else:
            lose_dmgs.append(dmg)
            lose_injs.append(inj)
            if dmg_r >= 0.52:
                carry_losses += 1

        ctime = rec.get("ctime")
        if ctime:
            try:
                ts = float(ctime) / (1000.0 if float(ctime) > 1e12 else 1.0)
                dt = datetime.fromtimestamp(ts)
                hr = dt.hour
                sk = "清晨 06-12" if 6 <= hr < 12 else ("午后 12-18" if 12 <= hr < 18 else ("晚间 18-24" if 18 <= hr < 24 else "深夜 00-06"))
                slots[sk]["games"] += 1
                if is_win:
                    slots[sk]["wins"] += 1
                dkey = dt.strftime("%m-%d")
                dent = days.setdefault(dkey, {"games": 0, "wins": 0, "net": 0})
                dent["games"] += 1
                if is_win:
                    dent["wins"] += 1
                dent["net"] += raw_change if is_win else -raw_change
            except Exception:
                pass

    # 倒序列表用于展示最近 6 场明细
    parsed_rows: list[dict[str, Any]] = []
    for rec in reversed(recs_asc):
        is_win = int(rec.get("win") or 0) == 1
        raw_change = abs(int(rec.get("scoreChange") or 0))
        players = rec.get("players") or []
        p0 = players[0] if (isinstance(players, list) and players and isinstance(players[0], dict)) else {}
        grade_txt, _ = _format_grade(rec.get("grade"), rec.get("smallGrade"), rec.get("score"), rec.get("wuwoScore"))
        parsed_rows.append(
            {
                "is_win": is_win,
                "signed_change": raw_change if is_win else -raw_change,
                "score": int(rec.get("score") or 0),
                "grade_txt": grade_txt,
                "streak": int(rec.get("winningStreak") or 0),
                "is_mvp": bool(rec.get("isMvp")),
                "damage": float(p0.get("damage") or 0),
                "damage_rate": float(p0.get("damageRate") or 0),
                "injure": float(p0.get("injure") or 0),
                "heal": float(p0.get("heal") or 0),
                "time": _fmt_ts_datetime(rec.get("ctime")),
            }
        )

    avg_dmg = sum(damages) / len(damages) if damages else 0.0
    max_dmg = max(damages) if damages else 0.0
    avg_inj = sum(injures) / len(injures) if injures else 0.0
    dmg_inj_ratio = (avg_dmg / avg_inj) if avg_inj > 0 else 0.0
    win_avg_dmg = sum(win_dmgs) / len(win_dmgs) if win_dmgs else 0.0
    lose_avg_dmg = sum(lose_dmgs) / len(lose_dmgs) if lose_dmgs else 0.0
    win_avg_inj = sum(win_injs) / len(win_injs) if win_injs else 0.0
    lose_avg_inj = sum(lose_injs) / len(lose_injs) if lose_injs else 0.0
    avg_win_gain = sum(win_gains) / len(win_gains) if win_gains else 0.0
    avg_lose_loss = sum(lose_losses) / len(lose_losses) if lose_losses else 0.0
    rebound_wr = (rebound_wins / rebound_games) if rebound_games > 0 else None

    active_slot = max(slots.items(), key=lambda kv: kv[1]["games"])
    valid_wr_slots = [(k, v) for k, v in slots.items() if v["games"] >= 3]
    best_slot = max(valid_wr_slots, key=lambda kv: (kv[1]["wins"] / kv[1]["games"], kv[1]["games"])) if valid_wr_slots else active_slot

    best_day = max(days.items(), key=lambda kv: kv[1]["net"]) if days else None
    worst_day = min(days.items(), key=lambda kv: kv[1]["net"]) if days else None

    # 自动生成一句实战胜负归因点评 + 趣味称号标签
    insight = ""
    if win_avg_inj > 0 and lose_avg_inj / win_avg_inj >= 1.6:
        insight = f"胜负关键在防守拉扯：负场均承伤({_fmt_wan(lose_avg_inj)})是胜场({_fmt_wan(win_avg_inj)})的 {lose_avg_inj/win_avg_inj:.1f} 倍"
    elif win_avg_dmg > 0 and lose_avg_dmg > 0 and win_avg_dmg / lose_avg_dmg >= 1.25:
        insight = f"胜负关键在进攻压制：胜场均输出({_fmt_wan(win_avg_dmg)})明显高于负场({_fmt_wan(lose_avg_dmg)})"
    elif rebound_wr is not None and rebound_games >= 3 and rebound_wr >= 0.7:
        insight = f"心态极稳：2连败后反弹胜率高达 {rebound_wr*100:.0f}%（{rebound_wins}胜/{rebound_games}场）"
    else:
        insight = f"活跃 {len(days)} 天（日均 {len(parsed_rows)/max(1,len(days)):.1f} 场），胜场均加 +{avg_win_gain:.1f} / 负场均扣 -{avg_lose_loss:.1f}"

    badges: list[tuple[str, tuple[int, int, int]]] = []
    if rebound_wr is not None and rebound_games >= 3 and rebound_wr >= 0.75:
        badges.append(("铁血止损王", (46, 128, 84)))
    if zero_inj_wins >= 5:
        badges.append((f"无伤碾压×{zero_inj_wins}", TEXT_GOLD_DARK))
    if max_win_streak >= 5:
        badges.append((f"最高{max_win_streak}连胜", (176, 118, 42)))
    if best_day and best_day[1]["net"] >= 200:
        badges.append((f"单日狂揽+{best_day[1]['net']}", (168, 76, 68)))
    if carry_losses >= 3:
        badges.append((f"虽败犹荣×{carry_losses}", (92, 114, 152)))

    return {
        "count": len(parsed_rows),
        "rows": parsed_rows,
        "avg_dmg": avg_dmg,
        "max_dmg": max_dmg,
        "avg_inj": avg_inj,
        "dmg_inj_ratio": dmg_inj_ratio,
        "win_avg_dmg": win_avg_dmg,
        "lose_avg_dmg": lose_avg_dmg,
        "win_avg_inj": win_avg_inj,
        "lose_avg_inj": lose_avg_inj,
        "max_streak": max_win_streak,
        "max_lose_streak": max_lose_streak,
        "rebound_games": rebound_games,
        "rebound_wins": rebound_wins,
        "rebound_wr": rebound_wr,
        "zero_inj_wins": zero_inj_wins,
        "carry_losses": carry_losses,
        "mvp_in_sample": mvp_in_sample,
        "avg_win_gain": avg_win_gain,
        "avg_lose_loss": avg_lose_loss,
        "active_slot": active_slot,
        "best_slot": best_slot,
        "active_days": len(days),
        "best_day": best_day,
        "worst_day": worst_day,
        "insight": insight,
        "badges": badges[:4],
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
    all_modes_overview: dict[int, dict[str, Any]] | None = None,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》止戈深度战绩分析长图（支持五模式总览汇总 + 单模式超深度画像）"""
    ensure_dirs()
    dim_key, dim_label = resolve_zhige_dimension(dimension)
    season_id = int((season_info or {}).get("seasonId") or 0)
    is_summary = bool(all_modes_overview)
    out_path = RENDERS_DIR / f"zhige_{qq_id}_{'all_' if is_summary else ''}{game_mode}_{dim_key}.png"
    cache_key = f"{RENDER_CACHE_VER}|zhige_v3|{qq_id}|{season_id}|{'all' if is_summary else 'single'}|{game_mode}|{dim_key}|{fetched_at:.3f}" if fetched_at > 0 else ""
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
    summary_bar_h = 122 if is_summary else 0
    overview_h = 224
    # 增强模块 1：流派对阵 & 天敌克制
    has_matchup = bool(own_wx or opp_wx_list)
    matchup_h = (64 + (62 if own_wx else 0) + len(opp_wx_list) * 56 + 14) if has_matchup else 0
    # 增强模块 2：超深度实战画像（8项核心指标 + 胜负归因对比 + 单日战神 + 黄金时段 + 称号标签）
    has_analytics = analytics.get("count", 0) > 0
    has_badges = bool(analytics.get("badges"))
    analytics_h = (330 + (34 if has_badges else 0)) if has_analytics else 0
    # 近期趋势折线
    trend_h = 248 if points else 156
    # 近期战绩明细
    rec_row_h = 56
    rec_gap = 8
    records_h = (70 + len(show_rows) * rec_row_h + max(0, len(show_rows) - 1) * rec_gap) if show_rows else 136

    total_h = PAD + header_h + 14
    if is_summary:
        total_h += summary_bar_h + 14
    total_h += overview_h + 14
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
    top_title = f"{role_name} · 止戈全模式深度报告" if is_summary else f"{role_name} · 止戈{mode_name}报告"
    draw.text((PAD + 86, y + 15), top_title, font=fonts.get(23, bold=True), fill=TEXT_WHITE)
    sub_top = f"{season_name}  ·  主力模式：{mode_name}" if is_summary else f"{season_name}  ·  {mode_name}"
    draw.text((PAD + 86, y + 50), sub_top, font=fonts.get(15, bold=False), fill=(185, 189, 198))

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

    # ==================== 1.5 五模式总览汇总条（/止戈 汇总模式专属） ====================
    if is_summary and all_modes_overview is not None:
        y += header_h + 14
        sx1, sy1, sx2, sy2 = PAD, y, CARD_W - PAD, y + summary_bar_h
        draw.rounded_rectangle([(sx1, sy1), (sx2, sy2)], radius=14, fill=(252, 250, 247, 255), outline=(*BORDER_LIGHT, 255), width=1)
        draw.rounded_rectangle([(sx1 + 18, sy1 + 14), (sx1 + 22, sy1 + 32)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((sx1 + 30, sy1 + 12), "止戈五模式赛季汇总", font=fonts.get(17, bold=True), fill=TEXT_DARK)
        sum_games_all = sum(int((v or {}).get("gameCount") or 0) for v in all_modes_overview.values())
        st_r = f"全模式累计 {sum_games_all} 场  ·  下方展开主力模式"
        draw.text((sx2 - 18 - _tw(st_r, fonts.get(12, bold=False)), sy1 + 16), st_r, font=fonts.get(12, bold=False), fill=TEXT_MUTED)

        mode_order = [(1001, "论剑"), (1002, "争锋"), (1005, "群策"), (1003, "演武"), (1004, "天下争鸣")]
        mgap = 8
        mw = (INNER_W - 36 - mgap * 4) // 5
        my = sy1 + 42
        mh = 68
        for mi, (mid, mlabel) in enumerate(mode_order):
            mx = sx1 + 18 + mi * (mw + mgap)
            mov = all_modes_overview.get(mid) or {}
            m_has = bool(mov.get("hasData") or int(mov.get("gameCount") or 0) > 0)
            is_main = mid == game_mode and m_has
            bg_c = (248, 242, 228, 255) if is_main else ((248, 247, 244, 255) if m_has else (244, 243, 240, 255))
            bd_c = (204, 168, 98, 255) if is_main else ((226, 220, 210, 255) if m_has else (234, 232, 228, 255))
            draw.rounded_rectangle([(mx, my), (mx + mw, my + mh)], radius=9, fill=bg_c, outline=bd_c, width=2 if is_main else 1)

            draw.text((mx + 10, my + 7), mlabel, font=fonts.get(13, bold=True), fill=TEXT_GOLD_DARK if is_main else (TEXT_DARK if m_has else TEXT_MUTED))
            if is_main:
                mf_m = fonts.get(10, bold=True)
                draw.text((mx + mw - 8 - _tw("主力", mf_m), my + 9), "主力", font=mf_m, fill=TEXT_GOLD_DARK)

            if m_has:
                mg_txt, _ = _format_grade(mov.get("currentGrade"), mov.get("currentSmallGrade"), mov.get("currentScore"), mov.get("currentWuwoScore"))
                mg_f = fonts.get(14, bold=True)
                draw.text((mx + 10, my + 27), _clip_text(mg_txt, mg_f, mw - 18), font=mg_f, fill=TEXT_DARK)
                ms_txt = f"{int(mov.get('gameCount') or 0)}场 · {_format_win_rate(mov.get('winRate'))}"
                draw.text((mx + 10, my + 48), ms_txt, font=fonts.get(11, bold=False), fill=TEXT_SUB)
            else:
                draw.text((mx + 10, my + 32), "未参与", font=fonts.get(13, bold=False), fill=TEXT_MUTED)

        y += summary_bar_h + 14
    else:
        y += header_h + 14

    # ==================== 2. 主力/独立模式 总览卡片 ====================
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

    # ==================== 4. 增强模块：超深度实战画像（8大维度 + 胜负归因 + 单日战神 + 黄金时段） ====================
    if has_analytics:
        ax1, ay1, ax2, ay2 = PAD, y, CARD_W - PAD, y + analytics_h
        draw.rounded_rectangle([(ax1, ay1), (ax2, ay2)], radius=14, fill=(252, 250, 247, 255), outline=(*BORDER_LIGHT, 255), width=1)
        draw.rounded_rectangle([(ax1 + 18, ay1 + 18), (ax1 + 22, ay1 + 38)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((ax1 + 30, ay1 + 15), "超深度实战画像", font=fonts.get(20, bold=True), fill=TEXT_DARK)
        is_full_season = game_count > 0 and analytics["count"] >= game_count
        sample_tip = (
            f"基于全赛季 {analytics['count']} 场实战数据全量聚合"
            if is_full_season
            else f"基于近 {analytics['count']} 场实战数据聚合分析"
        )
        draw.text((ax2 - 20 - _tw(sample_tip, fonts.get(13, bold=False)), ay1 + 20), sample_tip, font=fonts.get(13, bold=False), fill=TEXT_MUTED)

        cur_ay = ay1 + 52
        # 自动颁发的个人 PVP 趣味称号标签栏
        if has_badges:
            bx_cur = ax1 + 18
            bf_tag = fonts.get(12, bold=True)
            for b_txt, b_col in analytics["badges"]:
                bw_t = int(_tw(b_txt, bf_tag)) + 18
                draw.rounded_rectangle([(bx_cur, cur_ay), (bx_cur + bw_t, cur_ay + 24)], radius=12, fill=(247, 241, 228, 255), outline=(*b_col, 160), width=1)
                draw.text((bx_cur + 9, cur_ay + 4), b_txt, font=bf_tag, fill=b_col)
                bx_cur += bw_t + 8
            cur_ay += 34

        # 2 行 × 4 列（8 项深度实战核心指标）
        box_gap = 10
        box_w = (INNER_W - 36 - box_gap * 3) // 4
        box_h = 80
        gain_txt = f"+{analytics['avg_win_gain']:.1f} / -{analytics['avg_lose_loss']:.1f}" if (analytics["avg_win_gain"] or analytics["avg_lose_loss"]) else "--"
        rb_wr = analytics["rebound_wr"]
        rb_txt = f"{rb_wr * 100:.0f}%" if rb_wr is not None else "--"
        rb_sub = f"2连败后 {analytics['rebound_wins']}胜/{analytics['rebound_games']}场" if analytics["rebound_games"] else "尚未出现2连败"
        bday = analytics["best_day"]
        bday_val = f"+{bday[1]['net']}分" if bday else "--"
        bday_sub = f"{bday[0]} ({bday[1]['wins']}胜/{bday[1]['games']}场)" if bday else "--"

        cards8 = [
            ("场均输出", _fmt_wan(analytics["avg_dmg"]), f"峰值 {_fmt_wan(analytics['max_dmg'])}", TEXT_GOLD_DARK),
            ("胜/负场均承伤", f"{_fmt_wan(analytics['win_avg_inj'])} / {_fmt_wan(analytics['lose_avg_inj'])}", f"总伤承比 {analytics['dmg_inj_ratio']:.2f}", TEXT_DARK),
            ("连胜 / 连败极值", f"{analytics['max_streak']}连胜 / {analytics['max_lose_streak']}连败", f"全赛季 {analytics['mvp_in_sample']}次MVP", (46, 128, 84)),
            ("胜负均分差", gain_txt, "胜场均加 / 负场均扣", TEXT_DARK),
            ("逆风反弹胜率", rb_txt, rb_sub, (46, 128, 84) if (rb_wr is not None and rb_wr >= 0.6) else TEXT_DARK),
            ("无伤碾压局", f"{analytics['zero_inj_wins']} 场", "零承伤完胜对手", TEXT_GOLD_DARK if analytics["zero_inj_wins"] > 0 else TEXT_MUTED),
            ("虽败犹荣局", f"{analytics['carry_losses']} 场", "败局但输出占比≥52%", (92, 114, 152)),
            ("单日最强上分", bday_val, bday_sub, (168, 76, 68) if (bday and bday[1]["net"] > 0) else TEXT_DARK),
        ]
        for ci, (cl, cv, cs, ccol) in enumerate(cards8):
            r, c = ci // 4, ci % 4
            bx = ax1 + 18 + c * (box_w + box_gap)
            by = cur_ay + r * (box_h + 10)
            draw.rounded_rectangle([(bx, by), (bx + box_w, by + box_h)], radius=10, fill=(247, 244, 238, 255), outline=(232, 226, 216, 255), width=1)
            draw.text((bx + 11, by + 9), cl, font=fonts.get(12, bold=False), fill=TEXT_SUB)
            vf_c = fonts.get(19 if len(cv) <= 8 else 14, bold=True)
            draw.text((bx + 11, by + 30), cv, font=vf_c, fill=ccol)
            draw.text((bx + 11, by + 57), _clip_text(cs, fonts.get(11, bold=False), box_w - 20), font=fonts.get(11, bold=False), fill=TEXT_MUTED)

        # 底部双信息条：胜负归因诊断 + 黄金作战时段
        info_y = cur_ay + box_h * 2 + 20
        draw.rounded_rectangle([(ax1 + 18, info_y), (ax2 - 18, info_y + 34)], radius=8, fill=(248, 241, 226, 255), outline=(228, 210, 174, 255), width=1)
        draw.text((ax1 + 28, info_y + 8), f"深度诊断：{analytics['insight']}", font=fonts.get(13, bold=True), fill=(124, 92, 36))

        act_name, act_d = analytics["active_slot"]
        best_name, best_d = analytics["best_slot"]
        best_wr = (best_d["wins"] / best_d["games"] * 100.0) if best_d["games"] > 0 else 0.0
        slot_y = info_y + 42
        draw.rounded_rectangle([(ax1 + 18, slot_y), (ax2 - 18, slot_y + 34)], radius=8, fill=(246, 242, 234, 255))
        slot_txt = f"活跃 {analytics['active_days']} 天  ·  最常出战：{act_name}（{act_d['games']}场）  |  高胜时段：{best_name}（胜率 {best_wr:.1f}%）"
        draw.text((ax1 + 28, slot_y + 8), slot_txt, font=fonts.get(13, bold=False), fill=(96, 86, 70))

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


async def render_zhige_summary_card(
    role_data: dict[str, Any],
    season_info: dict[str, Any] | None,
    all_modes_overview: dict[int, dict[str, Any]],
    qq_id: int,
    fetched_at: float,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》止戈五模式轻量汇总长图（/止戈 专属）"""
    ensure_dirs()
    season_id = int((season_info or {}).get("seasonId") or 0)
    out_path = RENDERS_DIR / f"zhige_summary_{qq_id}.png"
    cache_key = f"{RENDER_CACHE_VER}|zhige_summary_v1|{qq_id}|{season_id}|{fetched_at:.3f}" if fetched_at > 0 else ""
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    if not game_configs.is_ready():
        await game_configs.refresh_all()

    role_name = str(role_data.get("roleName") or "无名游侠")
    avatar_url = game_configs.get_avatar_url(role_data.get("roleAvatar"))
    season_name = str((season_info or {}).get("name") or "当前赛季")

    mode_order = [
        (1001, "论剑·排位", "/论剑"),
        (1002, "争锋", "/争锋"),
        (1005, "群策", "/群策"),
        (1003, "演武", "/演武"),
        (1004, "天下争鸣", "/天下争鸣"),
    ]

    mode_rows: list[dict[str, Any]] = []
    need_urls: set[str] = set()
    if avatar_url:
        need_urls.add(avatar_url)

    total_games = 0
    weighted_wins = 0.0
    total_mvp = 0
    active_modes = 0

    for mid, mname, cmd_hint in mode_order:
        ov = all_modes_overview.get(mid) or {}
        gc = int(ov.get("gameCount") or 0)
        has_d = bool(ov.get("hasData") or gc > 0)
        wr = float(ov.get("winRate") or 0.0)
        mvp = int(ov.get("mvpCount") or 0)
        own_wx = _resolve_wuxue_pair(ov.get("ownWuxueTop1")) if has_d else None
        if own_wx:
            for u in (own_wx["pic1"], own_wx["pic2"]):
                if u:
                    need_urls.add(u)
        if has_d:
            active_modes += 1
            total_games += gc
            weighted_wins += gc * wr
            total_mvp += mvp

        cur_g, cur_ww = _format_grade(ov.get("currentGrade"), ov.get("currentSmallGrade"), ov.get("currentScore"), ov.get("currentWuwoScore"))
        max_g, _ = _format_grade(ov.get("maxGrade"), ov.get("maxSmallGrade"), ov.get("maxScore"), ov.get("maxWuwoScore"))
        cur_sc = int(ov.get("currentWuwoScore") if cur_ww else (ov.get("currentScore") or 0))
        mode_rows.append(
            {
                "mid": mid,
                "name": mname,
                "cmd_hint": cmd_hint,
                "has_data": has_d,
                "games": gc,
                "win_rate": wr,
                "latest10": float(ov.get("latest10WinRate") or 0.0),
                "mvp": mvp,
                "rank": ov.get("rank"),
                "cur_grade": cur_g,
                "cur_wuwo": cur_ww,
                "max_grade": max_g,
                "cur_score": cur_sc,
                "own_wx": own_wx,
            }
        )

    imgs = await _fetch_cached_images(need_urls)
    overall_wr = (weighted_wins / total_games) if total_games > 0 else 0.0

    # 动态高度：有数据的模式用 152px 卡片，未参与的模式折叠成 54px 紧凑行
    paper_bg = (242, 239, 233)
    header_h = 86
    kpi_h = 86
    gap = 12
    cards_h = sum((154 if m["has_data"] else 54) for m in mode_rows) + gap * (len(mode_rows) - 1)
    total_h = PAD + header_h + 14 + kpi_h + 16 + 30 + cards_h + 48

    surface = _HiDPICanvas(CARD_W, total_h, (*paper_bg, 255))
    draw = surface.draw

    # 1. 顶部墨金标题栏
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    av_im = imgs.get(avatar_url)
    if av_im is not None:
        surface.paste_fit(av_im, (PAD + 16, y + 15), (56, 56), radius=10)
    draw.text((PAD + 86, y + 15), f"{role_name} · 止戈赛季总览", font=fonts.get(23, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 86, y + 50), f"{season_name}  ·  五模式战绩汇总", font=fonts.get(15, bold=False), fill=(185, 189, 198))

    pill_txt = f"已参与 {active_modes}/5 模式"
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

    # 2. 全模式汇总 KPI 条
    y += header_h + 14
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + kpi_h)], radius=14, fill=(252, 250, 247, 255), outline=(*BORDER_LIGHT, 255), width=1)
    kpis = [
        ("赛季总对局", f"{total_games} 场" if total_games > 0 else "0 场"),
        ("综合总胜率", _format_win_rate(overall_wr) if total_games > 0 else "--"),
        ("累计 MVP", f"{total_mvp} 次" if total_games > 0 else "--"),
        ("活跃模式", f"{active_modes} 个"),
    ]
    col4 = INNER_W // 4
    for i, (kl, kv) in enumerate(kpis):
        cx = PAD + i * col4 + col4 // 2
        if i > 0:
            draw.line([(PAD + i * col4, y + 18), (PAD + i * col4, y + kpi_h - 18)], fill=(234, 229, 220, 255), width=1)
        lf = fonts.get(13, bold=False)
        vf = fonts.get(22, bold=True)
        draw.text((cx - _tw(kl, lf) / 2, y + 16), kl, font=lf, fill=TEXT_SUB)
        draw.text((cx - _tw(kv, vf) / 2, y + 40), kv, font=vf, fill=TEXT_GOLD_DARK if i == 1 and overall_wr >= 0.55 else TEXT_DARK)

    # 3. 五模式分项卡片
    y += kpi_h + 16
    draw.rounded_rectangle([(PAD, y + 3), (PAD + 4, y + 22)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((PAD + 12, y), "各模式赛季战绩", font=fonts.get(18, bold=True), fill=TEXT_DARK)
    tip_r = "发 /论剑 /争锋 /群策 /演武 /天下争鸣 看深度报告"
    draw.text((CARD_W - PAD - _tw(tip_r, fonts.get(12, bold=False)), y + 4), tip_r, font=fonts.get(12, bold=False), fill=TEXT_MUTED)
    y += 30

    for m in mode_rows:
        cx1, cy1, cx2 = PAD, y, CARD_W - PAD
        if m["has_data"]:
            ch = 154
            draw.rounded_rectangle([(cx1, cy1), (cx2, cy1 + ch)], radius=13, fill=(252, 250, 247, 255), outline=(218, 206, 182, 255), width=1)
            # 顶部标题与指令提示
            draw.rounded_rectangle([(cx1 + 16, cy1 + 14), (cx1 + 20, cy1 + 32)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
            draw.text((cx1 + 28, cy1 + 12), m["name"], font=fonts.get(18, bold=True), fill=TEXT_DARK)
            hint_s = f"深度报告：{m['cmd_hint']}"
            hf_m = fonts.get(12, bold=True)
            hw_m = int(_tw(hint_s, hf_m)) + 16
            draw.rounded_rectangle([(cx2 - 16 - hw_m, cy1 + 12), (cx2 - 16, cy1 + 33)], radius=10, fill=(246, 239, 224, 255), outline=(218, 198, 158, 255), width=1)
            draw.text((cx2 - 16 - hw_m + 8, cy1 + 15), hint_s, font=hf_m, fill=(138, 102, 40))

            # 中间：段位 + 4 项数据
            mid_y = cy1 + 46
            # 段位小金标
            draw.rounded_rectangle([(cx1 + 16, mid_y), (cx1 + 178, mid_y + 52)], radius=10, fill=(247, 241, 228, 255), outline=(216, 194, 152, 255), width=1)
            draw.text((cx1 + 28, mid_y + 6), m["cur_grade"], font=fonts.get(18, bold=True), fill=TEXT_GOLD_DARK if m["cur_wuwo"] else TEXT_DARK)
            sc_sub = f"无我 · {m['cur_score']}" if m["cur_wuwo"] else f"当前 {m['cur_score']} 分"
            draw.text((cx1 + 28, mid_y + 30), sc_sub, font=fonts.get(12, bold=False), fill=TEXT_SUB)

            # 右侧 4 列数据
            sx = cx1 + 194
            sw = (cx2 - 16 - sx) // 4
            m_stats = [
                ("最高段位", m["max_grade"], False),
                ("对局数", f"{m['games']} 场", False),
                ("总胜率", _format_win_rate(m["win_rate"]), m["win_rate"] >= 0.55),
                ("近10场胜率", _format_win_rate(m["latest10"]), m["latest10"] >= 0.60),
            ]
            for si, (sl, sv, shi) in enumerate(m_stats):
                scx = sx + si * sw + sw // 2
                draw.text((scx - _tw(sv, fonts.get(18, bold=True)) / 2, mid_y + 5), sv, font=fonts.get(18, bold=True), fill=TEXT_GOLD_DARK if shi else TEXT_DARK)
                draw.text((scx - _tw(sl, fonts.get(12, bold=False)) / 2, mid_y + 31), sl, font=fonts.get(12, bold=False), fill=TEXT_MUTED)

            # 底部本命武学条
            bot_y = cy1 + 110
            draw.line([(cx1 + 16, bot_y - 4), (cx2 - 16, bot_y - 4)], fill=(236, 231, 222, 255), width=1)
            if m["own_wx"]:
                owx = m["own_wx"]
                ix = cx1 + 18
                for pu in (owx["pic1"], owx["pic2"]):
                    im = imgs.get(pu)
                    if im is not None:
                        draw.rounded_rectangle([(ix, bot_y + 2), (ix + 28, bot_y + 30)], radius=6, fill=(44, 46, 52, 255), outline=(200, 174, 124, 255), width=1)
                        surface.paste_fit(im, (ix + 2, bot_y + 4), (24, 24), radius=4)
                        ix += 34
                wx_s = f"主力流派：{owx['liupai']}（{owx['pair_name']}）" if owx["liupai"] else f"常用武学：{owx['pair_name']}"
                draw.text((ix + 6, bot_y + 8), wx_s, font=fonts.get(13, bold=True), fill=TEXT_DARK)
                mvp_s = f"MVP {m['mvp']} 次"
                draw.text((cx2 - 18 - _tw(mvp_s, fonts.get(13, bold=False)), bot_y + 8), mvp_s, font=fonts.get(13, bold=False), fill=TEXT_SUB)
            else:
                draw.text((cx1 + 18, bot_y + 8), f"MVP {m['mvp']} 次", font=fonts.get(13, bold=False), fill=TEXT_SUB)
            y += ch + gap
        else:
            # 未参与的模式：紧凑单行展示，清爽不占空间
            ch = 54
            draw.rounded_rectangle([(cx1, cy1), (cx2, cy1 + ch)], radius=11, fill=(248, 246, 242, 255), outline=(232, 228, 220, 255), width=1)
            draw.rounded_rectangle([(cx1 + 16, cy1 + 18), (cx1 + 20, cy1 + 36)], radius=2, fill=(196, 192, 184, 255))
            draw.text((cx1 + 28, cy1 + 16), m["name"], font=fonts.get(16, bold=True), fill=TEXT_SUB)
            draw.text((cx1 + 128, cy1 + 18), "本赛季暂未参与", font=fonts.get(14, bold=False), fill=TEXT_MUTED)
            draw.text((cx2 - 18 - _tw(m["cmd_hint"], fonts.get(12, bold=False)), cy1 + 19), m["cmd_hint"], font=fonts.get(12, bold=False), fill=(176, 172, 164))
            y += ch + gap

    # 页脚
    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 止戈五模式汇总 · 同步于 {ts_str}（发 /论剑 等指令查看单模式深度分析）"
    ff = fonts.get(13, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, total_h - 32), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path
