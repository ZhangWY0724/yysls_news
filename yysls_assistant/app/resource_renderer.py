from __future__ import annotations

import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from app.config import RENDERS_DIR, ReminderConfig, ensure_dirs
from app.game_configs import game_configs
from app.renderer import (
    BG_CARD,
    BG_INK,
    BG_PAPER,
    BG_SUB,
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
    TEXT_SUB,
    TEXT_WHITE,
    _HiDPICanvas,
    _fetch_cached_images,
    _render_cache,
    _trunc,
    _tw,
    fonts,
)

# 语义配色（沿用古风水墨宣纸体系）
GOLD_MAIN = (188, 136, 42)         # 心力默认：鎏金琥珀
GOLD_SOFT = (232, 206, 152)        # 心力预计恢复浅色
GOLD_PILL_BG = (252, 245, 232)

TEAL_MAIN = (46, 134, 118)         # 体力默认：松石竹青
TEAL_SOFT = (164, 212, 202)        # 体力预计恢复浅色
TEAL_PILL_BG = (234, 246, 243)

WARN_MAIN = (208, 116, 40)         # 偏满：暖橙赭
WARN_SOFT = (242, 198, 158)
WARN_PILL_BG = (253, 242, 232)

ALERT_MAIN = (192, 64, 56)         # 快满 / 已满：朱砂红
ALERT_SOFT = (238, 174, 168)
ALERT_PILL_BG = (252, 236, 234)

GREEN_OK = (46, 138, 96)
TRACK_BG = (234, 229, 220)


def _text_center_xy(text: str, font: Any, cx: float, cy: float) -> tuple[float, float]:
    """根据字体真实墨迹 bbox，将文字几何中心对齐到 (cx, cy)"""
    bx0, by0, bx1, by1 = font.getbbox(text)
    tx = cx - (bx0 + bx1) / (2.0 * RENDER_SCALE)
    ty = cy - (by0 + by1) / (2.0 * RENDER_SCALE)
    return tx, ty


def _text_vcenter_y(text: str, font: Any, cy: float) -> float:
    """将文字垂直视觉中心对齐到 cy"""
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
    *,
    pad_x: int = 10,
    height: int = 22,
    radius: int = 11,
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


