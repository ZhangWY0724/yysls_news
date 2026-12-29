from __future__ import annotations

import hashlib
import math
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

BAIYE_RENDER_VER = "baiye_2x_v6_ds"
BAIYE_W = 880
BAIYE_PAD = 24
BAIYE_INNER_W = BAIYE_W - BAIYE_PAD * 2
BAIYE_MAX_CAPACITY = 100
BAIYE_FORMAL_CAP = 80
BAIYE_APPRENTICE_CAP = 20
LOW_LIVENESS_THRESHOLD = 1000  # 低于 1000 活跃度标红提醒

# 职位徽章视觉风格：(背景 RGB, 文字 RGB, 边框 RGB)
POST_BADGE_STYLES: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
    "社长": ((184, 58, 52), (255, 248, 242), (160, 46, 42)),
    "副社长": ((176, 126, 36), (255, 250, 240), (154, 108, 28)),
    "指挥": ((45, 118, 186), (245, 250, 255), (38, 102, 164)),
    "自定义": ((64, 118, 110), (244, 252, 250), (54, 102, 95)),
    "半步演员": ((174, 108, 52), (255, 250, 244), (152, 92, 44)),
    "学徒": ((232, 238, 244), (92, 110, 128), (210, 220, 230)),
    "社众": ((240, 238, 232), (126, 124, 118), (222, 218, 210)),
}

SELF_ROW_BG = (254, 247, 228)
SELF_ROW_ACCENT = (196, 146, 48)


def _parse_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _fmt_wan(val: int) -> str:
    if val >= 10000:
        return f"{val / 10000.0:.1f}万"
    return f"{val:,}"


# 正副管理称呼集合（兼容不同百业类型：社长/社主/阁主/堂主/帮主/盟主/寨主等）
PRESIDENT_TITLES = ("社长", "社主", "阁主", "堂主", "帮主", "盟主", "寨主")
DEPUTY_TITLES = ("副社长", "副社主", "副阁主", "副堂主", "副帮主", "副盟主", "副寨主")


def _resolve_post_style(post_name: str) -> tuple[str, str]:
    p = str(post_name or "").strip()
    if not p:
        return "", ""
    if p in PRESIDENT_TITLES:
        return p, "社长"
    if p in DEPUTY_TITLES:
        return p, "副社长"
    if p in POST_BADGE_STYLES:
        return p, p
    return p, "自定义"


def _resolve_liupai_short_from_ids(main_id: Any, sub_id: Any) -> str:
    main_info = game_configs.get_kongfu(main_id)
    sub_info = game_configs.get_kongfu(sub_id)
    m_lp = str(main_info.get("liupai_name") or "").strip()
    s_lp = str(sub_info.get("liupai_name") or "").strip()
    if m_lp and s_lp:
        return m_lp if m_lp == s_lp else f"{m_lp}/{s_lp}"
    return m_lp or s_lp or "-"


