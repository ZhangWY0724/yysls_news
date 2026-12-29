from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import RENDERS_DIR, ensure_dirs
from app.game_configs import game_configs
from app.profile_cache import (
    RANK_DIMENSIONS,
    RANK_META,
    format_rank_gap,
    format_rank_value,
)
from app.renderer import (
    BG_CARD,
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
    TEXT_SUB,
    TEXT_WHITE,
    _HiDPICanvas,
    _fetch_cached_images,
    _render_cache,
    _trunc,
    _tw,
    fonts,
)

PAPER_BG = (243, 240, 234)
INK_BADGE = (42, 46, 54)
GOLD_LINE = (206, 174, 114)


def _find_my_rank(ranked: list[dict[str, Any]], requester_qq: int) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None]:
    for idx, item in enumerate(ranked, start=1):
        if int(item.get("qq_id") or 0) == int(requester_qq):
            prev_it = ranked[idx - 2] if idx > 1 else None
            return idx, item, prev_it
    return 0, None, None


def _entry_sig(dim: str, item: dict[str, Any]) -> str:
    if dim == "goose":
        val = str(item.get("goose_raw") or 0)
    elif dim == "fashion":
        val = f"{item.get('fashion_score')}:{item.get('fashion_name')}"
    elif dim == "explore":
        val = str(item.get("explore_score") or 0)
    elif dim == "graduation":
        val = f"{float(item.get('grad_pct') or 0):.2f}:{int(round(float(item.get('grad_adps') or 0)))}:{item.get('grad_grade')}:{item.get('grad_liupai')}"
    else:
        val = f"{item.get('recharge_sort')}:{item.get('recharge_masked')}"
    return f"{item.get('qq_id')}:{val}:{item.get('role_name')}:{item.get('club_name')}:{item.get('avatar_url')}"


def _sub_info_text(dim: str, item: dict[str, Any]) -> str:
    parts: list[str] = []
    if item.get("club_name"):
        parts.append(str(item["club_name"]))
    if item.get("school_name"):
        parts.append(str(item["school_name"]))
    if dim == "recharge":
        return "  ·  ".join(parts) or "江湖游侠"
    return "  ·  ".join(parts) or "江湖散人"


def _badge_pill_text(dim: str, item: dict[str, Any]) -> tuple[str, tuple[int, int, int], tuple[int, int, int]] | None:
    if dim == "fashion":
        fn = str(item.get("fashion_name") or "").strip()
        return (fn or "外观风华", (250, 236, 242), (160, 74, 112))
    if dim == "graduation":
        grade = str(item.get("grad_grade") or "").strip()
        lp = str(item.get("grad_liupai") or item.get("liupai") or "").strip()
        txt = f"{grade} · {lp}" if grade and lp else (lp or grade or "未评级")
        return (txt, (232, 241, 250), (54, 98, 148))
    if dim == "explore":
        return ("八域总览", (230, 244, 241), (40, 122, 110))
    if dim == "recharge":
        return None
    return (str(item.get("liupai") or "无流派"), (244, 237, 224), TEXT_GOLD_DARK)


