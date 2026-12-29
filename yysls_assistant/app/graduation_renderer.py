from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from app.config import RENDERS_DIR, ensure_dirs
from app.game_configs import game_configs
from app.graduation_engine import GraduationReport, evaluate_graduation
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

# 额外辅助色
GREEN_OK = (46, 138, 96)
GREEN_BG = (234, 246, 239)
GOLD_BG = (252, 246, 234)
GOLD_BORDER = (224, 198, 146)
RED_BG = (252, 238, 236)
TEAL_ACCENT = (52, 126, 122)
TEAL_BG = (235, 245, 244)
BAR_TRACK = (232, 227, 218)


def _wrap_text(text: str, font: Any, max_w: float) -> list[str]:
    """按逻辑像素宽度自动中文折行"""
    if not text:
        return []
    lines: list[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if _tw(cur + ch, font) <= max_w:
            cur += ch
        else:
            if cur:
                lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines


def _draw_progress_ring(
    surface: _HiDPICanvas,
    cx: float,
    cy: float,
    radius: float,
    thickness: float,
    pct: float,
    ring_color: tuple[int, int, int],
) -> None:
    """在 2x 画布上使用 2x 超采样平滑绘制抗锯齿毕业率圆弧进度环"""
    s = RENDER_SCALE * 2  # 4x 物理超采样画圆环再降采样，边缘丝滑无锯齿
    box_logical = int(round((radius + thickness) * 2 + 8))
    pw = box_logical * s
    ring_im = Image.new("RGBA", (pw, pw), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring_im)

    pad = (thickness / 2.0 + 4.0) * s
    bbox = [pad, pad, pw - pad, pw - pad]
    w_px = int(round(thickness * s))

    # 底轨浅宣纸灰环
    rd.arc(bbox, start=0, end=360, fill=(230, 224, 214, 255), width=w_px)

    # 细内装饰金线
    inner_pad = (thickness + 8.0) * s
    rd.ellipse(
        [inner_pad, inner_pad, pw - inner_pad, pw - inner_pad],
        outline=(236, 228, 212, 220),
        width=max(2, s // 2),
    )

    # 进度主弧（从 12 点钟方向 -90° 顺时针绘制）
    clamped = max(0.0, min(1.0, pct / 100.0))
    sweep = clamped * 360.0
    if sweep > 0.5:
        rd.arc(bbox, start=-90, end=-90 + sweep, fill=(*ring_color, 255), width=w_px)

    # 降采样到画布物理分辨率并合成
    target_px = box_logical * RENDER_SCALE
    ring_sm = ring_im.resize((target_px, target_px), Image.Resampling.LANCZOS)
    px = int(round((cx - box_logical / 2.0) * RENDER_SCALE))
    py = int(round((cy - box_logical / 2.0) * RENDER_SCALE))
    surface.image.alpha_composite(ring_sm, (px, py))


def _draw_section_header(draw: Any, x: float, y: float, title: str, right_hint: str = "") -> None:
    """统一国风竖金条分节标题"""
    draw.rounded_rectangle([(x, y + 3), (x + 4, y + 21)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    f_t = fonts.get(16, bold=True)
    draw.text((x + 12, y), title, font=f_t, fill=TEXT_DARK)
    if right_hint:
        f_r = fonts.get(12, bold=False)
        rw = _tw(right_hint, f_r)
        draw.text((x + INNER_W - 32 - rw, y + 4), right_hint, font=f_r, fill=TEXT_MUTED)


async def render_graduation_card(
    data: dict[str, Any],
    qq_id: int,
    fetched_at: float,
    *,
    force: bool = False,
    out_path_override: Path | None = None,
) -> tuple[Path, GraduationReport]:
    """
    计算并绘制 2x 视网膜超清古风《燕云十六声》流派毕业率报告长图。
    返回: (PNG 文件路径, GraduationReport)
    若当前流派尚未接入模型，会直接抛出 UnsupportedLiupaiError。
    """
    ensure_dirs()
    await game_configs.ensure_fresh()

    report = await asyncio.to_thread(evaluate_graduation, data)
    if out_path_override is None and fetched_at > 0:
        from app.profile_cache import sync_from_graduation
        sync_from_graduation(qq_id, report, fetched_at)

    out_path = out_path_override or (RENDERS_DIR / f"grad_{qq_id}.png")
    cache_key = (
        f"{RENDER_CACHE_VER}|grad_v5|{report.liupai_key}|{qq_id}|{fetched_at:.3f}"
        if (fetched_at > 0 and out_path_override is None)
        else ""
    )
    if not force and cache_key:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached, report

    role_name = str(data.get("roleName") or "无名游侠")
    goose = int(data.get("xiuWeiKungFu") or 0) / 10000.0
    av_url = game_configs.get_avatar_url(data.get("roleAvatar"))
    kf_main = game_configs.get_kongfu(data.get("kongfuMain"))
    lp_icon_url = str(kf_main.get("liupai_pic_url") or "")

    urls: set[str] = set()
    if av_url:
        urls.add(av_url)
    if lp_icon_url:
        urls.add(lp_icon_url)
    img_map = await _fetch_cached_images(urls)

    # 预先排版动态内容以精确计算总画布高度
    f_diag = fonts.get(13, bold=False)
    diag_max_w = INNER_W - 60
    wrapped_diags: list[list[str]] = [_wrap_text(txt, f_diag, diag_max_w) for txt in report.diagnostics]
    diag_lines_total = sum(len(lines) for lines in wrapped_diags)
    diag_h = (52 + diag_lines_total * 21 + max(0, len(wrapped_diags) - 1) * 8 + 14) if wrapped_diags else 0

    # 双栏高度：左 词条收益榜（展示全部 10 条，含溢出/负收益项） / 右 待补满承音定音清单（最多 9 条）
    gains_show = report.marginal_gains[:10]
    unfin_sorted = sorted(report.unfinished_items, key=lambda it: (it["is_dingyin"], it["ratio_pct"]))
    unfin_show = unfin_sorted[:9]
    unfin_more = max(0, len(unfin_sorted) - len(unfin_show))
    dual_rows = max(len(gains_show), len(unfin_show) + (1 if unfin_more > 0 else 0), 3)
    dual_h = 56 + dual_rows * 28 + 16

    # 各模块高度规划
    header_h = 96
    hero_h = 204
    xinfa_h = 126
    bm_h = 56 + len(report.benchmark_bars) * 38 + 14
    footer_h = 44

    gap = 14
    total_h = PAD + header_h + gap + hero_h + gap + xinfa_h + gap + bm_h + gap + dual_h
    if diag_h > 0:
        total_h += gap + diag_h
    total_h += footer_h

    surface = _HiDPICanvas(CARD_W, int(total_h), (*BG_PAPER, 255))
    draw = surface.draw
    y = PAD

    # ==================== 1. 顶部墨玉名片栏 ====================
    draw.rounded_rectangle([(PAD, y), (PAD + INNER_W, y + header_h)], radius=14, fill=(*BG_INK, 255))
    # 细金边线点缀
    draw.rounded_rectangle([(PAD, y), (PAD + INNER_W, y + header_h)], radius=14, outline=(84, 74, 56, 255), width=1)

    av_size = 60
    av_x, av_y = PAD + 18, y + (header_h - av_size) // 2
    if av_url and av_url in img_map:
        surface.paste_fit(img_map[av_url], (av_x, av_y), (av_size, av_size), radius=12)
    else:
        draw.rounded_rectangle([(av_x, av_y), (av_x + av_size, av_y + av_size)], radius=12, fill=(58, 62, 70, 255))
    draw.rounded_rectangle([(av_x, av_y), (av_x + av_size, av_y + av_size)], radius=12, outline=(*TEXT_GOLD, 220), width=1)

    tx = av_x + av_size + 16
    f_name = fonts.get(22, bold=True)
    title_text = f"{role_name} · 属性毕业率"
    draw.text((tx, y + 18), _trunc(title_text, f_name, 420), font=f_name, fill=TEXT_WHITE)

    # 第二行：流派徽章 + 版本 + 双武学
    f_sub = fonts.get(13, bold=False)
    sub_y = y + 54
    tag_x = tx
    if lp_icon_url and lp_icon_url in img_map:
        surface.paste_fit(img_map[lp_icon_url], (tag_x, sub_y - 1), (20, 20), radius=4)
        tag_x += 25
    sub_desc = f"{report.liupai_full_name}  |  {report.version_label}  |  {report.main_kongfu_name} · {report.sub_kongfu_name}"
    draw.text((tag_x, sub_y), _trunc(sub_desc, f_sub, 430), font=f_sub, fill=TEXT_GOLD)

    # 右侧胶囊信息
    f_pill = fonts.get(12, bold=True)
    pills = [
        f"造诣 {goose:.3f}鹅",
        f"套装 {report.active_suit}" + (" 4件" if report.active_suit != "其他" else ""),
        f"均满度 {report.avg_ratio_pct:.1f}%",
    ]
    px_r = PAD + INNER_W - 18
    for idx, ptxt in enumerate(pills):
        pw = _tw(ptxt, f_pill) + 18
        py_i = y + 14 + idx * 25
        draw.rounded_rectangle(
            [(px_r - pw, py_i), (px_r, py_i + 20)],
            radius=10,
            fill=(52, 55, 62, 255),
            outline=(92, 86, 74, 255),
            width=1,
        )
        draw.text((px_r - pw + 9, py_i + 2), ptxt, font=f_pill, fill=(238, 224, 192))

    # ==================== 2. 核心毕业率英雄大卡 ====================
    y += header_h + gap
    draw.rounded_rectangle(
        [(PAD, y), (PAD + INNER_W, y + hero_h)],
        radius=14,
        fill=(*BG_CARD, 255),
        outline=(*BORDER_LIGHT, 255),
        width=1,
    )

    # 左侧圆弧进度环区（宽度 228）
    ring_cx = PAD + 114
    ring_cy = y + 90
    _draw_progress_ring(surface, ring_cx, ring_cy, radius=66, thickness=11, pct=report.current_grad_pct, ring_color=report.grade_color)

    # 环内主数字
    f_big = fonts.get(25, bold=True)
    pct_str = f"{report.current_grad_pct:.2f}%"
    draw.text((ring_cx - _tw(pct_str, f_big) / 2, ring_cy - 20), pct_str, font=f_big, fill=report.grade_color)

    f_tiny = fonts.get(11, bold=False)
    lbl_cur = "当前实战毕业率"
    draw.text((ring_cx - _tw(lbl_cur, f_tiny) / 2, ring_cy + 13), lbl_cur, font=f_tiny, fill=TEXT_SUB)

    # 环下方评级徽章
    badge_txt = f"{report.grade_code} · {report.grade_title}"
    f_badge = fonts.get(12, bold=True)
    bw = _tw(badge_txt, f_badge) + 22
    by = y + 168
    draw.rounded_rectangle(
        [(ring_cx - bw / 2, by), (ring_cx + bw / 2, by + 23)],
        radius=11,
        fill=(*report.grade_color, 255),
    )
    draw.text((ring_cx - _tw(badge_txt, f_badge) / 2, by + 3), badge_txt, font=f_badge, fill=TEXT_WHITE)

    # 竖分隔线
    sep_x = PAD + 228
    draw.line([(sep_x, y + 18), (sep_x, y + hero_h - 18)], fill=(*BORDER_LIGHT, 255), width=1)

    # 右侧数据面板（起始 x = sep_x + 18，总宽 = INNER_W - 228 - 34 = 490）
    rx = sep_x + 18
    rw_total = PAD + INNER_W - 18 - rx

    # 上排 3 张紧凑指标卡（ADPS / RDPS / 真气比例或金条满度）
    m_gap = 10
    m_w = (rw_total - m_gap * 2) / 3.0
    m_y = y + 16
    m_h = 74
    third_metric = (
        ("真气伤害占比", f"{report.current_zhenqi_pct:.1f}%", f"折算系数 {report.decay_k:.3f}", TEAL_ACCENT)
        if report.has_zhenqi_ratio
        else ("金词条 / 均满", f"{report.gold_count}/{report.tiaolv_count}", f"折算系数 {report.decay_k:.3f}", TEAL_ACCENT)
    )
    top_metrics = [
        ("期望秒伤 ADPS", f"{report.current_adps:,.0f}", f"100%基准 {report.benchmark_adps:,.0f}", TEXT_DARK),
        ("无拐净伤 RDPS", f"{report.current_rdps:,.0f}", "仅自拐与沧海帖", TEXT_DARK),
        third_metric,
    ]
    f_mlbl = fonts.get(11, bold=False)
    f_mval = fonts.get(20, bold=True)
    f_msub = fonts.get(11, bold=False)
    for i, (ml, mv, ms, mc) in enumerate(top_metrics):
        mx = rx + i * (m_w + m_gap)
        draw.rounded_rectangle([(mx, m_y), (mx + m_w, m_y + m_h)], radius=10, fill=(*BG_SUB, 255))
        draw.text((mx + 12, m_y + 9), ml, font=f_mlbl, fill=TEXT_SUB)
        draw.text((mx + 12, m_y + 26), mv, font=f_mval, fill=mc)
        draw.text((mx + 12, m_y + 54), ms, font=f_msub, fill=TEXT_MUTED)

    # 下排 2 张高光洞察卡（承音拉满潜力 & 竞速标准心法）
    b_gap = 12
    b_w = (rw_total - b_gap) / 2.0
    b_y = m_y + m_h + 12
    b_h = 86

    # 左：全 94% 承音 + 100% 定音潜力
    draw.rounded_rectangle(
        [(rx, b_y), (rx + b_w, b_y + b_h)],
        radius=10,
        fill=(*TEAL_BG, 255),
        outline=(184, 218, 214, 255),
        width=1,
    )
    draw.text((rx + 12, b_y + 9), "承音拉满潜力 (94%承音+满定音)", font=fonts.get(11, bold=True), fill=TEAL_ACCENT)
    f_bval = fonts.get(22, bold=True)
    f94_str = f"{report.full94_grad_pct:.2f}%"
    draw.text((rx + 12, b_y + 28), f94_str, font=f_bval, fill=TEAL_ACCENT)
    gain_str = f"+{report.full94_gain_pct:.2f}%" if report.full94_gain_pct >= 0.005 else "已满"
    gx = rx + 16 + _tw(f94_str, f_bval)
    gw = _tw(gain_str, fonts.get(11, bold=True)) + 12
    draw.rounded_rectangle([(gx, b_y + 34), (gx + gw, b_y + 52)], radius=8, fill=(*GREEN_OK, 255))
    draw.text((gx + 6, b_y + 35), gain_str, font=fonts.get(11, bold=True), fill=TEXT_WHITE)
    draw.text(
        (rx + 12, b_y + 62),
        f"满承音 ADPS {report.full94_adps:,.0f} · 待补 {len(report.unfinished_items)} 条",
        font=fonts.get(11, bold=False),
        fill=TEXT_SUB,
    )

    # 右：竞速标准心法（断石之构 + 易水歌）
    bx2 = rx + b_w + b_gap
    draw.rounded_rectangle(
        [(bx2, b_y), (bx2 + b_w, b_y + b_h)],
        radius=10,
        fill=(*GOLD_BG, 255),
        outline=(*GOLD_BORDER, 255),
        width=1,
    )
    if report.is_best_xinfa:
        draw.text((bx2 + 12, b_y + 9), _trunc(f"竞速推荐 · {report.recommended_combo_label}", fonts.get(11, bold=True), int(b_w - 20)), font=fonts.get(11, bold=True), fill=TEXT_GOLD_DARK)
        draw.text((bx2 + 12, b_y + 28), f"{report.best_full94_grad_pct:.2f}%", font=f_bval, fill=TEXT_GOLD_DARK)
        draw.text((bx2 + 12, b_y + 62), "当前已穿戴竞速推荐配置", font=fonts.get(11, bold=False), fill=TEXT_SUB)
    else:
        draw.text((bx2 + 12, b_y + 9), _trunc(f"切换推荐 ({report.recommended_combo_label})", fonts.get(11, bold=True), int(b_w - 20)), font=fonts.get(11, bold=True), fill=TEXT_GOLD_DARK)
        ds_str = f"{report.best_cur_grad_pct:.2f}%"
        draw.text((bx2 + 12, b_y + 28), ds_str, font=f_bval, fill=TEXT_GOLD_DARK)
        diff_ds = report.best_cur_grad_pct - report.current_grad_pct
        d_tag = f"{diff_ds:+.2f}%"
        dx = bx2 + 16 + _tw(ds_str, f_bval)
        dw = _tw(d_tag, fonts.get(11, bold=True)) + 12
        draw.rounded_rectangle([(dx, b_y + 34), (dx + dw, b_y + 52)], radius=8, fill=(*TEXT_GOLD_DARK, 255))
        draw.text((dx + 6, b_y + 35), d_tag, font=fonts.get(11, bold=True), fill=TEXT_WHITE)
        draw.text(
            (bx2 + 12, b_y + 62),
            f"ADPS {report.best_cur_adps:,.0f} · 满承音 {report.best_full94_grad_pct:.2f}%",
            font=fonts.get(11, bold=False),
            fill=TEXT_SUB,
        )

    # ==================== 3. 心法配装多组合横评 ====================
    y += hero_h + gap
    draw.rounded_rectangle(
        [(PAD, y), (PAD + INNER_W, y + xinfa_h)],
        radius=14,
        fill=(*BG_CARD, 255),
        outline=(*BORDER_LIGHT, 255),
        width=1,
    )
    cur_xf_hint = f"当前识别：{report.xinfa_summary}（自动联动直接会心/穿透）"
    _draw_section_header(draw, PAD + 16, y + 14, "心法 / 模式毕业率对比", cur_xf_hint)

    n_combos = max(1, len(report.xinfa_matrix))
    xc_gap = 10
    xc_w = (INNER_W - 32 - xc_gap * (n_combos - 1)) / float(n_combos)
    xc_y = y + 48
    xc_h = 64
    for idx, item in enumerate(report.xinfa_matrix):
        xx = PAD + 16 + idx * (xc_w + xc_gap)
        is_cur = item["is_current"]
        is_rec = item["is_recommended"]
        bg_c = TEAL_BG if is_cur else (GOLD_BG if is_rec else BG_SUB)
        bd_c = TEAL_ACCENT if is_cur else (GOLD_BORDER if is_rec else BORDER_LIGHT)
        draw.rounded_rectangle(
            [(xx, xc_y), (xx + xc_w, xc_y + xc_h)],
            radius=10,
            fill=(*bg_c, 255),
            outline=(*bd_c, 255),
            width=1,
        )
        draw.text((xx + 10, xc_y + 7), item["label"], font=fonts.get(12, bold=True), fill=TEXT_DARK)
        # 右上角小徽章
        badge = "当前" if is_cur else ("推荐" if is_rec else "")
        if badge:
            bf = fonts.get(10, bold=True)
            bw2 = _tw(badge, bf) + 10
            bc = TEAL_ACCENT if is_cur else TEXT_GOLD_DARK
            draw.rounded_rectangle([(xx + xc_w - bw2 - 8, xc_y + 7), (xx + xc_w - 8, xc_y + 22)], radius=6, fill=(*bc, 255))
            draw.text((xx + xc_w - bw2 - 3, xc_y + 8), badge, font=bf, fill=TEXT_WHITE)

        val_c = TEAL_ACCENT if is_cur else (TEXT_GOLD_DARK if is_rec else TEXT_DARK)
        draw.text((xx + 10, xc_y + 25), f"{item['cur_grad_pct']:.2f}%", font=fonts.get(17, bold=True), fill=val_c)
        draw.text(
            (xx + 10, xc_y + 46),
            f"满承音 {item['full94_grad_pct']:.2f}%",
            font=fonts.get(10, bold=False),
            fill=TEXT_MUTED,
        )

    # ==================== 4. 核心面板 vs 100% 理论基准对照 ====================
    y += xinfa_h + gap
    draw.rounded_rectangle(
        [(PAD, y), (PAD + INNER_W, y + bm_h)],
        radius=14,
        fill=(*BG_CARD, 255),
        outline=(*BORDER_LIGHT, 255),
        width=1,
    )
    _draw_section_header(draw, PAD + 16, y + 14, "核心属性 vs 100% 理论毕业基准", "绿≥98% · 金≥92% · 红待提升")

    by_row = y + 50
    f_bn = fonts.get(13, bold=True)
    f_bt = fonts.get(11, bold=False)
    f_bv = fonts.get(12, bold=True)
    bar_x1 = PAD + 266
    bar_x2 = PAD + INNER_W - 210
    bar_w = bar_x2 - bar_x1

    for bm_item in report.benchmark_bars:
        ratio = float(bm_item["ratio"])
        if ratio >= 0.98:
            bcol = GREEN_OK
        elif ratio >= 0.92:
            bcol = TEXT_GOLD_DARK
        else:
            bcol = TEXT_RED

        # 左侧名称与小胶囊
        draw.text((PAD + 18, by_row + 2), bm_item["name"], font=f_bn, fill=TEXT_DARK)
        tag = bm_item["tag"]
        if tag:
            tw_t = _tw(tag, f_bt) + 10
            tx_t = bar_x1 - 14 - tw_t
            draw.rounded_rectangle([(tx_t, by_row + 3), (tx_t + tw_t, by_row + 21)], radius=6, fill=(*BG_SUB, 255))
            draw.text((tx_t + 5, by_row + 4), tag, font=f_bt, fill=TEXT_SUB)

        # 中间进度条
        bar_y = by_row + 7
        draw.rounded_rectangle([(bar_x1, bar_y), (bar_x2, bar_y + 10)], radius=5, fill=(*BAR_TRACK, 255))
        fill_pct = max(0.04, min(1.0, ratio))
        fill_x2 = bar_x1 + max(10, bar_w * fill_pct)
        draw.rounded_rectangle([(bar_x1, bar_y), (fill_x2, bar_y + 10)], radius=5, fill=(*bcol, 255))

        # 右侧当前值 / 基准值
        val_txt = f"{bm_item['cur_str']} / {bm_item['bm_str']}"
        vw = _tw(val_txt, f_bv)
        draw.text((PAD + INNER_W - 18 - vw, by_row + 3), val_txt, font=f_bv, fill=bcol if ratio < 0.92 else TEXT_DARK)
        by_row += 38

    # ==================== 5. 双栏：词条收益榜 & 待补满承音/定音 ====================
    y += bm_h + gap
    col_gap = 14
    col_w = (INNER_W - col_gap) / 2.0
    lx = PAD
    rx_col = PAD + col_w + col_gap

    # 左卡片：单条满值词条边际收益榜
    draw.rounded_rectangle(
        [(lx, y), (lx + col_w, y + dual_h)],
        radius=14,
        fill=(*BG_CARD, 255),
        outline=(*BORDER_LIGHT, 255),
        width=1,
    )
    draw.rounded_rectangle([(lx + 16, y + 17), (lx + 20, y + 35)], radius=2, fill=(*TEXT_GOLD_DARK, 255))
    draw.text((lx + 28, y + 14), "120阶单条满值词条收益榜", font=fonts.get(15, bold=True), fill=TEXT_DARK)
    rh_g = "当前收益" if report.is_best_xinfa else "当前 / 推荐"
    draw.text((lx + col_w - 16 - _tw(rh_g, fonts.get(11, bold=False)), y + 17), rh_g, font=fonts.get(11, bold=False), fill=TEXT_MUTED)

    max_gain = max((abs(g["cur_gain_pct"]) for g in gains_show), default=1.0)
    max_gain = max(max_gain, 1.0)
    gy = y + 50
    for g in gains_show:
        gc = float(g["cur_gain_pct"])
        gd = float(g["ds_gain_pct"])
        st = g["status"]
        draw.text((lx + 16, gy + 2), _trunc(g["name"], fonts.get(12, bold=False), 146), font=fonts.get(12, bold=False), fill=TEXT_DARK)

        # 中间微型收益条
        mb_x1 = lx + 164
        mb_w = 78
        draw.rounded_rectangle([(mb_x1, gy + 7), (mb_x1 + mb_w, gy + 15)], radius=4, fill=(*BAR_TRACK, 255))
        if gc > 0.005:
            fw = max(6, mb_w * min(1.0, gc / max_gain))
            draw.rounded_rectangle([(mb_x1, gy + 7), (mb_x1 + fw, gy + 15)], radius=4, fill=(*TEAL_ACCENT, 255))

        if st:
            st_col = TEXT_RED if "负" in st else TEXT_MUTED
            st_w = _tw(st, fonts.get(11, bold=True))
            draw.text((lx + col_w - 16 - st_w, gy + 3), st, font=fonts.get(11, bold=True), fill=st_col)
        else:
            txt_g = f"+{gc:.2f}%" if report.is_best_xinfa else f"+{gc:.2f}% / +{gd:.2f}%"
            gw_t = _tw(txt_g, fonts.get(11, bold=True))
            draw.text((lx + col_w - 16 - gw_t, gy + 3), txt_g, font=fonts.get(11, bold=True), fill=GREEN_OK if gc >= 1.5 else TEXT_DARK)
        gy += 28

    # 右卡片：待补满承音/定音清单
    draw.rounded_rectangle(
        [(rx_col, y), (rx_col + col_w, y + dual_h)],
        radius=14,
        fill=(*BG_CARD, 255),
        outline=(*BORDER_LIGHT, 255),
        width=1,
    )
    draw.rounded_rectangle([(rx_col + 16, y + 17), (rx_col + 20, y + 35)], radius=2, fill=(*TEAL_ACCENT, 255))
    draw.text((rx_col + 28, y + 14), "待补满承音与定音清单", font=fonts.get(15, bold=True), fill=TEXT_DARK)
    cnt_hint = f"共 {len(unfin_sorted)} 条"
    draw.text((rx_col + col_w - 16 - _tw(cnt_hint, fonts.get(11, bold=False)), y + 17), cnt_hint, font=fonts.get(11, bold=False), fill=TEXT_MUTED)

    uy = y + 50
    if not unfin_show:
        ok_msg = "8件装备调律与定音均已全部拉满！"
        draw.text((rx_col + 18, uy + 24), ok_msg, font=fonts.get(13, bold=True), fill=GREEN_OK)
    else:
        for it in unfin_show:
            slot_tag = f"[{it['slot']}]"
            f_u = fonts.get(12, bold=False)
            draw.text((rx_col + 16, uy + 2), slot_tag, font=fonts.get(12, bold=True), fill=TEXT_GOLD_DARK if it["is_dingyin"] else TEAL_ACCENT)
            sx_d = rx_col + 16 + _tw(slot_tag, fonts.get(12, bold=True)) + 5
            draw.text((sx_d, uy + 2), _trunc(it["desc"], f_u, 155), font=f_u, fill=TEXT_DARK)

            pct_lbl = f"{it['ratio_pct']:.0f}% → {it['target_pct']:.0f}%"
            pcol = TEXT_RED if it["ratio_pct"] < 85 else (TEXT_GOLD_DARK if it["ratio_pct"] < 92 else TEXT_SUB)
            pw_u = _tw(pct_lbl, fonts.get(11, bold=True))
            draw.text((rx_col + col_w - 16 - pw_u, uy + 3), pct_lbl, font=fonts.get(11, bold=True), fill=pcol)
            uy += 28
        if unfin_more > 0:
            more_txt = f"另有 {unfin_more} 条接近满值的词条/定音未展开"
            draw.text((rx_col + 16, uy + 3), more_txt, font=fonts.get(11, bold=False), fill=TEXT_MUTED)

    # ==================== 6. 调律诊断建议 ====================
    y += dual_h
    if diag_h > 0:
        y += gap
        draw.rounded_rectangle(
            [(PAD, y), (PAD + INNER_W, y + diag_h)],
            radius=14,
            fill=(*GOLD_BG, 255),
            outline=(*GOLD_BORDER, 255),
            width=1,
        )
        _draw_section_header(draw, PAD + 16, y + 14, "智能调律诊断与提升建议", "基于当前面板实时推演")
        dy_t = y + 48
        for idx, lines in enumerate(wrapped_diags):
            bullet = f"{idx + 1}."
            draw.text((PAD + 18, dy_t), bullet, font=fonts.get(13, bold=True), fill=TEXT_GOLD_DARK)
            for l_i, line in enumerate(lines):
                draw.text((PAD + 38, dy_t + l_i * 21), line, font=f_diag, fill=TEXT_DARK)
            dy_t += len(lines) * 21 + 8
        y += diag_h

    # ==================== 7. 页脚 ====================
    ts_str = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M") if fetched_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · {report.liupai_full_name} {report.version_label} · 同步于 {ts_str}（本地缓存 30 分钟）"
    ff = fonts.get(12, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2, y + 14), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    if cache_key:
        _render_cache.put(out_path, cache_key)
    return out_path, report
