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

BAIYE_RENDER_VER = "baiye_2x_v5"
BAIYE_W = 880
BAIYE_PAD = 24
BAIYE_INNER_W = BAIYE_W - BAIYE_PAD * 2
BAIYE_MAX_CAPACITY = 100
BAIYE_FORMAL_CAP = 80
BAIYE_APPRENTICE_CAP = 20

# 已确认的系统职位 ID 名称（未知 ID 如 9 不做猜测）
KNOWN_POST_NAMES: dict[int, str] = {
    1: "社长",
    2: "副社长",
    3: "社众",
    4: "学徒",
    5: "指挥",
    7: "半步演员",
}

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

ONLINE_GREEN = (44, 168, 96)
OFFLINE_DOT = (206, 204, 198)
SELF_ROW_BG = (254, 247, 228)
SELF_ROW_ACCENT = (196, 146, 48)


def _resolve_member_post(member: dict[str, Any]) -> tuple[str, str]:
    """
    解析成员展示职位，返回 (职位文字, 样式键)。
    优先级：1(社长) > 2(副社长) > 5(指挥) > 自定义职位(10000+) > 7(半步演员) > 4(学徒) > 3(社众)。
    对未知系统职位 ID（如 9）直接跳过不乱标。
    """
    raw_posts = member.get("post") or []
    post_ids: list[int] = []
    for p in raw_posts:
        try:
            post_ids.append(int(p))
        except (TypeError, ValueError):
            pass

    custom_map_raw = member.get("customPosts") or {}
    custom_map: dict[int, str] = {}
    if isinstance(custom_map_raw, dict):
        for k, v in custom_map_raw.items():
            v_str = str(v or "").strip()
            if not v_str:
                continue
            try:
                custom_map[int(k)] = v_str
            except (TypeError, ValueError):
                pass

    if 1 in post_ids:
        return "社长", "社长"
    if 2 in post_ids:
        return "副社长", "副社长"
    if 5 in post_ids:
        return "指挥", "指挥"

    for pid in post_ids:
        if pid in custom_map:
            return custom_map[pid], "自定义"
    if custom_map:
        first_name = next(iter(custom_map.values()))
        return first_name, "自定义"

    if 7 in post_ids:
        return "半步演员", "半步演员"
    if 4 in post_ids:
        return "学徒", "学徒"
    if 3 in post_ids:
        return "社众", "社众"
    return "", ""


def _resolve_member_liupai_short(member: dict[str, Any]) -> str:
    """将成员主副武学 ID 解析为简洁流派标签（如 虹、影、虹/影）"""
    kf = member.get("kongfu") or {}
    if not isinstance(kf, dict):
        return "-"
    main_info = game_configs.get_kongfu(kf.get("kongfuMain"))
    sub_info = game_configs.get_kongfu(kf.get("kongfuSub"))
    m_lp = str(main_info.get("liupai_name") or "").strip()
    s_lp = str(sub_info.get("liupai_name") or "").strip()
    if m_lp and s_lp:
        return m_lp if m_lp == s_lp else f"{m_lp}/{s_lp}"
    return m_lp or s_lp or "-"


def _resolve_member_liupai_full(member: dict[str, Any]) -> str:
    """解析成员较完整的武学/流派描述（用于社长/副社长卡片）"""
    kf = member.get("kongfu") or {}
    if not isinstance(kf, dict):
        return ""
    main_info = game_configs.get_kongfu(kf.get("kongfuMain"))
    sub_info = game_configs.get_kongfu(kf.get("kongfuSub"))
    m_name = str(main_info.get("name") or "").strip()
    s_name = str(sub_info.get("name") or "").strip()
    m_lp = str(main_info.get("liupai_name") or "").strip()
    s_lp = str(sub_info.get("liupai_name") or "").strip()
    if m_lp and s_lp:
        lp = m_lp if m_lp == s_lp else f"{m_lp}/{s_lp}"
    else:
        lp = m_lp or s_lp
    if lp and m_name:
        return f"{lp} · {m_name}" + (f"/{s_name}" if s_name and s_name != m_name else "")
    return lp or m_name or ""