def _draw_smooth_ring(
    surface: _HiDPICanvas,
    cx: float,
    cy: float,
    radius: float,
    thickness: float,
    ratio: float,
    threshold_ratio: float,
    ring_color: tuple[int, int, int],
    preview_ratio: float | None = None,
    preview_color: tuple[int, int, int] | None = None,
) -> None:
    """
    4x 物理超采样绘制圆帽抗锯齿圆环仪表盘：
    - 浅宣纸灰底轨 + 细内金装饰圈
    - 浅色预计恢复延伸弧段
    - 圆头端点主进度弧
    - 提醒线刻度标线
    """
    s = RENDER_SCALE * 2  # 4x 物理超采样
    margin = 14.0
    box_logical = int(round((radius + thickness / 2.0 + margin) * 2))
    pw = box_logical * s
    ring_im = Image.new("RGBA", (pw, pw), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring_im)

    c_px = pw / 2.0
    r_px = radius * s
    w_px = thickness * s
    bbox = [
        c_px - r_px - w_px / 2.0,
        c_px - r_px - w_px / 2.0,
        c_px + r_px + w_px / 2.0,
        c_px + r_px + w_px / 2.0,
    ]

    # 1. 底轨整圆
    rd.arc(bbox, start=0, end=360, fill=(*TRACK_BG, 255), width=int(round(w_px)))

    # 2. 内装饰细金线
    inner_r = (radius - thickness / 2.0 - 7.5) * s
    rd.ellipse(
        [c_px - inner_r, c_px - inner_r, c_px + inner_r, c_px + inner_r],
        outline=(235, 228, 214, 210),
        width=max(2, s // 2),
    )

    def _draw_capped_arc(start_deg: float, end_deg: float, color_rgba: tuple[int, int, int, int]) -> None:
        sweep = end_deg - start_deg
        if sweep <= 0.3:
            return
        if sweep >= 359.7:
            rd.arc(bbox, start=0, end=360, fill=color_rgba, width=int(round(w_px)))
            return
        rd.arc(bbox, start=start_deg, end=end_deg, fill=color_rgba, width=int(round(w_px)))
        cap_r = w_px / 2.0
        for deg in (start_deg, end_deg):
            rad = math.radians(deg)
            ex = c_px + r_px * math.cos(rad)
            ey = c_px + r_px * math.sin(rad)
            rd.ellipse([ex - cap_r, ey - cap_r, ex + cap_r, ey + cap_r], fill=color_rgba)

    clamped = max(0.0, min(1.0, ratio))

    # 3. 预计恢复浅色延伸弧段
    if preview_ratio is not None and preview_color is not None and preview_ratio > clamped + 0.004:
        p_clamped = max(clamped, min(1.0, preview_ratio))
        _draw_capped_arc(-90.0, -90.0 + p_clamped * 360.0, (*preview_color, 255))

    # 4. 当前主进度弧（带圆帽端点）
    if clamped > 0.002:
        _draw_capped_arc(-90.0, -90.0 + clamped * 360.0, (*ring_color, 255))

    # 5. 提醒线刻度标线
    if 0.05 < threshold_ratio < 0.99:
        t_deg = -90.0 + threshold_ratio * 360.0
        t_rad = math.radians(t_deg)
        r_in = r_px - w_px * 0.52
        r_out = r_px + w_px * 0.72
        x1 = c_px + r_in * math.cos(t_rad)
        y1 = c_px + r_in * math.sin(t_rad)
        x2 = c_px + r_out * math.cos(t_rad)
        y2 = c_px + r_out * math.sin(t_rad)
        rd.line([(x1, y1), (x2, y2)], fill=(255, 255, 255, 245), width=int(round(4.5 * s)))
        tick_col = ALERT_MAIN if clamped >= threshold_ratio else (164, 126, 62)
        rd.line([(x1, y1), (x2, y2)], fill=(*tick_col, 255), width=int(round(2.4 * s)))

    target_px = box_logical * RENDER_SCALE
    ring_sm = ring_im.resize((target_px, target_px), Image.Resampling.LANCZOS)
    px = int(round((cx - box_logical / 2.0) * RENDER_SCALE))
    py = int(round((cy - box_logical / 2.0) * RENDER_SCALE))
    surface.image.alpha_composite(ring_sm, (px, py))


def _status_style(
    cur: int,
    maximum: int,
    threshold: int,
    default_main: tuple[int, int, int],
    default_soft: tuple[int, int, int],
    default_pill_bg: tuple[int, int, int],
) -> tuple[str, tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    """根据当前水位与提醒线返回 (状态文案, 主色, 预计恢复浅色, 胶囊底色)"""
    ratio = cur / max(1, maximum)
    if cur >= maximum:
        return "已满", ALERT_MAIN, ALERT_SOFT, ALERT_PILL_BG
    if cur >= threshold:
        return "快满了", ALERT_MAIN, ALERT_SOFT, ALERT_PILL_BG
    if ratio >= 0.78:
        return "偏满", WARN_MAIN, WARN_SOFT, WARN_PILL_BG
    if ratio >= 0.40:
        return "充裕", default_main, default_soft, default_pill_bg
    return "还早", default_main, default_soft, default_pill_bg


async def render_resource_card(
    data: dict[str, Any],
    qq_id: int,
    fetched_at: float,
    *,
    from_cache: bool = False,
    remind_enabled: bool = False,
    notify_mode: str = "private",
    reminder_cfg: ReminderConfig | None = None,
    force: bool = False,
    out_path_override: Path | None = None,
) -> Path:
    """绘制 2x 视网膜超清《燕云十六声》体力、心力与不肝日常资源圆环图卡"""
    ensure_dirs()
    if not game_configs.is_ready():
        await game_configs.refresh_all()

    rcfg = reminder_cfg or ReminderConfig()
    xinli_threshold = int(rcfg.xinli_threshold)
    tili_threshold = int(rcfg.tili_threshold)
    xinli_minutes_per_point = float(rcfg.xinli_minutes_per_point)
    tili_daily_recover = int(rcfg.tili_daily_recover)
    tili_reset_hour = int(rcfg.tili_reset_hour)
    quiet_enabled = bool(rcfg.quiet_enabled)
    quiet_start_hour = int(rcfg.quiet_start_hour)
    quiet_end_hour = int(rcfg.quiet_end_hour)

    out_path = out_path_override or (RENDERS_DIR / f"resource_{qq_id}.png")
    cache_key = (
        f"{RENDER_CACHE_VER}|res_v1|{qq_id}|{fetched_at:.3f}|c{int(from_cache)}"
        f"|r{int(remind_enabled)}:{notify_mode}"
        f"|cfg:{xinli_threshold}:{tili_threshold}:{xinli_minutes_per_point:.2f}"
        f":{tili_daily_recover}:{tili_reset_hour}:{int(quiet_enabled)}:{quiet_start_hour}:{quiet_end_hour}"
        if (fetched_at > 0 and out_path_override is None)
        else ""
    )
    if not force and cache_key:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    role_name = str(data.get("roleName") or "无名游侠")
    level = int(data.get("level") or 0)
    school_name = str(game_configs.get_school_info(data.get("school")).get("name") or "")
    club_name = str(data.get("clubName") or "")
    av_url = game_configs.get_avatar_url(data.get("roleAvatar"))

    m = data.get("merge1Vo") or {}
    xl_v = max(0, int(m.get("xinliVal") or 0))
    xl_m = max(1, int(m.get("xinliMaxVal") or 600))
    tl_v = max(0, int(m.get("tiliVal") or 0))
    tl_m = max(1, int(m.get("tiliMaxVal") or 2500))
    bg_v = max(0, int(m.get("buganVal") or 0))
    bg_ts = m.get("buganLastTime")

    base_dt = datetime.fromtimestamp(fetched_at) if fetched_at > 0 else datetime.now()

    # ---------- 心力：12小时后预估 & 预计回满 ----------
    xl_ratio = min(1.0, xl_v / xl_m)
    xl_th_ratio = min(1.0, xinli_threshold / xl_m)
    xl_12h_gain = int(round((12 * 60) / max(1.0, xinli_minutes_per_point)))
    xl_12h_raw = xl_v + xl_12h_gain
    xl_12h_val = min(xl_m, xl_12h_raw)
    xl_12h_overflow = max(0, xl_12h_raw - xl_m)
    xl_12h_ratio = min(1.0, xl_12h_val / xl_m)

    if xl_v >= xl_m:
        xl_left_val = "已满"
        xl_left_col = ALERT_MAIN
        xl_right_val = "记得去清本"
        xl_right_col = ALERT_MAIN
    else:
        remain_min = (xl_m - xl_v) * xinli_minutes_per_point
        xl_full_dt = base_dt + timedelta(minutes=remain_min)
        xl_right_val = xl_full_dt.strftime("%m-%d %H:%M")
        xl_right_col = TEXT_DARK
        if xl_12h_overflow > 0:
            xl_left_val = f"会满（浪费{xl_12h_overflow}）"
            xl_left_col = ALERT_MAIN
        elif xl_12h_val >= xinli_threshold:
            xl_left_val = f"约 {xl_12h_val:,}"
            xl_left_col = WARN_MAIN
        else:
            xl_left_val = f"约 {xl_12h_val:,}"
            xl_left_col = TEXT_DARK

    # ---------- 体力：下次 05:00 预估 & 预计回满 ----------
    tl_ratio = min(1.0, tl_v / tl_m)
    tl_th_ratio = min(1.0, tili_threshold / tl_m)
    rh = tili_reset_hour % 24
    next_reset = base_dt.replace(hour=rh, minute=0, second=0, microsecond=0)
    is_next_day = base_dt >= next_reset
    if is_next_day:
        next_reset += timedelta(days=1)
    next_reset_label = f"{'明早' if is_next_day else '今日'} {rh:02d}:00"

    tl_next_raw = tl_v + tili_daily_recover
    tl_next_val = min(tl_m, tl_next_raw)
    tl_next_overflow = max(0, tl_next_raw - tl_m)
    tl_next_ratio = min(1.0, tl_next_val / tl_m)

    if tl_v >= tl_m:
        tl_left_val = f"将浪费 {tili_daily_recover}"
        tl_left_col = ALERT_MAIN
        tl_right_val = "记得消耗体力"
        tl_right_col = ALERT_MAIN
    else:
        days_needed = math.ceil((tl_m - tl_v) / max(1, tili_daily_recover))
        tl_full_dt = next_reset + timedelta(days=days_needed - 1)
        tl_right_val = tl_full_dt.strftime("%m-%d %H:%M")
        tl_right_col = TEXT_DARK
        if tl_next_overflow > 0:
            tl_left_val = f"会满（浪费{tl_next_overflow}）"
            tl_left_col = ALERT_MAIN
        elif tl_next_val >= tili_threshold:
            tl_left_val = f"约 {tl_next_val:,}"
            tl_left_col = WARN_MAIN
        else:
            tl_left_val = f"约 {tl_next_val:,}"
            tl_left_col = TEXT_DARK

    xl_tag, xl_col, xl_soft, xl_pill_bg = _status_style(
        xl_v, xl_m, xinli_threshold, GOLD_MAIN, GOLD_SOFT, GOLD_PILL_BG
    )
    tl_tag, tl_col, tl_soft, tl_pill_bg = _status_style(
        tl_v, tl_m, tili_threshold, TEAL_MAIN, TEAL_SOFT, TEAL_PILL_BG
    )

    urls: set[str] = {av_url} if av_url else set()
    img_map = await _fetch_cached_images(urls)

    # ---------- 极简紧凑画布规划（800 × 578） ----------
    header_h = 92
    sec_bar_h = 24
    hero_h = 276
    bottom_h = 86
    footer_h = 38
    gap = 14

    total_h = PAD + header_h + 16 + sec_bar_h + 10 + hero_h + gap + bottom_h + footer_h
    surface = _HiDPICanvas(CARD_W, total_h, (*BG_PAPER, 255))
    draw = surface.draw

    y = PAD

    # ==================== 1. 顶部墨玉名片栏 ====================
    draw.rounded_rectangle([(PAD, y), (PAD + INNER_W, y + header_h)], radius=14, fill=(*BG_INK, 255))
    draw.rounded_rectangle([(PAD, y), (PAD + INNER_W, y + header_h)], radius=14, outline=(84, 74, 56, 255), width=1)

    av_size = 56
    av_x, av_y = PAD + 18, y + (header_h - av_size) // 2
    if av_url and av_url in img_map:
        surface.paste_fit(img_map[av_url], (av_x, av_y), (av_size, av_size), radius=12)
    else:
        draw.rounded_rectangle([(av_x, av_y), (av_x + av_size, av_y + av_size)], radius=12, fill=(58, 62, 70, 255))
    draw.rounded_rectangle([(av_x, av_y), (av_x + av_size, av_y + av_size)], radius=12, outline=(*TEXT_GOLD, 220), width=1)

    tx = av_x + av_size + 16
    f_title = fonts.get(22, bold=True)
    draw.text((tx, y + 18), _trunc(f"{role_name} · 日常资源", f_title, 430), font=f_title, fill=TEXT_WHITE)

    sub_parts: list[str] = []
    if level > 0:
        sub_parts.append(f"Lv.{level}")
    if school_name:
        sub_parts.append(school_name)
    if club_name:
        sub_parts.append(club_name)
    sub_line = " · ".join(sub_parts) if sub_parts else "体力与心力状态一览"
    draw.text((tx, y + 52), _trunc(sub_line, fonts.get(13, bold=False), 430), font=fonts.get(13, bold=False), fill=(186, 182, 174))

    if xl_v >= xl_m or tl_v >= tl_m:
        top_badge = "已经满了 · 记得去清"
        tb_bg, tb_ol, tb_fg = (86, 36, 36), (224, 108, 98, 255), (255, 222, 218)
    elif xl_v >= xinli_threshold or tl_v >= tili_threshold:
        top_badge = "快满了 · 记得上线清"
        tb_bg, tb_ol, tb_fg = (78, 48, 30), (232, 152, 82, 255), (255, 228, 198)
    else:
        top_badge = "暂不会满 · 放心玩"
        tb_bg, tb_ol, tb_fg = (44, 48, 56), (*TEXT_GOLD, 210), TEXT_GOLD

    f_tb = fonts.get(14, bold=True)
    tb_w = _tw(top_badge, f_tb) + 28
    tb_h = 34
    tb_x = PAD + INNER_W - 18 - tb_w
    tb_y = y + (header_h - tb_h) / 2.0
    draw.rounded_rectangle([(tb_x, tb_y), (tb_x + tb_w, tb_y + tb_h)], radius=17, fill=(*tb_bg, 255), outline=tb_ol, width=1)
    bx, by = _text_center_xy(top_badge, f_tb, tb_x + tb_w / 2.0, tb_y + tb_h / 2.0)
    draw.text((bx, by), top_badge, font=f_tb, fill=tb_fg)

    # ==================== 2. 分节标题 + 圆环图例行 ====================
    y += header_h + 16
    sec_cy = y + sec_bar_h / 2.0
    draw.rounded_rectangle([(PAD, y + 3), (PAD + 4, y + 21)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    f_sec = fonts.get(16, bold=True)
    draw.text((PAD + 12, _text_vcenter_y("心力与体力", f_sec, sec_cy)), "心力与体力", font=f_sec, fill=TEXT_DARK)

    f_leg = fonts.get(11, bold=False)
    leg_rx = PAD + INNER_W - 2

    t_txt3 = "提醒线"
    tw3 = _tw(t_txt3, f_leg)
    draw.text((leg_rx - tw3, _text_vcenter_y(t_txt3, f_leg, sec_cy)), t_txt3, font=f_leg, fill=TEXT_SUB)
    lx3 = leg_rx - tw3 - 9
    draw.line([(lx3, sec_cy - 6), (lx3, sec_cy + 6)], fill=(164, 126, 62, 255), width=2)

    leg_rx = lx3 - 14
    t_txt2 = "预计恢复"
    tw2 = _tw(t_txt2, f_leg)
    draw.text((leg_rx - tw2, _text_vcenter_y(t_txt2, f_leg, sec_cy)), t_txt2, font=f_leg, fill=TEXT_SUB)
    bx2 = leg_rx - tw2 - 17
    sw_px, sh_px = int(round(12 * RENDER_SCALE)), int(round(10 * RENDER_SCALE))
    sw_mask = Image.new("L", (sw_px, sh_px), 0)
    ImageDraw.Draw(sw_mask).rounded_rectangle([(0, 0), (sw_px - 1, sh_px - 1)], radius=3 * RENDER_SCALE, fill=255)

    p_im = Image.new("RGBA", (sw_px, sh_px), (0, 0, 0, 0))
    pd = ImageDraw.Draw(p_im)
    pd.rectangle([(0, 0), (sw_px // 2, sh_px)], fill=(*xl_soft, 255))
    pd.rectangle([(sw_px // 2, 0), (sw_px, sh_px)], fill=(*tl_soft, 255))
    p_out = Image.new("RGBA", (sw_px, sh_px), (0, 0, 0, 0))
    p_out.paste(p_im, (0, 0), sw_mask)
    surface.image.alpha_composite(p_out, (int(round(bx2 * RENDER_SCALE)), int(round((sec_cy - 5) * RENDER_SCALE))))

    leg_rx = bx2 - 14
    t_txt1 = "当前已有"
    tw1 = _tw(t_txt1, f_leg)
    draw.text((leg_rx - tw1, _text_vcenter_y(t_txt1, f_leg, sec_cy)), t_txt1, font=f_leg, fill=TEXT_SUB)
    bx1 = leg_rx - tw1 - 17
    c_im = Image.new("RGBA", (sw_px, sh_px), (0, 0, 0, 0))
    cd = ImageDraw.Draw(c_im)
    cd.rectangle([(0, 0), (sw_px // 2, sh_px)], fill=(*xl_col, 255))
    cd.rectangle([(sw_px // 2, 0), (sw_px, sh_px)], fill=(*tl_col, 255))
    c_out = Image.new("RGBA", (sw_px, sh_px), (0, 0, 0, 0))
    c_out.paste(c_im, (0, 0), sw_mask)
    surface.image.alpha_composite(c_out, (int(round(bx1 * RENDER_SCALE)), int(round((sec_cy - 5) * RENDER_SCALE))))

    # ==================== 3. 双核圆环主卡 ====================
    y += sec_bar_h + 10
    col_gap = 14
    card_w = (INNER_W - col_gap) / 2.0

    cards_spec = [
        {
            "x": PAD,
            "title": "心力",
            "subtitle": "刷本消耗",
            "tag": xl_tag,
            "main_col": xl_col,
            "soft_col": xl_soft,
            "pill_bg": xl_pill_bg,
            "cur": xl_v,
            "max": xl_m,
            "ratio": xl_ratio,
            "preview_ratio": xl_12h_ratio,
            "th_ratio": xl_th_ratio,
            "val_str": f"{xl_v:,}",
            "max_str": f"/ {xl_m:,}",
            "pct_str": f"{xl_ratio * 100:.1f}%",
            "left_lbl": "12小时后",
            "left_val": xl_left_val,
            "left_col": xl_left_col,
            "right_lbl": "预计回满",
            "right_val": xl_right_val,
            "right_col": xl_right_col,
        },
        {
            "x": PAD + card_w + col_gap,
            "title": "体力",
            "subtitle": "日常采集制造",
            "tag": tl_tag,
            "main_col": tl_col,
            "soft_col": tl_soft,
            "pill_bg": tl_pill_bg,
            "cur": tl_v,
            "max": tl_m,
            "ratio": tl_ratio,
            "preview_ratio": tl_next_ratio,
            "th_ratio": tl_th_ratio,
            "val_str": f"{tl_v:,}",
            "max_str": f"/ {tl_m:,}",
            "pct_str": f"{tl_ratio * 100:.1f}%",
            "left_lbl": next_reset_label,
            "left_val": tl_left_val,
            "left_col": tl_left_col,
            "right_lbl": "预计回满",
            "right_val": tl_right_val,
            "right_col": tl_right_col,
        },
    ]

    for spec in cards_spec:
        cx0 = spec["x"]
        draw.rounded_rectangle(
            [(cx0, y), (cx0 + card_w, y + hero_h)],
            radius=14,
            fill=(*BG_CARD, 255),
            outline=(*BORDER_LIGHT, 255),
            width=1,
        )

        # 卡头
        draw.rounded_rectangle([(cx0 + 16, y + 17), (cx0 + 20, y + 36)], radius=2, fill=(*spec["main_col"], 255))
        f_ct = fonts.get(18, bold=True)
        draw.text((cx0 + 28, y + 14), spec["title"], font=f_ct, fill=TEXT_DARK)
        draw.text((cx0 + 28 + _tw(spec["title"], f_ct) + 8, y + 19), spec["subtitle"], font=fonts.get(12, bold=False), fill=TEXT_MUTED)

        f_tag = fonts.get(11, bold=True)
        tag_w = _tw(spec["tag"], f_tag) + 18
        _draw_pill(
            draw,
            cx0 + card_w - 16 - tag_w,
            y + 16,
            spec["tag"],
            f_tag,
            spec["pill_bg"],
            spec["main_col"],
            pad_x=9,
            height=22,
            radius=11,
        )

        # 4x 抗锯齿大圆环
        ring_cx = cx0 + card_w / 2.0
        ring_cy = y + 122
        _draw_smooth_ring(
            surface,
            ring_cx,
            ring_cy,
            radius=62,
            thickness=13,
            ratio=spec["ratio"],
            threshold_ratio=spec["th_ratio"],
            ring_color=spec["main_col"],
            preview_ratio=spec["preview_ratio"],
            preview_color=spec["soft_col"],
        )

        # 环内居中数字
        f_big = fonts.get(28, bold=True)
        vx, vy = _text_center_xy(spec["val_str"], f_big, ring_cx, ring_cy - 14)
        draw.text((vx, vy), spec["val_str"], font=f_big, fill=TEXT_DARK if spec["cur"] < spec["max"] else ALERT_MAIN)

        f_den = fonts.get(12, bold=False)
        dx, dy = _text_center_xy(spec["max_str"], f_den, ring_cx, ring_cy + 10)
        draw.text((dx, dy), spec["max_str"], font=f_den, fill=TEXT_MUTED)

        f_pct = fonts.get(11, bold=True)
        pw_p = _tw(spec["pct_str"], f_pct) + 14
        _draw_pill(
            draw,
            ring_cx - pw_p / 2.0,
            ring_cy + 21,
            spec["pct_str"],
            f_pct,
            spec["pill_bg"],
            spec["main_col"],
            pad_x=7,
            height=19,
            radius=9,
        )

        # 底部左右双格区（左：12小时后 / 明早 05:00，右：预计回满）
        box_x = cx0 + 16
        box_y = y + 206
        box_w = card_w - 32
        box_h = 54
        draw.rounded_rectangle([(box_x, box_y), (box_x + box_w, box_y + box_h)], radius=10, fill=(*BG_SUB, 255))
        mid_x = box_x + box_w / 2.0
        draw.line([(mid_x, box_y + 11), (mid_x, box_y + box_h - 11)], fill=(230, 225, 216, 255), width=1)

        f_ilbl = fonts.get(11, bold=False)
        f_ival = fonts.get(14, bold=True)
        cells = [
            (spec["left_lbl"], spec["left_val"], spec["left_col"]),
            (spec["right_lbl"], spec["right_val"], spec["right_col"]),
        ]
        for col_i, (il, iv, ic) in enumerate(cells):
            cell_cx = box_x + box_w * (0.25 if col_i == 0 else 0.75)
            lx, ly = _text_center_xy(il, f_ilbl, cell_cx, box_y + 17)
            draw.text((lx, ly), il, font=f_ilbl, fill=TEXT_MUTED)
            iv_show = _trunc(iv, f_ival, int(box_w / 2.0 - 12))
            ivx, ivy = _text_center_xy(iv_show, f_ival, cell_cx, box_y + 37)
            draw.text((ivx, ivy), iv_show, font=f_ival, fill=ic)

    # ==================== 4. 不肝（么玉）与提醒摘要栏 ====================
    y += hero_h + gap
    draw.rounded_rectangle(
        [(PAD, y), (PAD + INNER_W, y + bottom_h)],
        radius=14,
        fill=(*BG_CARD, 255),
        outline=(*BORDER_LIGHT, 255),
        width=1,
    )

    bg_sub_txt = "当前么玉"
    if isinstance(bg_ts, (int, float)) and bg_ts > 1_000_000_000:
        bg_sub_txt = f"更新于 {datetime.fromtimestamp(float(bg_ts)).strftime('%m-%d %H:%M')}"

    if remind_enabled:
        rem_mode_txt = "已开启 · 私聊" if notify_mode == "private" else "已开启 · 群聊"
        rem_col = GREEN_OK
        rem_sub = "发 /关闭提醒 可暂停"
    else:
        rem_mode_txt = "未开启"
        rem_col = TEXT_SUB
        rem_sub = "发 /开启提醒 防浪费"

    quiet_sub = f"{quiet_start_hour:02d}:00–{quiet_end_hour:02d}:00 免打扰" if quiet_enabled else "全天可提醒"

    cols3 = [
        ("不肝（么玉）", f"{bg_v:,}", bg_sub_txt, TEXT_GOLD_DARK),
        ("快满自动提醒", rem_mode_txt, rem_sub, rem_col),
        ("提醒设置", f"心力 {xinli_threshold} · 体力 {tili_threshold}", quiet_sub, TEXT_DARK),
    ]
    col3_w = INNER_W / 3.0
    for idx, (clbl, cval, csub, ccol) in enumerate(cols3):
        ccx = PAD + idx * col3_w + col3_w / 2.0
        if idx > 0:
            lx = PAD + idx * col3_w
            draw.line([(lx, y + 16), (lx, y + bottom_h - 16)], fill=(234, 229, 220, 255), width=1)
        f_cl = fonts.get(12, bold=False)
        f_cv = fonts.get(22 if idx == 0 else (17 if idx == 1 else 15), bold=True)
        f_cs = fonts.get(11, bold=False)

        x1, y1 = _text_center_xy(clbl, f_cl, ccx, y + 20)
        draw.text((x1, y1), clbl, font=f_cl, fill=TEXT_SUB)
        x2, y2 = _text_center_xy(cval, f_cv, ccx, y + 46)
        draw.text((x2, y2), cval, font=f_cv, fill=ccol)
        x3, y3 = _text_center_xy(csub, f_cs, ccx, y + 69)
        draw.text((x3, y3), csub, font=f_cs, fill=TEXT_MUTED)

    # ==================== 5. 底部同步注脚 ====================
    ts_str = base_dt.strftime("%Y-%m-%d %H:%M")
    cache_note = "缓存" if from_cache else "最新拉取"
    foot = f"燕云小助手 · 体力与心力 · 同步于 {ts_str}（{cache_note}，官方约 1 小时延迟）"
    ff = fonts.get(12, bold=False)
    fx, fy = _text_center_xy(foot, ff, CARD_W / 2.0, total_h - footer_h / 2.0)
    draw.text((fx, fy), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path