def _normalize_club_data(raw: dict[str, Any]) -> dict[str, Any]:
    """统一标准化网易大神 clubInfo 数据结构（同时兼容旧小程序数据）。"""
    is_ds = isinstance(raw.get("roster"), list)
    club_name = str(raw.get("clubName") or "未知百业").strip()
    club_number = str(raw.get("clubNumber") or raw.get("clubNumberId") or "-").strip()
    club_level = _parse_int(raw.get("clubLevel") if is_ds else raw.get("level"), 0)
    club_type = str(raw.get("clubType") or "").strip()
    total_fund = _parse_int(raw.get("totalFund"), 0)
    daily_fund = _parse_int(raw.get("dailyFund"), 0)
    club_liveness = _parse_int(raw.get("liveness"), 0)
    club_fame = _parse_int(raw.get("fame"), 0)

    icon_info = raw.get("clubIcon") or raw.get("iconInfo") or {}
    flag_text = str(icon_info.get("text") or (club_name[0] if club_name else "业")).strip()[:2]

    notice_obj = raw.get("clubNotice") if isinstance(raw.get("clubNotice"), dict) else {}
    notice_msg = str(notice_obj.get("msg") or "").strip()

    members: list[dict[str, Any]] = []
    if is_ds:
        for item in raw.get("roster") or []:
            if not isinstance(item, dict):
                continue
            post_str = str(item.get("post") or "").strip()
            members.append(
                {
                    "roleId": str(item.get("roleId") or ""),
                    "nickname": str(item.get("roleName") or "无名游侠"),
                    "avatarId": item.get("avatarId"),
                    "post": post_str,
                    "is_apprentice": post_str == "学徒",
                    "kf": _parse_int(item.get("gooseNum"), 0),
                    "liveness": _parse_int(item.get("liveness"), 0),
                    "kongfuMain": item.get("kongfuMain"),
                    "kongfuSub": item.get("kongfuSub"),
                }
            )
    else:
        for item in raw.get("memberList") or []:
            if not isinstance(item, dict):
                continue
            raw_posts = item.get("post") or []
            pids = {_parse_int(x) for x in raw_posts}
            custom_map = item.get("customPosts") if isinstance(item.get("customPosts"), dict) else {}
            if 1 in pids:
                post_str = "社长"
            elif 2 in pids:
                post_str = "副社长"
            elif 5 in pids:
                post_str = "指挥"
            elif custom_map:
                post_str = str(next(iter(custom_map.values())) or "")
            elif 4 in pids:
                post_str = "学徒"
            else:
                post_str = "社众"
            kf_obj = item.get("kongfu") if isinstance(item.get("kongfu"), dict) else {}
            members.append(
                {
                    "roleId": str(item.get("roleId") or ""),
                    "nickname": str(item.get("nickname") or "无名游侠"),
                    "avatarId": item.get("roleIcon"),
                    "post": post_str,
                    "is_apprentice": (4 in pids),
                    "kf": _parse_int(item.get("maxXiuweiKungfu"), 0),
                    "liveness": _parse_int(item.get("liveness"), 0),
                    "kongfuMain": kf_obj.get("kongfuMain"),
                    "kongfuSub": kf_obj.get("kongfuSub"),
                }
            )

    # 严格按本周活跃度降序排序（同活跃度按造诣降序）
    members.sort(key=lambda m: (m["liveness"], m["kf"]), reverse=True)

    apprentice_cnt = _parse_int(raw.get("apprenticeNum"), sum(1 for m in members if m["is_apprentice"]))
    member_num = _parse_int(raw.get("memberNum"), len(members)) or len(members)
    formal_cnt = max(0, member_num - apprentice_cnt)

    # 社长/社主 与 副社长/副社主 列表
    leaders: list[dict[str, Any]] = []
    for group_titles, style_key in ((PRESIDENT_TITLES, "社长"), (DEPUTY_TITLES, "副社长")):
        for m in members:
            if m["post"] in group_titles:
                leaders.append(
                    {
                        "title": m["post"],
                        "style_key": style_key,
                        "role_id": m["roleId"],
                        "nickname": m["nickname"],
                        "avatar_url": game_configs.get_avatar_url(m["avatarId"]),
                        "kf": m["kf"],
                        "liveness": m["liveness"],
                        "liupai_short": _resolve_liupai_short_from_ids(m["kongfuMain"], m["kongfuSub"]),
                    }
                )

    return {
        "clubId": str(raw.get("clubId") or ""),
        "clubName": club_name,
        "clubNumber": club_number,
        "clubLevel": club_level,
        "clubType": club_type,
        "totalFund": total_fund,
        "dailyFund": daily_fund,
        "clubLiveness": club_liveness,
        "clubFame": club_fame,
        "flagText": flag_text,
        "noticeMsg": notice_msg,
        "memberNum": member_num,
        "formalCnt": formal_cnt,
        "apprenticeCnt": apprentice_cnt,
        "members": members,
        "leaders": leaders,
    }


def _wrap_text(text: str, font: Any, max_w: int, max_lines: int = 2) -> list[str]:
    clean = " ".join(str(text or "").split())
    if not clean:
        return []
    lines: list[str] = []
    cur = ""
    for ch in clean:
        cand = cur + ch
        if _tw(cand, font) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines - 1:
                break
    if cur:
        rest_start = sum(len(l) for l in lines)
        rem = clean[rest_start:]
        lines.append(_trunc(rem, font, max_w))
    return lines[:max_lines]