def _parse_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _build_cache_key(
    baiye_data: dict[str, Any],
    self_role_id: str,
    fetched_ts: float,
) -> str:
    raw = (
        f"{BAIYE_RENDER_VER}|{baiye_data.get('clubId')}|{baiye_data.get('fame')}|"
        f"{baiye_data.get('memberNum')}|{len(baiye_data.get('memberList') or [])}|"
        f"{self_role_id}|{int(fetched_ts)}"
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
    """渲染百业基本信息、社长/副社长与全部成员名单长图（2x 高清古风水墨风）"""
    ensure_dirs()
    if not game_configs.is_ready():
        await game_configs.refresh_all(force=False)

    out_path = RENDERS_DIR / f"baiye_{qq_id}.png"
    cache_key = _build_cache_key(baiye_data, self_role_id, fetched_ts)
    if not force:
        cached = _render_cache.get(out_path, cache_key)
        if cached is not None:
            return cached

    # 1. 提取核心数据
    club_name = str(baiye_data.get("clubName") or "未知百业").strip()
    club_number_id = str(baiye_data.get("clubNumberId") or "-").strip()
    club_level = _parse_int(baiye_data.get("level"), 0)
    club_fame = _parse_int(baiye_data.get("fame"), 0)
    icon_info = baiye_data.get("iconInfo") or {}
    flag_text = str(icon_info.get("text") or (club_name[0] if club_name else "业")).strip()[:2]

    members_raw = baiye_data.get("memberList") or []
    members: list[dict[str, Any]] = [m for m in members_raw if isinstance(m, dict)]
    # 全员统一按本周活跃度降序排序（同活跃度按造诣降序）
    members.sort(
        key=lambda m: (
            _parse_int(m.get("liveness")),
            _parse_int(m.get("maxXiuweiKungfu")),
        ),
        reverse=True,
    )
    member_num = _parse_int(baiye_data.get("memberNum"), len(members)) or len(members)
    member_by_id: dict[str, dict[str, Any]] = {
        str(m.get("roleId") or ""): m for m in members if m.get("roleId")
    }

    online_cnt = sum(1 for m in members if _parse_int(m.get("isOnline")) == 1)
    # 人员分布统计：post 含 4 为学徒，其余（含社长/副社长/指挥/自定义称号/普通社众）均属正式成员
    apprentice_cnt = 0
    pure_member_cnt = 0
    titled_member_cnt = 0
    for m in members:
        raw_posts = m.get("post") or []
        pids: set[int] = set()
        for p in raw_posts:
            try:
                pids.add(int(p))
            except (TypeError, ValueError):
                pass
        if 4 in pids:
            apprentice_cnt += 1
        elif pids == {3} and not (m.get("customPosts") or {}):
            pure_member_cnt += 1
        else:
            titled_member_cnt += 1
    formal_cnt = pure_member_cnt + titled_member_cnt
    vacant_cnt = max(0, BAIYE_MAX_CAPACITY - member_num)

    kf_vals = [_parse_int(m.get("maxXiuweiKungfu")) for m in members if _parse_int(m.get("maxXiuweiKungfu")) > 0]
    avg_kf = int(round(sum(kf_vals) / len(kf_vals))) if kf_vals else 0
    max_kf = max(kf_vals) if kf_vals else 0
    live_vals = [_parse_int(m.get("liveness")) for m in members]
    total_live = sum(live_vals)
    avg_live = int(round(total_live / len(members))) if members else 0

    # 社长与副社长列表（并从 memberList 关联补全造诣、活跃、流派、在线状态）
    leaders: list[dict[str, Any]] = []
    for role_label, key in (("社长", "presidentInformationList"), ("副社长", "deputyPresidentInformationList")):
        for item in (baiye_data.get(key) or []):
            if not isinstance(item, dict):
                continue
            rid = str(item.get("roleId") or "")
            m_ref = member_by_id.get(rid) or {}
            icon_id = item.get("roleIcon") or m_ref.get("roleIcon")
            avatar_url = game_configs.get_avatar_url(icon_id)
            leaders.append(
                {
                    "title": role_label,
                    "role_id": rid,
                    "nickname": str(item.get("nickname") or m_ref.get("nickname") or "无名游侠"),
                    "level": _parse_int(item.get("level") or m_ref.get("level"), 0),
                    "avatar_url": avatar_url,
                    "is_online": _parse_int(m_ref.get("isOnline")) == 1,
                    "kf": _parse_int(m_ref.get("maxXiuweiKungfu")),
                    "liveness": _parse_int(m_ref.get("liveness")),
                    "liupai_short": _resolve_member_liupai_short(m_ref) if m_ref else "-",
                    "custom_post": next(iter((m_ref.get("customPosts") or {}).values()), "")
                    if isinstance(m_ref.get("customPosts"), dict)
                    else "",
                }
            )

    # 并发拉取社长/副社长头像（通常 2~4 张，命中本地缓存几乎 0 耗时）
    avatar_urls = {ld["avatar_url"] for ld in leaders if ld["avatar_url"]}
    images_map: dict[str, Image.Image] = await _fetch_cached_images(avatar_urls) if avatar_urls else {}

    # 2. 动态计算整体画布高度
    header_h = 228
    sec_gap = 18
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
        + (sec_gap + leader_block_h if leader_block_h else 0)
        + sec_gap
        + member_block_h
        + footer_h
    )

    # 3. 绘制画布
    surface = _HiDPICanvas(BAIYE_W, total_h, (*BG_PAPER, 255))
    d = surface.draw

    y = BAIYE_PAD
    x0 = BAIYE_PAD
    x1 = BAIYE_W - BAIYE_PAD

    # ==================== 板块一：顶部百业基本信息墨卷头卡 ====================
    d.rounded_rectangle([(x0, y), (x1, y + header_h)], radius=14, fill=BG_INK, outline=BORDER_DARK, width=1)
    # 顶部细鎏金装饰线
    d.line([(x0 + 18, y + 1), (x1 - 18, y + 1)], fill=(196, 156, 82), width=2)

    # 左侧百业旗帜印章
    fx, fy, fw, fh = x0 + 20, y + 18, 68, 68
    d.rounded_rectangle([(fx, fy), (fx + fw, fy + fh)], radius=12, fill=(138, 42, 38), outline=(222, 182, 108), width=2)
    d.rounded_rectangle([(fx + 4, fy + 4), (fx + fw - 4, fy + fh - 4)], radius=8, outline=(196, 148, 76), width=1)
    f_flag = fonts.get(30 if len(flag_text) == 1 else 22, bold=True)
    ftw = _tw(flag_text, f_flag)
    d.text((fx + (fw - ftw) / 2, fy + (fh - (34 if len(flag_text) == 1 else 26)) / 2 - 2), flag_text, font=f_flag, fill=(252, 236, 198))

    # 百业名称 + 等级胶囊
    tx = fx + fw + 18
    f_title = fonts.get(25, bold=True)
    name_disp = _trunc(club_name, f_title, 420)
    d.text((tx, y + 18), name_disp, font=f_title, fill=TEXT_WHITE)
    name_w = _tw(name_disp, f_title)

    if club_level > 0:
        lv_txt = f"Lv.{club_level}"
        f_lv = fonts.get(12, bold=True)
        lv_w = _tw(lv_txt, f_lv) + 16
        lx = tx + name_w + 12
        ly = y + 25
        d.rounded_rectangle([(lx, ly), (lx + lv_w, ly + 22)], radius=11, fill=(76, 62, 36), outline=TEXT_GOLD, width=1)
        d.text((lx + 8, ly + 3), lv_txt, font=f_lv, fill=TEXT_GOLD)

    # 次行：编号 + 在线人数
    f_sub = fonts.get(13)
    meta_y = y + 58
    id_txt = f"百业编号：{club_number_id}"
    d.text((tx, meta_y), id_txt, font=f_sub, fill=(186, 188, 194))
    dot_x = tx + _tw(id_txt, f_sub) + 18
    d.ellipse([(dot_x, meta_y + 5), (dot_x + 8, meta_y + 13)], fill=ONLINE_GREEN if online_cnt > 0 else (130, 134, 142))
    d.text((dot_x + 13, meta_y), f"当前在线 {online_cnt} / {member_num} 人", font=f_sub, fill=(176, 224, 194) if online_cnt > 0 else (166, 170, 178))

    # 右上角印章文字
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
        ("百业声望", f"{club_fame:,}", "繁荣度"),
        ("百业成员", cap_label, vacant_label),
        ("平均造诣", f"{avg_kf:,}" if avg_kf else "-", f"最高 {max_kf:,}" if max_kf else "-"),
        ("本周总活跃", f"{total_live:,}", f"人均 {avg_live:,}"),
    ]
    cell_w = (stat_x2 - stat_x1) / len(stats)
    f_sk = fonts.get(11)
    f_sv = fonts.get(18, bold=True)
    f_ss = fonts.get(11)
    for idx, (k_lbl, v_txt, sub_txt) in enumerate(stats):
        cx1 = stat_x1 + idx * cell_w
        if idx > 0:
            d.line([(cx1, stat_y1 + 12), (cx1, stat_y2 - 12)], fill=(66, 70, 78), width=1)
        pad_l = cx1 + 16
        d.text((pad_l, stat_y1 + 8), k_lbl, font=f_sk, fill=(164, 168, 176))
        d.text((pad_l, stat_y1 + 25), v_txt, font=f_sv, fill=TEXT_GOLD if idx in (0, 2) else TEXT_WHITE)
        sub_w = _tw(sub_txt, f_ss)
        d.text((cx1 + cell_w - 14 - sub_w, stat_y1 + 43), sub_txt, font=f_ss, fill=(142, 146, 156))

    # 人员分布图例 + 100人容量进度条（社众/正式成员 + 学徒 + 空位）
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

    # 分段渲染：正式成员（鎏金）+ 学徒（天青蓝），与图例颜色一一对应
    bx = float(stat_x1)
    seg_specs = [
        (formal_cnt, TEXT_GOLD),
        (apprentice_cnt, (112, 172, 220)),
    ]
    for cnt_s, seg_c in seg_specs:
        if cnt_s <= 0:
            continue
        sw_seg = bar_w * (cnt_s / cap_denom)
        ex = min(float(stat_x2), bx + sw_seg)
        if ex - bx >= 2:
            d.rounded_rectangle([(bx, bar_y1), (ex, bar_y2)], radius=3, fill=seg_c)
        bx = ex + 1.5

    y += header_h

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

            is_pres = ld["title"] == "社长"
            border_c = (212, 174, 108) if is_pres else BORDER_LIGHT
            d.rounded_rectangle([(lx1, ly1), (lx2, ly2)], radius=12, fill=BG_CARD, outline=border_c, width=1)
            # 左侧细色条
            accent_c = (184, 58, 52) if is_pres else TEXT_GOLD_DARK
            d.rounded_rectangle([(lx1, ly1 + 14), (lx1 + 4, ly2 - 14)], radius=2, fill=accent_c)

            # 头像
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

            # 在线绿点角标
            if ld["is_online"]:
                d.ellipse([(av_x + av_s - 10, av_y + av_s - 10), (av_x + av_s + 2, av_y + av_s + 2)], fill=ONLINE_GREEN, outline=BG_CARD, width=2)

            # 第一行：职位胶囊 + 昵称 + 等级
            info_x = av_x + av_s + 14
            badge_bg, badge_fg, badge_bd = POST_BADGE_STYLES[ld["title"]]
            f_b = fonts.get(11, bold=True)
            bw = _tw(ld["title"], f_b) + 12
            d.rounded_rectangle([(info_x, ly1 + 15), (info_x + bw, ly1 + 34)], radius=5, fill=badge_bg, outline=badge_bd, width=1)
            d.text((info_x + 6, ly1 + 17), ld["title"], font=f_b, fill=badge_fg)

            cur_x = info_x + bw + 8
            # 若副社长同时有自定义职位，轻量附标
            if ld["custom_post"] and ld["custom_post"] != ld["title"]:
                cb_bg, cb_fg, cb_bd = POST_BADGE_STYLES["自定义"]
                cb_w = _tw(ld["custom_post"], f_b) + 10
                d.rounded_rectangle([(cur_x, ly1 + 15), (cur_x + cb_w, ly1 + 34)], radius=5, fill=cb_bg, outline=cb_bd, width=1)
                d.text((cur_x + 5, ly1 + 17), ld["custom_post"], font=f_b, fill=cb_fg)
                cur_x += cb_w + 8

            lv_s = f"Lv.{ld['level']}" if ld["level"] > 0 else ""
            f_lv2 = fonts.get(12)
            lv_w2 = _tw(lv_s, f_lv2) if lv_s else 0
            f_nm = fonts.get(16, bold=True)
            max_nm_w = max(60, int(lx2 - 14 - lv_w2 - 8 - cur_x))
            nm_disp = _trunc(ld["nickname"], f_nm, max_nm_w)
            d.text((cur_x, ly1 + 13), nm_disp, font=f_nm, fill=TEXT_DARK)
            if lv_s:
                d.text((lx2 - 14 - lv_w2, ly1 + 17), lv_s, font=f_lv2, fill=TEXT_MUTED)

            # 第二行：流派 · 造诣 · 本周活跃
            f_m2 = fonts.get(12)
            parts_m2: list[str] = []
            if ld["liupai_short"] and ld["liupai_short"] != "-":
                parts_m2.append(f"流派 {ld['liupai_short']}")
            if ld["kf"] > 0:
                parts_m2.append(f"造诣 {ld['kf']:,}")
            parts_m2.append(f"本周活跃 {ld['liveness']:,}")
            d.text((info_x, ly1 + 48), "  ·  ".join(parts_m2), font=f_m2, fill=TEXT_SUB)

        y += leader_rows * leader_card_h + max(0, leader_rows - 1) * leader_row_gap

    # ==================== 板块三：全部成员名单（双列紧凑表格） ====================
    y += sec_gap
    _draw_section_title(
        d,
        x0,
        y,
        f"全部成员名单（共 {len(members)} 人 · 按本周活跃度排序）",
        "绿点=在线  ·  金底=本人",
    )
    y += sec_title_h

    col_gap = 16
    col_w = (BAIYE_INNER_W - col_gap) // 2  # 408px
    table_h = table_head_h + rows_per_col * row_h + table_pad_b

    # 切分左右两栏（顺序从左栏 1..half 接右栏 half+1..N）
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

        # 外框白卡
        d.rounded_rectangle([(cx1, cy1), (cx2, cy2)], radius=12, fill=BG_CARD, outline=BORDER_LIGHT, width=1)
        # 表头底条
        d.rounded_rectangle([(cx1 + 1, cy1 + 1), (cx2 - 1, cy1 + table_head_h)], radius=11, fill=(244, 241, 234))
        d.rectangle([(cx1 + 1, cy1 + table_head_h - 10), (cx2 - 1, cy1 + table_head_h)], fill=(244, 241, 234))
        d.line([(cx1 + 1, cy1 + table_head_h), (cx2 - 1, cy1 + table_head_h)], fill=BORDER_LIGHT, width=1)

        # 列坐标锚点（总宽 408px）
        # [0..34] 序号 | [36..44] 在线点 | [50..220] 昵称+职位 | [224..276] 流派 | [280..338] 造诣 | [346..400] 活跃
        x_idx_c = cx1 + 20
        x_dot = cx1 + 38
        x_name = cx1 + 52
        x_name_end = cx1 + 220
        x_lp_c = cx1 + 250
        x_kf_r = cx1 + 338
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

            rid = str(m.get("roleId") or "")
            is_self = bool(self_role_id and rid == self_role_id)

            # 行底色：本人淡金高亮，其余斑马纹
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

            # 2) 在线点
            is_online = _parse_int(m.get("isOnline")) == 1
            d.ellipse([(x_dot, ry1 + 13), (x_dot + 7, ry1 + 20)], fill=ONLINE_GREEN if is_online else OFFLINE_DOT)

            # 3) 昵称 + 职位小胶囊（先预留胶囊宽度，昵称自适应截断，绝不重叠）
            post_txt, post_style_key = _resolve_member_post(m)
            badge_total_w = 0.0
            if post_txt:
                badge_total_w = _tw(post_txt, f_post) + 10 + 6  # 内边距 10 + 间距 6

            nick = str(m.get("nickname") or "无名游侠")
            avail_name_w = max(48, int((x_name_end - x_name) - badge_total_w))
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
                bg_c, fg_c, bd_c = POST_BADGE_STYLES.get(post_style_key, POST_BADGE_STYLES["社众"])
                d.rounded_rectangle([(bx, by1), (bx + bw, by2)], radius=4, fill=bg_c, outline=bd_c, width=1)
                d.text((bx + 5, by1 + 2), post_txt, font=f_post, fill=fg_c)

            # 4) 流派简称
            lp_txt = _resolve_member_liupai_short(m)
            lp_disp = _trunc(lp_txt, f_lp, 52)
            d.text((x_lp_c - _tw(lp_disp, f_lp) / 2, mid_text_y + 1), lp_disp, font=f_lp, fill=TEXT_SUB)

            # 5) 造诣
            kf_val = _parse_int(m.get("maxXiuweiKungfu"))
            kf_txt = f"{kf_val}" if kf_val > 0 else "-"
            kf_color = TEXT_GOLD_DARK if kf_val >= 58000 else TEXT_DARK
            d.text((x_kf_r - _tw(kf_txt, f_num), mid_text_y), kf_txt, font=f_num, fill=kf_color)

            # 6) 本周活跃
            lv_val = _parse_int(m.get("liveness"))
            lv_txt = f"{lv_val}"
            if lv_val >= 3000:
                lv_color = (42, 138, 86)
                lv_font = f_num_b
            elif lv_val == 0:
                lv_color = (182, 132, 132)
                lv_font = f_num
            else:
                lv_color = TEXT_SUB
                lv_font = f_num
            d.text((x_lv_r - _tw(lv_txt, lv_font), mid_text_y), lv_txt, font=lv_font, fill=lv_color)

    y += table_h

    # ==================== 底部页脚 ====================
    f_foot = fonts.get(11)
    foot_txt = (
        f"数据同步于 {datetime.fromtimestamp(fetched_ts).strftime('%Y-%m-%d %H:%M')}  ·  "
        "本地缓存 30 分钟  ·  发送 /百业 刷新 可立即拉取最新名单"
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