async def render_top_overview_card(
    boards: dict[str, list[dict[str, Any]]],
    requester_qq: int,
    generated_at: float,
    out_name: str | None = None,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》江湖风云录 · 五榜总览图（显示每个维度第 1 名 + 底部本人五榜速览）。"""
    await game_configs.ensure_fresh()
    ensure_dirs()

    out_path = RENDERS_DIR / (out_name or f"top_overview_{requester_qq}.png")
    sig_parts = []
    for dim in RANK_DIMENSIONS:
        ranked = boards.get(dim) or []
        top_sig = _entry_sig(dim, ranked[0]) if ranked else "empty"
        my_rk, my_it, _ = _find_my_rank(ranked, requester_qq)
        sig_parts.append(f"{dim}={len(ranked)}|{top_sig}|me={my_rk}:{_entry_sig(dim, my_it) if my_it else ''}")
    sig_hash = hashlib.md5("||".join(sig_parts).encode("utf-8")).hexdigest()[:16]
    cache_key = f"{RENDER_CACHE_VER}|top_all_v2|{requester_qq}|{sig_hash}"
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    # 收集榜首头像与武学图标
    urls: set[str] = set()
    for dim in RANK_DIMENSIONS:
        ranked = boards.get(dim) or []
        if ranked:
            it = ranked[0]
            if it.get("avatar_url"):
                urls.add(str(it["avatar_url"]))
            if dim == "goose":
                for k in ("icon1_url", "icon2_url"):
                    if it.get(k):
                        urls.add(str(it[k]))
    imgs = await _fetch_cached_images(urls)

    # 布局参数（5 行横向冠军卡）
    header_h = 92
    card_h = 92
    card_gap = 12
    cards_area_h = len(RANK_DIMENSIONS) * card_h + (len(RANK_DIMENSIONS) - 1) * card_gap
    my_box_h = 114
    total_h = PAD + header_h + 14 + cards_area_h + 16 + my_box_h + 44

    surface = _HiDPICanvas(CARD_W, total_h, (*PAPER_BG, 255))
    draw = surface.draw

    # 1. 顶部墨金标题栏
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    draw.rounded_rectangle([(PAD + 18, y + 20), (PAD + 23, y + 70)], radius=3, fill=(*TEXT_GOLD, 255))
    draw.text((PAD + 34, y + 17), "江湖风云录 · 五榜总览", font=fonts.get(25, bold=True), fill=TEXT_WHITE)
    draw.text(
        (PAD + 34, y + 53),
        "造诣 · 风华 · 探索 · 毕业 · 累充  各榜榜首一览",
        font=fonts.get(14, bold=False),
        fill=(182, 186, 196),
    )

    total_unique = len({int(it["qq_id"]) for rs in boards.values() for it in rs})
    tip_pill = f"共 {total_unique} 位游侠"
    tf = fonts.get(14, bold=True)
    tw_p = int(_tw(tip_pill, tf)) + 24
    draw.rounded_rectangle(
        [(CARD_W - PAD - 18 - tw_p, y + 29), (CARD_W - PAD - 18, y + 61)],
        radius=16,
        fill=(54, 58, 66, 255),
        outline=(212, 178, 110, 175),
        width=1,
    )
    draw.text((CARD_W - PAD - 18 - tw_p + 12, y + 36), tip_pill, font=tf, fill=TEXT_GOLD)

    # 2. 五张横向榜首卡片
    y += header_h + 14
    for dim in RANK_DIMENSIONS:
        meta = RANK_META[dim]
        accent = meta["accent"]
        bg_tint = meta["bg_tint"]
        ranked = boards.get(dim) or []
        champ = ranked[0] if ranked else None

        cx1, cy1 = PAD, y
        cx2, cy2 = CARD_W - PAD, y + card_h
        draw.rounded_rectangle(
            [(cx1, cy1), (cx2, cy2)],
            radius=14,
            fill=(*BG_CARD, 255),
            outline=(*BORDER_LIGHT, 255),
            width=1,
        )
        # 左侧维度色块区
        left_w = 132
        draw.rounded_rectangle([(cx1, cy1), (cx1 + left_w, cy2)], radius=14, fill=(*bg_tint, 255))
        draw.rectangle([(cx1 + left_w - 14, cy1), (cx1 + left_w, cy2)], fill=(*bg_tint, 255))
        draw.rounded_rectangle([(cx1, cy1 + 14), (cx1 + 5, cy2 - 14)], radius=2, fill=(*accent, 255))

        t_f = fonts.get(17, bold=True)
        draw.text((cx1 + 18, cy1 + 18), meta["short_title"], font=t_f, fill=accent)
        # NO.1 小徽章
        no1_f = fonts.get(11, bold=True)
        no1_w = int(_tw("NO.1", no1_f)) + 12
        draw.rounded_rectangle([(cx1 + 18, cy1 + 48), (cx1 + 18 + no1_w, cy1 + 66)], radius=9, fill=(*accent, 255))
        draw.text((cx1 + 24, cy1 + 49), "NO.1", font=no1_f, fill=TEXT_WHITE)
        cnt_s = f"{len(ranked)}人"
        draw.text((cx1 + 18 + no1_w + 8, cy1 + 50), cnt_s, font=fonts.get(11, bold=False), fill=TEXT_SUB)

        draw.line([(cx1 + left_w, cy1 + 10), (cx1 + left_w, cy2 - 10)], fill=(236, 232, 224, 255), width=1)

        if champ is None:
            draw.text((cx1 + left_w + 22, cy1 + 26), "暂无上榜数据", font=fonts.get(17, bold=True), fill=TEXT_MUTED)
            hint_empty = (
                "需先网易大神 /扫码绑定 并查询 /充值"
                if dim == "recharge"
                else "绑定并同步一次角色数据即可抢占榜首"
            )
            draw.text((cx1 + left_w + 22, cy1 + 54), hint_empty, font=fonts.get(13, bold=False), fill=TEXT_MUTED)
        else:
            # 头像
            av_s = 56
            av_x = cx1 + left_w + 18
            av_y = cy1 + (card_h - av_s) // 2
            av_im = imgs.get(str(champ.get("avatar_url") or ""))
            if av_im is not None:
                surface.paste_fit(av_im, (av_x, av_y), (av_s, av_s), radius=10)
            else:
                draw.rounded_rectangle([(av_x, av_y), (av_x + av_s, av_y + av_s)], radius=10, fill=(214, 210, 202, 255))

            # 昵称 + 副信息 + 维度特色标签胶囊（累充榜不展示冗余胶囊，垂直居中更清爽）
            nx = av_x + av_s + 14
            pill_info = _badge_pill_text(dim, champ)
            if pill_info is not None:
                nf = fonts.get(19, bold=True)
                nm_txt = _trunc(str(champ.get("role_name") or "无名游侠"), nf, 230)
                draw.text((nx, cy1 + 17), nm_txt, font=nf, fill=TEXT_DARK)
                sub_txt = _trunc(_sub_info_text(dim, champ), fonts.get(12, bold=False), 240)
                draw.text((nx, cy1 + 45), sub_txt, font=fonts.get(12, bold=False), fill=TEXT_SUB)
                p_txt, p_bg, p_fg = pill_info
                pf = fonts.get(11, bold=True)
                p_s = _trunc(p_txt, pf, 160)
                pw = int(_tw(p_s, pf)) + 14
                draw.rounded_rectangle([(nx, cy1 + 65), (nx + pw, cy1 + 83)], radius=9, fill=(*p_bg, 255))
                draw.text((nx + 7, cy1 + 66), p_s, font=pf, fill=p_fg)
            else:
                nf = fonts.get(20, bold=True)
                nm_txt = _trunc(str(champ.get("role_name") or "无名游侠"), nf, 260)
                draw.text((nx, cy1 + 22), nm_txt, font=nf, fill=TEXT_DARK)
                sub_txt = _trunc(_sub_info_text(dim, champ), fonts.get(13, bold=False), 260)
                draw.text((nx, cy1 + 52), sub_txt, font=fonts.get(13, bold=False), fill=TEXT_SUB)

            # 造诣榜冠军附加双武学小图标（放值左侧留白区）
            if dim == "goose":
                ic_s = 30
                ic_y = cy1 + (card_h - ic_s) // 2
                ic2_x = cx2 - 205
                ic1_x = ic2_x - ic_s - 5
                for ix, ikey in ((ic1_x, "icon1_url"), (ic2_x, "icon2_url")):
                    if champ.get(ikey):
                        draw.rounded_rectangle(
                            [(ix, ic_y), (ix + ic_s, ic_y + ic_s)],
                            radius=7,
                            fill=(*INK_BADGE, 255),
                            outline=(*GOLD_LINE, 160),
                            width=1,
                        )
                        kim = imgs.get(str(champ[ikey]))
                        if kim is not None:
                            surface.paste_resize(kim, (ix + 3, ic_y + 3), (ic_s - 6, ic_s - 6))

            # 右侧榜首数值 + 分榜指令提示
            val_txt = format_rank_value(dim, champ)
            vf = fonts.get(23, bold=True)
            vw = _tw(val_txt, vf)
            draw.text((cx2 - 20 - vw, cy1 + 22), val_txt, font=vf, fill=accent)

            cmd_s = f"发 {meta['cmd_hint']} 查看详情 →"
            cf = fonts.get(12, bold=False)
            draw.text((cx2 - 20 - _tw(cmd_s, cf), cy1 + 57), cmd_s, font=cf, fill=TEXT_MUTED)

        y += card_h + card_gap

    # 3. 底部「我的五榜速览」卡片
    y += 4
    draw.rounded_rectangle(
        [(PAD, y), (CARD_W - PAD, y + my_box_h)],
        radius=14,
        fill=(252, 248, 240, 255),
        outline=(*GOLD_LINE, 235),
        width=2,
    )
    draw.text((PAD + 20, y + 11), "我的五榜名次速览", font=fonts.get(14, bold=True), fill=TEXT_GOLD_DARK)
    tip_r = "点击/发送分榜指令查看 TOP 10 与追赶差距"
    draw.text((CARD_W - PAD - 20 - _tw(tip_r, fonts.get(12, bold=False)), y + 13), tip_r, font=fonts.get(12, bold=False), fill=TEXT_MUTED)
    draw.line([(PAD + 16, y + 36), (CARD_W - PAD - 16, y + 36)], fill=(236, 226, 206, 255), width=1)

    col_w = INNER_W / float(len(RANK_DIMENSIONS))
    for i, dim in enumerate(RANK_DIMENSIONS):
        meta = RANK_META[dim]
        ranked = boards.get(dim) or []
        my_rk, my_it, _ = _find_my_rank(ranked, requester_qq)
        cell_cx = PAD + i * col_w + col_w / 2.0
        if i > 0:
            lx = PAD + i * col_w
            draw.line([(lx, y + 46), (lx, y + my_box_h - 14)], fill=(232, 222, 202, 255), width=1)

        lf = fonts.get(12, bold=True)
        draw.text((cell_cx - _tw(meta["short_title"], lf) / 2.0, y + 44), meta["short_title"], font=lf, fill=TEXT_SUB)
        if my_it is not None and my_rk > 0:
            rf = fonts.get(19, bold=True)
            r_txt = f"#{my_rk}"
            r_col = meta["accent"] if my_rk <= 3 else TEXT_DARK
            draw.text((cell_cx - _tw(r_txt, rf) / 2.0, y + 61), r_txt, font=rf, fill=r_col)
            vf_s = fonts.get(11, bold=False)
            v_txt = format_rank_value(dim, my_it)
            draw.text((cell_cx - _tw(v_txt, vf_s) / 2.0, y + 87), v_txt, font=vf_s, fill=TEXT_MUTED)
        else:
            nf_u = fonts.get(14, bold=True)
            u_txt = "未上榜"
            draw.text((cell_cx - _tw(u_txt, nf_u) / 2.0, y + 64), u_txt, font=nf_u, fill=TEXT_MUTED)
            sub_u = "需大神/充值" if dim == "recharge" else "需绑定同步"
            sf_u = fonts.get(10, bold=False)
            draw.text((cell_cx - _tw(sub_u, sf_u) / 2.0, y + 88), sub_u, font=sf_u, fill=TEXT_MUTED)

    ts_str = datetime.fromtimestamp(generated_at).strftime("%Y-%m-%d %H:%M") if generated_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · 五榜总览 · {ts_str}"
    ff = fonts.get(12, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2.0, total_h - 29), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path


async def render_rank_card(
    dimension: str,
    entries: list[dict[str, Any]],
    requester_qq: int,
    generated_at: float,
    out_name: str | None = None,
    force: bool = False,
) -> Path:
    """绘制 2x 超清《燕云十六声》单维度分榜 TOP 10 + 底部我的排名卡片。"""
    await game_configs.ensure_fresh()
    ensure_dirs()

    meta = RANK_META[dimension]
    accent = meta["accent"]
    out_path = RENDERS_DIR / (out_name or f"top_{dimension}_{requester_qq}.png")

    sig_src = "|".join(_entry_sig(dimension, it) for it in entries)
    sig_hash = hashlib.md5(sig_src.encode("utf-8")).hexdigest()[:16]
    cache_key = f"{RENDER_CACHE_VER}|rank_v3|{dimension}|{requester_qq}|{sig_hash}"
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    total_count = len(entries)
    top10 = entries[:10]
    my_rank, my_entry, prev_entry = _find_my_rank(entries, requester_qq)

    urls: set[str] = set()
    need_items = list(top10) + ([my_entry] if my_entry else [])
    for it in need_items:
        if it.get("avatar_url"):
            urls.add(str(it["avatar_url"]))
        if dimension == "goose":
            for k in ("icon1_url", "icon2_url"):
                if it.get(k):
                    urls.add(str(it[k]))
    imgs = await _fetch_cached_images(urls)

    header_h = 88
    list_head_h = 44
    row_h = 72
    rows_n = max(1, len(top10))
    list_box_h = list_head_h + rows_n * row_h + 12
    my_box_h = 104
    total_h = PAD + header_h + 14 + list_box_h + 14 + my_box_h + 44

    surface = _HiDPICanvas(CARD_W, total_h, (*PAPER_BG, 255))
    draw = surface.draw

    # 1. 顶部墨金标题栏
    y = PAD
    draw.rounded_rectangle([(PAD, y), (CARD_W - PAD, y + header_h)], radius=14, fill=(*BG_INK, 255))
    draw.rounded_rectangle([(PAD + 18, y + 20), (PAD + 23, y + 66)], radius=3, fill=(*accent, 255))
    draw.text((PAD + 34, y + 16), f"燕云十六声 · {meta['title']} TOP 10", font=fonts.get(24, bold=True), fill=TEXT_WHITE)
    draw.text((PAD + 34, y + 51), meta["subtitle"], font=fonts.get(13, bold=False), fill=(182, 186, 196))

    cnt_pill = f"共 {total_count} 位游侠上榜"
    cf = fonts.get(15, bold=True)
    cw = int(_tw(cnt_pill, cf)) + 24
    draw.rounded_rectangle(
        [(CARD_W - PAD - 18 - cw, y + 26), (CARD_W - PAD - 18, y + 60)],
        radius=17,
        fill=(54, 58, 66, 255),
        outline=(*accent, 190),
        width=1,
    )
    draw.text((CARD_W - PAD - 18 - cw + 12, y + 32), cnt_pill, font=cf, fill=TEXT_GOLD if dimension == "goose" else (246, 238, 224))

    # 2. TOP 10 主榜单卡片
    y += header_h + 14
    draw.rounded_rectangle(
        [(PAD, y), (CARD_W - PAD, y + list_box_h)],
        radius=14,
        fill=(*BG_CARD, 255),
        outline=(*BORDER_LIGHT, 255),
        width=1,
    )

    hf = fonts.get(13, bold=True)
    col_mid_lbl = {
        "goose": "当前流派",
        "fashion": "风华称号",
        "explore": "探索说明",
        "graduation": "流派 / 评级",
        "recharge": "",
    }.get(dimension, "信息")
    draw.text((PAD + 22, y + 14), "排名", font=hf, fill=TEXT_MUTED)
    draw.text((PAD + 84, y + 14), "游侠 / 百业", font=hf, fill=TEXT_MUTED)
    if dimension == "graduation":
        draw.text((PAD + 362, y + 14), col_mid_lbl, font=hf, fill=TEXT_MUTED)
        dps_h = "期望DPS"
        draw.text((CARD_W - PAD - 134 - _tw(dps_h, hf), y + 14), dps_h, font=hf, fill=TEXT_MUTED)
    elif col_mid_lbl:
        draw.text((PAD + 418, y + 14), col_mid_lbl, font=hf, fill=TEXT_MUTED)
    draw.text((CARD_W - PAD - 22 - _tw(meta["col_label"], hf), y + 14), meta["col_label"], font=hf, fill=TEXT_MUTED)
    draw.line([(PAD + 16, y + list_head_h), (CARD_W - PAD - 16, y + list_head_h)], fill=(234, 229, 220, 255), width=1)

    def draw_rank_row(row_y: int, rank_no: int, item: dict[str, Any], *, is_me_highlight: bool = False, skip_bg: bool = False) -> None:
        rx1, rx2 = PAD + 10, CARD_W - PAD - 10
        ry1, ry2 = row_y + 4, row_y + row_h - 4
        if not skip_bg:
            row_bg: tuple[int, int, int, int] | None = None
            if rank_no == 1:
                row_bg = (*meta["bg_tint"], 255)
            elif rank_no == 2:
                row_bg = (245, 247, 250, 255)
            elif rank_no == 3:
                row_bg = (251, 245, 239, 255)
            elif is_me_highlight:
                row_bg = (249, 245, 236, 255)
            if row_bg is not None:
                ol = (*accent, 140) if rank_no == 1 else ((224, 198, 144, 255) if is_me_highlight else None)
                draw.rounded_rectangle([(rx1, ry1), (rx2, ry2)], radius=10, fill=row_bg, outline=ol, width=1)

        badge_cx = PAD + 36
        badge_cy = row_y + row_h // 2
        if rank_no in (1, 2, 3):
            medal_colors = {
                1: ((212, 160, 44, 255), (255, 250, 235)),
                2: ((146, 158, 174, 255), (255, 255, 255)),
                3: ((186, 122, 74, 255), (255, 248, 240)),
            }
            m_bg, m_fg = medal_colors[rank_no]
            draw.ellipse([(badge_cx - 16, badge_cy - 16), (badge_cx + 16, badge_cy + 16)], fill=m_bg)
            rf = fonts.get(17, bold=True)
            rs = str(rank_no)
            draw.text((badge_cx - _tw(rs, rf) / 2.0, badge_cy - 11), rs, font=rf, fill=m_fg)
        else:
            rf = fonts.get(17, bold=True)
            rs = str(rank_no)
            draw.text((badge_cx - _tw(rs, rf) / 2.0, badge_cy - 11), rs, font=rf, fill=TEXT_SUB)

        av_s = 46
        av_x = PAD + 74
        av_y = row_y + (row_h - av_s) // 2
        av_im = imgs.get(str(item.get("avatar_url") or ""))
        if av_im is not None:
            surface.paste_fit(av_im, (av_x, av_y), (av_s, av_s), radius=9)
        else:
            draw.rounded_rectangle([(av_x, av_y), (av_x + av_s, av_y + av_s)], radius=9, fill=(210, 206, 198, 255))

        name_x = av_x + av_s + 12
        name_max_w = 216 if dimension == "graduation" else 270
        nf = fonts.get(17, bold=True)
        rname = _trunc(str(item.get("role_name") or "无名游侠"), nf, name_max_w)
        draw.text((name_x, row_y + 13), rname, font=nf, fill=TEXT_DARK)
        draw.text(
            (name_x, row_y + 39),
            _trunc(_sub_info_text(dimension, item), fonts.get(13, bold=False), name_max_w),
            font=fonts.get(13, bold=False),
            fill=TEXT_SUB,
        )

        # 中间维度专属栏
        if dimension == "goose":
            ic_s = 36
            ic_y = row_y + (row_h - ic_s) // 2
            ic1_x = PAD + 414
            ic2_x = ic1_x + ic_s + 6
            for ix, ikey in ((ic1_x, "icon1_url"), (ic2_x, "icon2_url")):
                draw.rounded_rectangle([(ix, ic_y), (ix + ic_s, ic_y + ic_s)], radius=8, fill=(*INK_BADGE, 255), outline=(*GOLD_LINE, 165), width=1)
                k_im = imgs.get(str(item.get(ikey) or ""))
                if k_im is not None:
                    surface.paste_resize(k_im, (ix + 4, ic_y + 4), (ic_s - 8, ic_s - 8))
            lp_x = ic2_x + ic_s + 10
            lpf = fonts.get(13, bold=True)
            lp_s = _trunc(str(item.get("liupai") or "无流派"), lpf, 108)
            lp_w = int(_tw(lp_s, lpf)) + 16
            lp_y = row_y + (row_h - 26) // 2
            draw.rounded_rectangle([(lp_x, lp_y), (lp_x + lp_w, lp_y + 26)], radius=13, fill=(244, 237, 224, 255))
            draw.text((lp_x + 8, lp_y + 4), lp_s, font=lpf, fill=TEXT_GOLD_DARK)
        elif dimension == "graduation":
            pill_info = _badge_pill_text(dimension, item)
            if pill_info is not None:
                p_txt, p_bg, p_fg = pill_info
                lpf = fonts.get(13, bold=True)
                p_s = _trunc(p_txt, lpf, 132)
                p_w = int(_tw(p_s, lpf)) + 16
                p_x = PAD + 362
                p_y = row_y + (row_h - 28) // 2
                draw.rounded_rectangle([(p_x, p_y), (p_x + p_w, p_y + 28)], radius=14, fill=(*p_bg, 255))
                draw.text((p_x + 8, p_y + 5), p_s, font=lpf, fill=p_fg)
            adps_val = float(item.get("grad_adps") or 0.0)
            adps_txt = f"{adps_val:,.0f}" if adps_val > 0 else "--"
            df_adps = fonts.get(17, bold=True)
            draw.text((CARD_W - PAD - 134 - _tw(adps_txt, df_adps), row_y + 24), adps_txt, font=df_adps, fill=TEXT_DARK if adps_val > 0 else TEXT_MUTED)
        else:
            pill_info = _badge_pill_text(dimension, item)
            if pill_info is not None:
                p_txt, p_bg, p_fg = pill_info
                lpf = fonts.get(13, bold=True)
                p_s = _trunc(p_txt, lpf, 170)
                p_w = int(_tw(p_s, lpf)) + 18
                p_x = PAD + 414
                p_y = row_y + (row_h - 28) // 2
                draw.rounded_rectangle([(p_x, p_y), (p_x + p_w, p_y + 28)], radius=14, fill=(*p_bg, 255))
                draw.text((p_x + 9, p_y + 5), p_s, font=lpf, fill=p_fg)

        val_txt = format_rank_value(dimension, item)
        vf = fonts.get(20, bold=True)
        v_col = accent if rank_no <= 3 else TEXT_DARK
        draw.text((CARD_W - PAD - 22 - _tw(val_txt, vf), row_y + 22), val_txt, font=vf, fill=v_col)

    if not top10:
        empty_txt = "暂无符合条件的上榜游侠"
        draw.text((CARD_W // 2 - _tw(empty_txt, fonts.get(16, bold=False)) / 2, y + list_head_h + 24), empty_txt, font=fonts.get(16, bold=False), fill=TEXT_MUTED)
    else:
        for idx, item in enumerate(top10, start=1):
            ry = y + list_head_h + 4 + (idx - 1) * row_h
            draw_rank_row(ry, idx, item, is_me_highlight=(int(item.get("qq_id") or 0) == int(requester_qq)))
            if idx < len(top10):
                draw.line([(PAD + 24, ry + row_h), (CARD_W - PAD - 24, ry + row_h)], fill=(241, 238, 232, 255), width=1)

    # 3. 底部独立「我的当前排名」卡片
    y += list_box_h + 14
    draw.rounded_rectangle(
        [(PAD, y), (CARD_W - PAD, y + my_box_h)],
        radius=14,
        fill=(252, 248, 240, 255),
        outline=(*GOLD_LINE, 235),
        width=2,
    )
    if my_entry is not None and my_rank > 0:
        diff_parts = [f"我的排名：第 {my_rank} 名 / 共 {total_count} 人"]
        if dimension == "recharge":
            if my_rank == 1:
                diff_parts.append("稳居榜首")
        elif my_rank == 1:
            diff_parts.append("独步武林 · 稳居榜首")
        elif my_rank == 11 and prev_entry is not None:
            diff_parts.append(f"距前十（第10名）仅差 {format_rank_gap(dimension, prev_entry, my_entry)}")
        elif prev_entry is not None:
            diff_parts.append(f"距上一名差 {format_rank_gap(dimension, prev_entry, my_entry)}")
            if my_rank > 11 and len(top10) >= 10:
                diff_parts.append(f"距前十差 {format_rank_gap(dimension, top10[9], my_entry)}")
        top_hint = "   ·   ".join(diff_parts)
        draw.text((PAD + 20, y + 10), top_hint, font=fonts.get(13, bold=True), fill=accent)
        draw.line([(PAD + 16, y + 32), (CARD_W - PAD - 16, y + 32)], fill=(236, 226, 206, 255), width=1)
        draw_rank_row(y + 32, my_rank, my_entry, skip_bg=True)
    else:
        draw.text((PAD + 24, y + 26), "我的当前排名：尚未上榜", font=fonts.get(18, bold=True), fill=TEXT_DARK)
        if dimension == "recharge":
            tip = "累计充值来自网易大神，请私聊发送 /扫码绑定 后等待自动同步或查询一次 /充值 即可上榜。"
        elif dimension == "graduation":
            tip = "请先私聊 /扫码绑定 并同步一次角色数据（需为已支持的 13 大流派之一）。"
        else:
            tip = "你尚未绑定角色或暂无数据快照，私聊机器人发送 /扫码绑定 即可加入排行！"
        draw.text((PAD + 24, y + 58), tip, font=fonts.get(13, bold=False), fill=TEXT_SUB)

    ts_str = datetime.fromtimestamp(generated_at).strftime("%Y-%m-%d %H:%M") if generated_at else datetime.now().strftime("%Y-%m-%d %H:%M")
    foot = f"燕云小助手 · {meta['title']} TOP 10 · 发 /top 返回五榜总览 · 生成于 {ts_str}"
    ff = fonts.get(12, bold=False)
    draw.text(((CARD_W - _tw(foot, ff)) / 2.0, total_h - 30), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path
