from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from app.config import RENDERS_DIR, ensure_dirs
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
    TEXT_SUB,
    TEXT_WHITE,
    _HiDPICanvas,
    _tw,
    fonts,
)

# 递增此版本号即可自动刷新持久化的帮助菜单 PNG 缓存
HELP_RENDER_VER = "help_2x_v1"
HELP_W = 880
HELP_PAD = 24
HELP_INNER_W = HELP_W - HELP_PAD * 2


def render_help_menu_card(prefix: str = "/", *, force: bool = False) -> Path:
    """
    渲染 2x 超清国风《燕云十六声小助手》指令菜单长图。
    采用磁盘长久缓存：相同版本号与指令前缀下重启服务也直接命中原 PNG，零重复绘制开销。
    """
    ensure_dirs()
    p = prefix or ""
    p_sig = hashlib.md5(p.encode("utf-8")).hexdigest()[:8]
    out_path = RENDERS_DIR / f"help_menu_{HELP_RENDER_VER}_{p_sig}.png"
    if not force and out_path.exists() and out_path.stat().st_size > 2048:
        return out_path

    # 4 大分类指令分组（2x2 网格卡片布局）
    sections: list[dict[str, Any]] = [
        {
            "title": "角色与毕业养成",
            "accent": (184, 130, 38),
            "badge": "核心面板",
            "items": [
                (f"{p}面板 [@群友]", "全景名片、成就、武学、心法、奇术与八域探索"),
                (f"{p}装备 / {p}属性 [@群友]", "五维、战斗面板、120阶推算增伤穿透与8件装备词条"),
                (f"{p}毕业率 / {p}毕业 [@群友]", "全13大流派实战毕业率、满承音潜力与调律诊断"),
                (f"{p}词条 / {p}毕业词条", "120阶装备调律词条配比公式参考图"),
                (f"{p}鹅 / {p}造诣 [@群友]", "近30天武林造诣走势折线图与鹅力突破里程碑"),
            ],
        },
        {
            "title": "江湖榜单与玩法",
            "accent": (46, 130, 118),
            "badge": "排行 · PVP · 探索",
            "items": [
                (f"{p}top / {p}排行 / {p}榜单", "造诣/风华/探索/毕业/累充五榜总图与本人排名"),
                (f"{p}造诣榜 / {p}风华榜 / {p}探索榜", "查看单维度 TOP 10（亦支持 毕业榜 / 累充榜）"),
                (f"{p}探索 [@群友]", "八大区域风景总览、探索造诣与宝箱/蹊跷统计"),
                (f"{p}止戈 / {p}pvp [@群友]", "止戈五模式赛季段位、场次与胜率一图汇总"),
                (f"{p}论剑 / {p}争锋 / {p}群策", "单模式上分曲线与近10场明细（含 演武/天下争鸣）"),
            ],
        },
        {
            "title": "百业与副本战报",
            "accent": (176, 82, 62),
            "badge": "百业 · PVE",
            "items": [
                (f"{p}百业 [刷新] [@群友]", "百业公告、资金、社长副社长与全员花名册（低活跃标红）"),
                (f"{p}百业周报 [本周|刷新]", "默认看上周完整周报（加 本周 看实时：活跃/黑工/破军/双Boss三榜）"),
                (f"{p}pve / {p}副本 [@群友]", "查询近期侠境与试剑通关列表及本周奖励进度"),
                (f"{p}侠境 / {p}试剑 [编号]", "查单场双Boss整场战报、伤害构成与技能明细 Top 8"),
            ],
        },
        {
            "title": "账号绑定与私密管理",
            "accent": (64, 108, 158),
            "badge": "纯手机扫码",
            "items": [
                (f"{p}扫码绑定 / {p}绑定", "【仅限私聊】弹出网易大神扫码卡片，手机扫一扫即用"),
                (f"{p}充值 / {p}累计充值 [刷新]", "【仅限私聊】查询当前绑定角色的累计充值金额"),
                (f"{p}刷新", "跳过 30 分钟本地缓存，立即拉取最新角色与百业数据"),
                (f"{p}解绑 / {p}大神解绑", "解除当前网易大神绑定并清理本地缓存记录"),
            ],
        },
    ]

    # 计算每行卡片所需高度（2 列网格）
    col_gap = 16
    col_w = (HELP_INNER_W - col_gap) // 2
    row_item_h = 54
    card_head_h = 44

    row1_h = card_head_h + max(len(sections[0]["items"]), len(sections[1]["items"])) * row_item_h + 14
    row2_h = card_head_h + max(len(sections[2]["items"]), len(sections[3]["items"])) * row_item_h + 14

    header_h = 104
    guide_h = 74
    tips_h = 62
    footer_h = 36
    total_h = HELP_PAD + header_h + 14 + guide_h + 16 + row1_h + 16 + row2_h + 16 + tips_h + footer_h

    surface = _HiDPICanvas(HELP_W, total_h, (*BG_PAPER, 255))
    d = surface.draw

    x0, x1 = HELP_PAD, HELP_W - HELP_PAD
    y = HELP_PAD

    # ==================== 1. 顶部墨金卷头 ====================
    d.rounded_rectangle([(x0, y), (x1, y + header_h)], radius=14, fill=BG_INK, outline=BORDER_DARK, width=1)
    d.line([(x0 + 18, y + 1), (x1 - 18, y + 1)], fill=(196, 156, 82), width=2)

    # 左侧朱砂印章
    d.rounded_rectangle([(x0 + 20, y + 20), (x0 + 84, y + 84)], radius=12, fill=(138, 42, 38), outline=(222, 182, 108), width=2)
    f_seal = fonts.get(28, bold=True)
    d.text((x0 + 20 + (64 - _tw("燕", f_seal)) / 2, y + 32), "燕", font=f_seal, fill=(252, 236, 198))

    d.text((x0 + 100, y + 20), "燕云十六声小助手 · 指令指南", font=fonts.get(26, bold=True), fill=TEXT_WHITE)
    d.text((x0 + 100, y + 58), "全面接入网易大神官方通道 · 纯手机扫码零工具 · 2x 超清国风长图", font=fonts.get(13), fill=(194, 198, 206))

    tag_s = "网易大神直连版"
    tf = fonts.get(12, bold=True)
    tw = _tw(tag_s, tf) + 20
    d.rounded_rectangle([(x1 - 20 - tw, y + 24), (x1 - 20, y + 48)], radius=12, fill=BG_INK_CARD, outline=(196, 156, 82), width=1)
    d.text((x1 - 20 - tw + 10, y + 28), tag_s, font=tf, fill=TEXT_GOLD)

    y += header_h + 14

    # ==================== 2. 快速上手三步引导条 ====================
    d.rounded_rectangle([(x0, y), (x1, y + guide_h)], radius=12, fill=(252, 246, 234), outline=(222, 196, 144), width=1)
    steps = [
        ("① 私聊扫码", f"私聊机器人发送 {p}扫码绑定 或 {p}绑定"),
        ("② 大神确认", "手机打开【网易大神 App】扫一扫确认"),
        ("③ 群内畅查", f"发送 {p}面板 / {p}毕业率 / {p}百业周报 等即可"),
    ]
    step_w = HELP_INNER_W // 3
    for idx, (st_t, st_d) in enumerate(steps):
        sx = x0 + idx * step_w
        if idx > 0:
            d.line([(sx, y + 16), (sx, y + guide_h - 16)], fill=(230, 212, 174), width=1)
        d.text((sx + 18, y + 13), st_t, font=fonts.get(15, bold=True), fill=TEXT_GOLD_DARK)
        d.text((sx + 18, y + 40), st_d, font=fonts.get(12), fill=TEXT_SUB)

    y += guide_h + 16

    # ==================== 3. 四大功能分类卡片（2x2 网格） ====================
    grid_rows = [
        ((sections[0], sections[1]), row1_h),
        ((sections[2], sections[3]), row2_h),
    ]
    for (sec_l, sec_r), rh in grid_rows:
        for ci, sec in enumerate((sec_l, sec_r)):
            cx1 = x0 + ci * (col_w + col_gap)
            cx2 = cx1 + col_w
            cy1, cy2 = y, y + rh
            accent = sec["accent"]

            d.rounded_rectangle([(cx1, cy1), (cx2, cy2)], radius=12, fill=BG_CARD, outline=BORDER_LIGHT, width=1)
            # 卡片头栏
            d.rounded_rectangle([(cx1 + 1, cy1 + 1), (cx2 - 1, cy1 + card_head_h)], radius=11, fill=(246, 243, 236))
            d.rectangle([(cx1 + 1, cy1 + card_head_h - 10), (cx2 - 1, cy1 + card_head_h)], fill=(246, 243, 236))
            d.line([(cx1 + 1, cy1 + card_head_h), (cx2 - 1, cy1 + card_head_h)], fill=BORDER_LIGHT, width=1)

            d.rounded_rectangle([(cx1 + 14, cy1 + 13), (cx1 + 18, cy1 + 31)], radius=2, fill=accent)
            d.text((cx1 + 26, cy1 + 11), sec["title"], font=fonts.get(16, bold=True), fill=TEXT_DARK)

            bf = fonts.get(11, bold=True)
            bw = _tw(sec["badge"], bf) + 14
            d.rounded_rectangle([(cx2 - 14 - bw, cy1 + 12), (cx2 - 14, cy1 + 32)], radius=10, fill=(255, 255, 255), outline=(224, 218, 206), width=1)
            d.text((cx2 - 14 - bw + 7, cy1 + 15), sec["badge"], font=bf, fill=accent)

            iy = cy1 + card_head_h + 8
            for idx_it, (cmd_txt, desc_txt) in enumerate(sec["items"]):
                if idx_it > 0:
                    d.line([(cx1 + 14, iy - 4), (cx2 - 14, iy - 4)], fill=(238, 235, 228), width=1)
                d.text((cx1 + 16, iy + 2), cmd_txt, font=fonts.get(14, bold=True), fill=accent)
                d.text((cx1 + 16, iy + 24), desc_txt, font=fonts.get(12), fill=TEXT_SUB)
                iy += row_item_h

        y += rh + 16

    # ==================== 4. 底部实用提示卡片 ====================
    d.rounded_rectangle([(x0, y), (x1, y + tips_h)], radius=11, fill=BG_SUB, outline=BORDER_LIGHT, width=1)
    tip1 = "• 群聊中支持 @群友 查询他人面板/装备/毕业率/探索/止戈/百业/PVE；私聊或 @机器人 时可省略命令前缀。"
    tip2 = "• 官方数据约有 1 小时延迟，本地默认缓存 30 分钟；发 /刷新 或在指令后加「刷新」可强制同步最新数据。"
    d.text((x0 + 16, y + 12), tip1, font=fonts.get(12), fill=TEXT_SUB)
    d.text((x0 + 16, y + 34), tip2, font=fonts.get(12), fill=TEXT_SUB)

    # 页脚
    foot = f"燕云十六声小助手 · 帮助菜单（版本 {HELP_RENDER_VER} · 网易大神通道）"
    ff = fonts.get(11)
    d.text(((HELP_W - _tw(foot, ff)) / 2, total_h - 24), foot, font=ff, fill=TEXT_MUTED)

    surface.save_png(out_path)
    return out_path