def _build_cache_key(norm: dict[str, Any], self_role_id: str, fetched_ts: float) -> str:
    raw = (
        f"{BAIYE_RENDER_VER}|{norm['clubId']}|{norm['clubLiveness']}|"
        f"{norm['memberNum']}|{len(norm['members'])}|{self_role_id}|{int(fetched_ts)}"
    )
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def render_baiye_card(
    baiye_data: dict[str, Any],
    qq_id: int,
    fetched_ts: float,
    *,
    self_role_id: str = "",
    force: bool = False,
) -> Path:
    """渲染网易大神百业基本信息、公告、社长/副社长与全员花名册（按活跃度排序，低活跃标红）"""
    ensure_dirs()
    await game_configs.ensure_fresh()

    norm = _normalize_club_data(baiye_data)
    out_path = RENDERS_DIR / f"baiye_{qq_id}.png"
    cache_key = _build_cache_key(norm, self_role_id, fetched_ts)
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    members = norm["members"]
    leaders = norm["leaders"]
    member_num = norm["memberNum"]
    formal_cnt = norm["formalCnt"]
    apprentice_cnt = norm["apprenticeCnt"]
    vacant_cnt = max(0, BAIYE_MAX_CAPACITY - member_num)

    kf_vals = [m["kf"] for m in members if m["kf"] > 0]
    avg_kf = int(round(sum(kf_vals) / len(kf_vals))) if kf_vals else 0
    max_kf = max(kf_vals) if kf_vals else 0

    live_vals = [m["liveness"] for m in members]
    sum_live = sum(live_vals)
    total_live = norm["clubLiveness"] or sum_live
    avg_live = int(round(sum_live / len(members))) if members else 0
    low_live_cnt = sum(1 for v in live_vals if v < LOW_LIVENESS_THRESHOLD)
    ok_live_cnt = len(members) - low_live_cnt

    # 并发拉取社长/副社长头像
    avatar_urls = {ld["avatar_url"] for ld in leaders if ld["avatar_url"]}
    images_map: dict[str, Image.Image] = await _fetch_cached_images(avatar_urls) if avatar_urls else {}

    # 百业公告折行
    f_notice = fonts.get(12)
    notice_lines = _wrap_text(norm["noticeMsg"], f_notice, BAIYE_INNER_W - 86, max_lines=2) if norm["noticeMsg"] else []
    notice_h = (22 + len(notice_lines) * 19) if notice_lines else 0

    # 动态画布高度
    header_h = 228
    sec_gap = 16
    sec_title_h = 28

    leader_cols = 2
    leader_rows = math.ceil(len(leaders) / leader_cols) if leaders else 0
    leader_card_h = 84
    leader_row_gap = 10
    leader_block_h = (
        sec_title_h + leader_rows * leader_card_h + max(0, leader_rows - 1) * leader_row_gap
        if leaders
        else 0
    )

    member_cols = 2
    rows_per_col = math.ceil(len(members) / member_cols) if members else 1
    table_head_h = 30
    row_h = 34
    table_pad_b = 10
    member_block_h = sec_title_h + table_head_h + rows_per_col * row_h + table_pad_b

    footer_h = 38
    total_h = (
        BAIYE_PAD
        + header_h
        + (12 + notice_h if notice_h else 0)
        + (sec_gap + leader_block_h if leader_block_h else 0)
        + sec_gap
        + member_block_h
        + footer_h
    )

    surface = _HiDPICanvas(BAIYE_W, total_h, (*BG_PAPER, 255))
    d = surface.draw

    y = BAIYE_PAD
    x0 = BAIYE_PAD
    x1 = BAIYE_W - BAIYE_PAD

    # ==================== 板块一：顶部百业基本信息墨卷头卡 ====================
    d.rounded_rectangle([(x0, y), (x1, y + header_h)], radius=14, fill=BG_INK, outline=BORDER_DARK, width=1)
    d.line([(x0 + 18, y + 1), (x1 - 18, y + 1)], fill=(196, 156, 82), width=2)

    # 百业旗帜印章
    fx, fy, fw, fh = x0 + 20, y + 18, 68, 68
    d.rounded_rectangle([(fx, fy), (fx + fw, fy + fh)], radius=12, fill=(138, 42, 38), outline=(222, 182, 108), width=2)
    d.rounded_rectangle([(fx + 4, fy + 4), (fx + fw - 4, fy + fh - 4)], radius=8, outline=(196, 148, 76), width=1)
    flag_text = norm["flagText"]
    f_flag = fonts.get(30 if len(flag_text) == 1 else 22, bold=True)
    ftw = _tw(flag_text, f_flag)
    d.text((fx + (fw - ftw) / 2, fy + (fh - (34 if len(flag_text) == 1 else 26)) / 2 - 2), flag_text, font=f_flag, fill=(252, 236, 198))

    # 百业名称 + 等级 + 类型胶囊
    tx = fx + fw + 18
    f_title = fonts.get(25, bold=True)
    name_disp = _trunc(norm["clubName"], f_title, 390)
    d.text((tx, y + 18), name_disp, font=f_title, fill=TEXT_WHITE)
    cur_lx = tx + _tw(name_disp, f_title) + 10

    f_lv = fonts.get(12, bold=True)
    if norm["clubLevel"] > 0:
        lv_txt = f"Lv.{norm['clubLevel']}"
        lv_w = _tw(lv_txt, f_lv) + 16
        d.rounded_rectangle([(cur_lx, y + 25), (cur_lx + lv_w, y + 47)], radius=11, fill=(76, 62, 36), outline=TEXT_GOLD, width=1)
        d.text((cur_lx + 8, y + 28), lv_txt, font=f_lv, fill=TEXT_GOLD)
        cur_lx += lv_w + 8

    if norm["clubType"]:
        tp_w = _tw(norm["clubType"], f_lv) + 16
        d.rounded_rectangle([(cur_lx, y + 25), (cur_lx + tp_w, y + 47)], radius=11, fill=(52, 58, 68), outline=(120, 128, 142), width=1)
        d.text((cur_lx + 8, y + 28), norm["clubType"], font=f_lv, fill=(224, 228, 236))

    # 次行：编号 + 百业资金（替代原在线绿点）
    f_sub = fonts.get(13)
    meta_parts = [f"百业编号：{norm['clubNumber']}"]
    if norm["totalFund"] > 0:
        fund_s = f"总资金 {_fmt_wan(norm['totalFund'])}"
        if norm["dailyFund"] > 0:
            fund_s += f"（日 +{_fmt_wan(norm['dailyFund'])}）"
        meta_parts.append(fund_s)
    d.text((tx, y + 58), "   ·   ".join(meta_parts), font=f_sub, fill=(192, 196, 204))

    # 右上角印章文字 + 同步时间
    f_tag = fonts.get(12, bold=True)
    stamp_txt = "燕云百业录"
    sw = _tw(stamp_txt, f_tag) + 18
    d.rounded_rectangle([(x1 - 20 - sw, y + 20), (x1 - 20, y + 44)], radius=6, fill=BG_INK_CARD, outline=(120, 104, 72), width=1)
    d.text((x1 - 20 - sw + 9, y + 24), stamp_txt, font=f_tag, fill=TEXT_GOLD)

    sync_str = datetime.fromtimestamp(fetched_ts).strftime("%m-%d %H:%M 同步")
    f_sync = fonts.get(11)
    d.text((x1 - 20 - _tw(sync_str, f_sync), y + 54), sync_str, font=f_sync, fill=(154, 158, 166))

    # 底部 4 项核心指标条
    stat_y1 = y + 102
    stat_y2 = y + 168
    stat_x1 = x0 + 18
    stat_x2 = x1 - 18
    d.rounded_rectangle([(stat_x1, stat_y1), (stat_x2, stat_y2)], radius=10, fill=BG_INK_CARD, outline=(58, 62, 70), width=1)

    cap_label = f"{member_num} / {BAIYE_MAX_CAPACITY}" if member_num <= BAIYE_MAX_CAPACITY else f"{member_num} 人"
    vacant_label = f"空位 {vacant_cnt}" if vacant_cnt > 0 else "已满员"
    stats = [
        ("本周总活跃", f"{total_live:,}", f"人均 {avg_live:,}", TEXT_GOLD),
        ("百业成员", cap_label, vacant_label, TEXT_WHITE),
        ("平均造诣", f"{avg_kf / 10000.0:.3f}鹅" if avg_kf else "-", f"最高 {max_kf / 10000.0:.3f}鹅" if max_kf else "-", TEXT_GOLD),
        ("活跃达标 (≥1000)", f"{ok_live_cnt} / {len(members)}", f"未达标 {low_live_cnt} 人", (236, 134, 126) if low_live_cnt > 0 else (142, 214, 168)),
    ]
    cell_w = (stat_x2 - stat_x1) / len(stats)
    f_sk = fonts.get(11)
    f_sv = fonts.get(18, bold=True)
    f_ss = fonts.get(11)
    for idx, (k_lbl, v_txt, sub_txt, v_col) in enumerate(stats):
        cx1 = stat_x1 + idx * cell_w
        if idx > 0:
            d.line([(cx1, stat_y1 + 12), (cx1, stat_y2 - 12)], fill=(66, 70, 78), width=1)
        pad_l = cx1 + 16
        d.text((pad_l, stat_y1 + 8), k_lbl, font=f_sk, fill=(164, 168, 176))
        d.text((pad_l, stat_y1 + 26), v_txt, font=f_sv, fill=v_col)
        sub_w = _tw(sub_txt, f_ss)
        d.text((cx1 + cell_w - 14 - sub_w, stat_y1 + 44), sub_txt, font=f_ss, fill=(142, 146, 156))

    # 人员分布图例 + 100 人容量进度条
    dist_y = stat_y2 + 10
    f_dl = fonts.get(11, bold=True)
    f_dt = fonts.get(11)
    d.text((stat_x1 + 2, dist_y), "人员分布", font=f_dl, fill=(214, 210, 198))

    cur_dx = stat_x1 + _tw("人员分布", f_dl) + 14
    legend_items = [
        (TEXT_GOLD, f"成员 {formal_cnt}/{BAIYE_FORMAL_CAP}"),
        ((118, 176, 224), f"学徒 {apprentice_cnt}/{BAIYE_APPRENTICE_CAP}"),
        ((102, 108, 118), f"空位 {vacant_cnt}"),
    ]
    for dot_c, l_txt in legend_items:
        d.ellipse([(cur_dx, dist_y + 4), (cur_dx + 7, dist_y + 11)], fill=dot_c)
        d.text((cur_dx + 11, dist_y), l_txt, font=f_dt, fill=(192, 196, 204))
        cur_dx += 11 + _tw(l_txt, f_dt) + 18

    cap_note = f"上限 {BAIYE_MAX_CAPACITY}（{BAIYE_FORMAL_CAP}成员 + {BAIYE_APPRENTICE_CAP}学徒）"
    d.text((stat_x2 - _tw(cap_note, f_dt) - 2, dist_y), cap_note, font=f_dt, fill=(144, 148, 158))

    bar_y1 = dist_y + 22
    bar_y2 = bar_y1 + 8
    bar_w = stat_x2 - stat_x1
    cap_denom = float(max(BAIYE_MAX_CAPACITY, member_num, 1))
    d.rounded_rectangle([(stat_x1, bar_y1), (stat_x2, bar_y2)], radius=4, fill=(56, 60, 68))

    bx = float(stat_x1)
    for cnt_s, seg_c in ((formal_cnt, TEXT_GOLD), (apprentice_cnt, (112, 172, 220))):
        if cnt_s <= 0:
            continue
        sw_seg = bar_w * (cnt_s / cap_denom)
        ex = min(float(stat_x2), bx + sw_seg)
        if ex - bx >= 2:
            d.rounded_rectangle([(bx, bar_y1), (ex, bar_y2)], radius=3, fill=seg_c)
        bx = ex + 1.5

    y += header_h

    # ==================== 板块一·附：百业公告条 ====================
    if notice_lines:
        y += 12
        d.rounded_rectangle([(x0, y), (x1, y + notice_h)], radius=10, fill=(250, 246, 236), outline=(228, 214, 184), width=1)
        f_nb = fonts.get(11, bold=True)
        d.rounded_rectangle([(x0 + 12, y + 11), (x0 + 60, y + 31)], radius=5, fill=(176, 126, 36))
        d.text((x0 + 19, y + 13), "公告", font=f_nb, fill=(255, 250, 240))
        for li, line in enumerate(notice_lines):
            d.text((x0 + 70, y + 11 + li * 19), line, font=f_notice, fill=TEXT_SUB)
        y += notice_h

    # ==================== 板块二：社长 & 副社长 ====================
    if leaders:
        y += sec_gap
        _draw_section_title(d, x0, y, "社长 · 副社长", f"共 {len(leaders)} 位管理")
        y += sec_title_h

        col_gap = 16
        l_card_w = (BAIYE_INNER_W - col_gap) // 2
        for idx, ld in enumerate(leaders):
            row_i = idx // leader_cols
            col_i = idx % leader_cols
            lx1 = x0 + col_i * (l_card_w + col_gap)
            ly1 = y + row_i * (leader_card_h + leader_row_gap)
            lx2 = lx1 + l_card_w
            ly2 = ly1 + leader_card_h

            is_pres = ld.get("style_key") == "社长"
            border_c = (212, 174, 108) if is_pres else BORDER_LIGHT
            d.rounded_rectangle([(lx1, ly1), (lx2, ly2)], radius=12, fill=BG_CARD, outline=border_c, width=1)
            accent_c = (184, 58, 52) if is_pres else TEXT_GOLD_DARK
            d.rounded_rectangle([(lx1, ly1 + 14), (lx1 + 4, ly2 - 14)], radius=2, fill=accent_c)

            av_x, av_y, av_s = lx1 + 16, ly1 + 13, 58
            av_img = images_map.get(ld["avatar_url"]) if ld["avatar_url"] else None
            if av_img is not None:
                surface.paste_fit(av_img, (av_x, av_y), (av_s, av_s), radius=10)
                d.rounded_rectangle([(av_x, av_y), (av_x + av_s, av_y + av_s)], radius=10, outline=border_c, width=1)
            else:
                d.rounded_rectangle([(av_x, av_y), (av_x + av_s, av_y + av_s)], radius=10, fill=(230, 224, 212), outline=border_c, width=1)
                ch = ld["nickname"][0] if ld["nickname"] else "侠"
                f_ph = fonts.get(22, bold=True)
                d.text((av_x + (av_s - _tw(ch, f_ph)) / 2, av_y + 14), ch, font=f_ph, fill=TEXT_SUB)

            info_x = av_x + av_s + 14
            badge_bg, badge_fg, badge_bd = POST_BADGE_STYLES[ld.get("style_key", "副社长")]
            f_b = fonts.get(11, bold=True)
            bw = _tw(ld["title"], f_b) + 12
            d.rounded_rectangle([(info_x, ly1 + 15), (info_x + bw, ly1 + 34)], radius=5, fill=badge_bg, outline=badge_bd, width=1)
            d.text((info_x + 6, ly1 + 17), ld["title"], font=f_b, fill=badge_fg)

            cur_x = info_x + bw + 8
            f_nm = fonts.get(16, bold=True)
            nm_disp = _trunc(ld["nickname"], f_nm, max(80, int(lx2 - 14 - cur_x)))
            d.text((cur_x, ly1 + 13), nm_disp, font=f_nm, fill=TEXT_DARK)

            f_m2 = fonts.get(12)
            parts_m2: list[str] = []
            if ld["liupai_short"] and ld["liupai_short"] != "-":
                parts_m2.append(f"流派 {ld['liupai_short']}")
            if ld["kf"] > 0:
                parts_m2.append(f"造诣 {ld['kf'] / 10000.0:.3f}鹅")
            parts_m2.append(f"本周活跃 {ld['liveness']:,}")
            d.text((info_x, ly1 + 48), "  ·  ".join(parts_m2), font=f_m2, fill=TEXT_SUB)

        y += leader_rows * leader_card_h + max(0, leader_rows - 1) * leader_row_gap

    # ==================== 板块三：全员花名册（按本周活跃度降序，低于 1000 标红） ====================
    y += sec_gap
    _draw_section_title(
        d,
        x0,
        y,
        f"全部成员名单（共 {len(members)} 人 · 按本周活跃度排序）",
        f"活跃<{LOW_LIVENESS_THRESHOLD} 标红  ·  金底=本人",
    )
    y += sec_title_h

    col_gap = 16
    col_w = (BAIYE_INNER_W - col_gap) // 2  # 408px
    table_h = table_head_h + rows_per_col * row_h + table_pad_b

    split_idx = rows_per_col
    col_slices = [
        (0, members[:split_idx]),
        (split_idx, members[split_idx:]),
    ]

    f_th = fonts.get(11, bold=True)
    f_idx = fonts.get(11)
    f_name = fonts.get(12, bold=True)
    f_post = fonts.get(10, bold=True)
    f_lp = fonts.get(11)
    f_num = fonts.get(12)
    f_num_b = fonts.get(12, bold=True)

    for c_idx, (start_offset, slice_members) in enumerate(col_slices):
        cx1 = x0 + c_idx * (col_w + col_gap)
        cx2 = cx1 + col_w
        cy1 = y
        cy2 = y + table_h

        d.rounded_rectangle([(cx1, cy1), (cx2, cy2)], radius=12, fill=BG_CARD, outline=BORDER_LIGHT, width=1)
        d.rounded_rectangle([(cx1 + 1, cy1 + 1), (cx2 - 1, cy1 + table_head_h)], radius=11, fill=(244, 241, 234))
        d.rectangle([(cx1 + 1, cy1 + table_head_h - 10), (cx2 - 1, cy1 + table_head_h)], fill=(244, 241, 234))
        d.line([(cx1 + 1, cy1 + table_head_h), (cx2 - 1, cy1 + table_head_h)], fill=BORDER_LIGHT, width=1)

        # 去掉在线绿点后，给昵称+职位留出更宽敞的排布空间
        x_idx_c = cx1 + 20
        x_name = cx1 + 38
        x_name_end = cx1 + 222
        x_lp_c = cx1 + 250
        x_kf_r = cx1 + 340
        x_lv_r = cx1 + col_w - 10

        th_y = cy1 + 8
        d.text((cx1 + 14, th_y), "#", font=f_th, fill=TEXT_MUTED)
        d.text((x_name, th_y), "成员 / 职位", font=f_th, fill=TEXT_SUB)
        lp_h = "流派"
        d.text((x_lp_c - _tw(lp_h, f_th) / 2, th_y), lp_h, font=f_th, fill=TEXT_SUB)
        kf_h = "造诣"
        d.text((x_kf_r - _tw(kf_h, f_th), th_y), kf_h, font=f_th, fill=TEXT_SUB)
        lv_h = "本周活跃↓"
        d.text((x_lv_r - _tw(lv_h, f_th), th_y), lv_h, font=f_th, fill=TEXT_GOLD_DARK)

        for r_i, m in enumerate(slice_members):
            rank_no = start_offset + r_i + 1
            ry1 = cy1 + table_head_h + r_i * row_h
            ry2 = ry1 + row_h

            rid = m["roleId"]
            is_self = bool(self_role_id and rid == self_role_id)

            if is_self:
                d.rectangle([(cx1 + 1, ry1), (cx2 - 1, ry2)], fill=SELF_ROW_BG)
                d.rectangle([(cx1 + 1, ry1 + 4), (cx1 + 4, ry2 - 4)], fill=SELF_ROW_ACCENT)
            elif r_i % 2 == 1:
                d.rectangle([(cx1 + 1, ry1), (cx2 - 1, ry2)], fill=BG_SUB)

            if r_i > 0:
                d.line([(cx1 + 10, ry1), (cx2 - 10, ry1)], fill=(236, 233, 226), width=1)

            mid_text_y = ry1 + 9

            # 1) 序号
            idx_s = f"{rank_no:02d}"
            d.text(
                (x_idx_c - _tw(idx_s, f_idx) / 2, mid_text_y + 1),
                idx_s,
                font=f_idx,
                fill=TEXT_GOLD_DARK if is_self else TEXT_MUTED,
            )

            # 2) 昵称 + 职位小胶囊
            post_txt, post_style_key = _resolve_post_style(m["post"])
            badge_total_w = (_tw(post_txt, f_post) + 10 + 6) if post_txt else 0.0

            nick = m["nickname"]
            avail_name_w = max(56, int((x_name_end - x_name) - badge_total_w))
            nick_disp = _trunc(nick, f_name, avail_name_w)
            d.text(
                (x_name, mid_text_y),
                nick_disp,
                font=f_name,
                fill=TEXT_GOLD_DARK if is_self else TEXT_DARK,
            )

            if post_txt:
                bx = x_name + _tw(nick_disp, f_name) + 6
                by1 = ry1 + 8
                by2 = ry1 + 25
                bw = _tw(post_txt, f_post) + 10
                bg_c, fg_c, bd_c = POST_BADGE_STYLES.get(post_style_key, POST_BADGE_STYLES["自定义"])
                d.rounded_rectangle([(bx, by1), (bx + bw, by2)], radius=4, fill=bg_c, outline=bd_c, width=1)
                d.text((bx + 5, by1 + 2), post_txt, font=f_post, fill=fg_c)

            # 3) 流派简称
            lp_txt = _resolve_liupai_short_from_ids(m["kongfuMain"], m["kongfuSub"])
            lp_disp = _trunc(lp_txt, f_lp, 52)
            d.text((x_lp_c - _tw(lp_disp, f_lp) / 2, mid_text_y + 1), lp_disp, font=f_lp, fill=TEXT_SUB)

            # 4) 造诣（鹅值更直观）
            kf_val = m["kf"]
            kf_txt = f"{kf_val / 10000.0:.2f}鹅" if kf_val > 0 else "-"
            kf_color = TEXT_GOLD_DARK if kf_val >= 58000 else TEXT_DARK
            d.text((x_kf_r - _tw(kf_txt, f_num), mid_text_y), kf_txt, font=f_num, fill=kf_color)

            # 5) 本周活跃（>=3000 绿色加粗，<1000 红色加粗警示）
            lv_val = m["liveness"]
            lv_txt = f"{lv_val}"
            if lv_val >= 3000:
                lv_color = (42, 138, 86)
                lv_font = f_num_b
            elif lv_val < LOW_LIVENESS_THRESHOLD:
                lv_color = TEXT_RED
                lv_font = f_num_b
            else:
                lv_color = TEXT_SUB
                lv_font = f_num
            d.text((x_lv_r - _tw(lv_txt, lv_font), mid_text_y), lv_txt, font=lv_font, fill=lv_color)

    y += table_h

    # ==================== 底部页脚 ====================
    f_foot = fonts.get(11)
    foot_txt = (
        f"数据同步于 {datetime.fromtimestamp(fetched_ts).strftime('%Y-%m-%d %H:%M')}（网易大神）  ·  "
        "发送 /百业 刷新 可拉取最新花名册  ·  发送 /百业周报 查看周度战报"
    )
    d.text(((BAIYE_W - _tw(foot_txt, f_foot)) / 2, y + 12), foot_txt, font=f_foot, fill=TEXT_MUTED)

    surface.save_png(out_path)
    _render_cache.put(out_path, cache_key)
    return out_path


def _draw_section_title(draw: Any, x: int, y: int, title: str, right_hint: str = "") -> None:
    draw.rounded_rectangle([(x, y + 3), (x + 4, y + 20)], radius=2, fill=TEXT_GOLD_DARK)
    f_st = fonts.get(15, bold=True)
    draw.text((x + 12, y + 1), title, font=f_st, fill=TEXT_DARK)
    if right_hint:
        f_rh = fonts.get(11)
        draw.text((BAIYE_W - BAIYE_PAD - _tw(right_hint, f_rh), y + 5), right_hint, font=f_rh, fill=TEXT_MUTED)
