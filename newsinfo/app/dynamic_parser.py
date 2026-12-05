from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class RichTextSegment:
    kind: str  # "text" | "highlight" | "emoji"
    text: str = ""
    emoji_url: str = ""
    bold: bool = False
    color: tuple[int, int, int] | None = None
    font_size: int | None = None


@dataclass
class OpusParagraph:
    kind: str  # "text" | "image" | "line"
    align: int = 0  # 0: left, 1: center, 2: right
    segments: list[RichTextSegment] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    is_quote: bool = False


@dataclass
class VideoCard:
    title: str
    cover: str
    duration: str = ""
    play_text: str = ""
    danmaku_text: str = ""
    bvid: str = ""
    desc: str = ""
    badge: str = "投稿视频"


@dataclass
class ArticleCard:
    title: str
    desc: str = ""
    cover: str = ""
    label: str = "专栏"


@dataclass
class LiveCard:
    title: str
    cover: str = ""
    area_name: str = ""
    online_text: str = ""
    live_status: int = 1


@dataclass
class AdditionalCard:
    kind: str  # "reserve" | "vote" | "ugc" | "common" | "goods"
    title: str
    desc1: str = ""
    desc2: str = ""
    cover: str = ""
    badge: str = ""


@dataclass
class ParsedDynamic:
    dynamic_id: str
    dynamic_type: str
    uid: int
    author_name: str
    author_face: str
    is_vip: bool = False
    pub_time: str = ""
    pub_action: str = ""
    pub_ts: int = 0
    is_top: bool = False
    topic_name: str = ""
    title: str = ""
    segments: list[RichTextSegment] = field(default_factory=list)
    plain_text: str = ""
    images: list[str] = field(default_factory=list)
    video: VideoCard | None = None
    article: ArticleCard | None = None
    live: LiveCard | None = None
    additional: AdditionalCard | None = None
    invalid_tips: str = ""
    orig: ParsedDynamic | None = None
    dynamic_url: str = ""
    opus_id: str = ""
    is_opus_article: bool = False
    opus_top_images: list[str] = field(default_factory=list)
    opus_paragraphs: list[OpusParagraph] = field(default_factory=list)


def _fix_url(url: str | None) -> str:
    if not url:
        return ""
    u = str(url).strip()
    if u.startswith("//"):
        return "https:" + u
    return u


def _format_ts(ts: int | str | None, fallback_text: str = "") -> str:
    try:
        t = int(ts or 0)
        if t > 0:
            return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    return fallback_text or ""


def _parse_rich_nodes(nodes: list[dict[str, Any]] | None, fallback_text: str = "") -> tuple[list[RichTextSegment], str]:
    segments: list[RichTextSegment] = []
    plain_parts: list[str] = []

    if nodes:
        for node in nodes:
            ntype = node.get("type", "")
            text = node.get("text") or node.get("orig_text") or ""
            if ntype == "RICH_TEXT_NODE_TYPE_EMOJI":
                emoji = node.get("emoji") or {}
                icon_url = _fix_url(emoji.get("icon_url"))
                emoji_text = emoji.get("text") or text
                if icon_url:
                    segments.append(RichTextSegment(kind="emoji", text=emoji_text, emoji_url=icon_url))
                else:
                    segments.append(RichTextSegment(kind="text", text=emoji_text))
                plain_parts.append(emoji_text)
            elif ntype in {
                "RICH_TEXT_NODE_TYPE_AT",
                "RICH_TEXT_NODE_TYPE_TOPIC",
                "RICH_TEXT_NODE_TYPE_WEB",
                "RICH_TEXT_NODE_TYPE_BV",
                "RICH_TEXT_NODE_TYPE_AV",
                "RICH_TEXT_NODE_TYPE_VOTE",
                "RICH_TEXT_NODE_TYPE_LOTTERY",
                "RICH_TEXT_NODE_TYPE_GOODS",
                "RICH_TEXT_NODE_TYPE_OGV_SEASON",
            }:
                segments.append(RichTextSegment(kind="highlight", text=text))
                plain_parts.append(text)
            else:
                if text:
                    segments.append(RichTextSegment(kind="text", text=text))
                    plain_parts.append(text)
    elif fallback_text:
        segments.append(RichTextSegment(kind="text", text=fallback_text))
        plain_parts.append(fallback_text)

    return segments, "".join(plain_parts).strip()


def parse_dynamic_item(item: dict[str, Any]) -> ParsedDynamic:
    """将 bilibili_api get_dynamics_new 的单条 item 解析为统一数据结构"""
    dyn_id = str(item.get("id_str") or item.get("id") or "")
    dyn_type = str(item.get("type") or "DYNAMIC_TYPE_NONE")
    modules = item.get("modules") or {}

    author = modules.get("module_author") or {}
    uid = int(author.get("mid") or 0)
    author_name = str(author.get("name") or f"UID:{uid}")
    author_face = _fix_url(author.get("face"))
    vip = author.get("vip") or {}
    is_vip = bool(vip.get("status") == 1)
    pub_ts = int(author.get("pub_ts") or 0)
    pub_time = _format_ts(pub_ts, str(author.get("pub_time") or ""))
    pub_action = str(author.get("pub_action") or "").strip()

    mod_tag = modules.get("module_tag") or {}
    is_top = str(mod_tag.get("text") or "").strip() == "置顶"

    mod_dyn = modules.get("module_dynamic") or {}
    topic = mod_dyn.get("topic") or {}
    topic_name = str(topic.get("name") or "").strip()

    desc = mod_dyn.get("desc") or {}
    segments, plain_text = _parse_rich_nodes(desc.get("rich_text_nodes"), str(desc.get("text") or ""))

    title = ""
    images: list[str] = []
    video_card: VideoCard | None = None
    article_card: ArticleCard | None = None
    live_card: LiveCard | None = None
    additional_card: AdditionalCard | None = None
    invalid_tips = ""

    major = mod_dyn.get("major") or {}
    major_type = str(major.get("type") or "")
    opus_needs_detail = False

    # 1. 传统图文动态
    if major_type == "MAJOR_TYPE_DRAW":
        draw = major.get("draw") or {}
        for pic in draw.get("items") or []:
            src = _fix_url(pic.get("src"))
            if src:
                images.append(src)

    # 2. 新版图文/专栏 Opus 动态（区分文章类与普通图文类）
    elif major_type == "MAJOR_TYPE_OPUS":
        opus_obj = major.get("opus") or {}
        title = str(opus_obj.get("title") or "").strip()
        summary = opus_obj.get("summary") or {}
        if not segments:
            segments, plain_text = _parse_rich_nodes(
                summary.get("rich_text_nodes"),
                str(summary.get("text") or ""),
            )
        for pic in opus_obj.get("pics") or []:
            url = _fix_url(pic.get("url"))
            if url:
                images.append(url)
        # 仅当是文章/专栏，或有标题，或摘要被折叠截断时才拉取完整 Opus 详情
        fold_action = opus_obj.get("fold_action") or []
        if (
            dyn_type == "DYNAMIC_TYPE_ARTICLE"
            or bool(title)
            or bool(fold_action)
            or "文章" in pub_action
            or "专栏" in pub_action
        ):
            opus_needs_detail = True

    # 3. 视频投稿动态
    elif major_type == "MAJOR_TYPE_ARCHIVE":
        archive = major.get("archive") or {}
        stat = archive.get("stat") or {}
        video_card = VideoCard(
            title=str(archive.get("title") or ""),
            cover=_fix_url(archive.get("cover")),
            duration=str(archive.get("duration_text") or ""),
            play_text=str(stat.get("play") or ""),
            danmaku_text=str(stat.get("danmaku") or ""),
            bvid=str(archive.get("bvid") or ""),
            desc=str(archive.get("desc") or ""),
            badge=str((archive.get("badge") or {}).get("text") or "投稿视频"),
        )
        if not pub_action:
            pub_action = "投稿了视频"

    # 4. 番剧/影视剧动态
    elif major_type == "MAJOR_TYPE_PGC":
        pgc = major.get("pgc") or {}
        stat = pgc.get("stat") or {}
        video_card = VideoCard(
            title=str(pgc.get("title") or ""),
            cover=_fix_url(pgc.get("cover")),
            play_text=str(stat.get("play") or ""),
            danmaku_text=str(stat.get("danmaku") or ""),
            badge=str((pgc.get("badge") or {}).get("text") or "番剧更新"),
        )
        if not pub_action:
            pub_action = "更新了剧集"

    # 5. 合集更新动态
    elif major_type == "MAJOR_TYPE_UGC_SEASON":
        season = major.get("ugc_season") or {}
        stat = season.get("stat") or {}
        video_card = VideoCard(
            title=str(season.get("title") or ""),
            cover=_fix_url(season.get("cover")),
            duration=str(season.get("duration_text") or ""),
            play_text=str(stat.get("play") or ""),
            danmaku_text=str(stat.get("danmaku") or ""),
            badge=str((season.get("badge") or {}).get("text") or "合集更新"),
        )
        if not pub_action:
            pub_action = "更新了合集"

    # 6. 专栏动态
    elif major_type == "MAJOR_TYPE_ARTICLE":
        article = major.get("article") or {}
        covers = article.get("covers") or []
        article_card = ArticleCard(
            title=str(article.get("title") or ""),
            desc=str(article.get("desc") or ""),
            cover=_fix_url(covers[0]) if covers else "",
            label=str(article.get("label") or "专栏"),
        )
        opus_needs_detail = True
        if not pub_action:
            pub_action = "投稿了专栏"

    # 7. 直播推荐动态
    elif major_type == "MAJOR_TYPE_LIVE_RCMD":
        live_rcmd = major.get("live_rcmd") or {}
        content_raw = live_rcmd.get("content") or ""
        try:
            content_json = json.loads(content_raw) if isinstance(content_raw, str) else content_raw
            live_info = (content_json or {}).get("live_play_info") or {}
            live_card = LiveCard(
                title=str(live_info.get("title") or "正在直播"),
                cover=_fix_url(live_info.get("cover")),
                area_name=str(live_info.get("area_name") or ""),
                online_text=str((live_info.get("watched_show") or {}).get("text_small") or live_info.get("online") or ""),
                live_status=int(live_info.get("live_status") or 1),
            )
        except Exception:
            live_card = LiveCard(title="开播提醒")
        if not pub_action:
            pub_action = "开播了"

    elif major_type == "MAJOR_TYPE_LIVE":
        live = major.get("live") or {}
        live_card = LiveCard(
            title=str(live.get("title") or "正在直播"),
            cover=_fix_url(live.get("cover")),
            area_name=str(live.get("desc_first") or ""),
            online_text=str(live.get("desc_second") or ""),
            live_status=int(live.get("live_state") or 1),
        )

    # 8. 音频动态
    elif major_type == "MAJOR_TYPE_MUSIC":
        music = major.get("music") or {}
        article_card = ArticleCard(
            title=str(music.get("title") or ""),
            desc=str(music.get("label") or ""),
            cover=_fix_url(music.get("cover")),
            label="音频",
        )
        if not pub_action:
            pub_action = "投稿了音频"

    # 9. 课程动态
    elif major_type == "MAJOR_TYPE_COURSES":
        courses = major.get("courses") or {}
        article_card = ArticleCard(
            title=str(courses.get("title") or ""),
            desc=str(courses.get("sub_title") or courses.get("desc") or ""),
            cover=_fix_url(courses.get("cover")),
            label=str((courses.get("badge") or {}).get("text") or "课堂"),
        )

    # 10. 通用/活动卡片
    elif major_type == "MAJOR_TYPE_COMMON":
        common = major.get("common") or {}
        article_card = ArticleCard(
            title=str(common.get("title") or ""),
            desc=str(common.get("desc") or ""),
            cover=_fix_url(common.get("cover")),
            label=str((common.get("badge") or {}).get("text") or "动态卡片"),
        )

    # 11. 原动态已失效（常出现在转发被删除的原动态中）
    elif major_type == "MAJOR_TYPE_NONE":
        none_obj = major.get("none") or {}
        invalid_tips = str(none_obj.get("tips") or "源动态已被作者删除或已失效")

    # 附加卡片（预约 / 投票 / 关联视频 / 活动链接）
    additional = mod_dyn.get("additional") or {}
    add_type = str(additional.get("type") or "")
    if add_type == "ADDITIONAL_TYPE_RESERVE":
        res = additional.get("reserve") or {}
        additional_card = AdditionalCard(
            kind="reserve",
            title=str(res.get("title") or "直播/活动预约"),
            desc1=str((res.get("desc1") or {}).get("text") or ""),
            desc2=str((res.get("desc2") or {}).get("text") or ""),
            badge="预约",
        )
    elif add_type == "ADDITIONAL_TYPE_VOTE":
        vote = additional.get("vote") or {}
        additional_card = AdditionalCard(
            kind="vote",
            title=str(vote.get("desc") or "发起投票"),
            desc1=f"已有 {vote.get('join_num', 0)} 人参与投票" if vote.get("join_num") is not None else "点击参与投票",
            badge="投票",
        )
    elif add_type == "ADDITIONAL_TYPE_UGC":
        ugc = additional.get("ugc") or {}
        additional_card = AdditionalCard(
            kind="ugc",
            title=str(ugc.get("title") or ""),
            desc1=str(ugc.get("desc_second") or ""),
            desc2=str(ugc.get("duration") or ""),
            cover=_fix_url(ugc.get("cover")),
            badge="相关视频",
        )
    elif add_type == "ADDITIONAL_TYPE_COMMON":
        comm = additional.get("common") or {}
        additional_card = AdditionalCard(
            kind="common",
            title=str(comm.get("title") or ""),
            desc1=str(comm.get("desc1") or ""),
            desc2=str(comm.get("desc2") or ""),
            cover=_fix_url(comm.get("cover")),
            badge=str(comm.get("head_text") or "相关推荐"),
        )

    # 12. 转发原动态
    orig_parsed: ParsedDynamic | None = None
    orig_raw = item.get("orig")
    if isinstance(orig_raw, dict) and orig_raw:
        orig_parsed = parse_dynamic_item(orig_raw)
        if not pub_action:
            pub_action = "转发了动态"

    if not pub_action:
        pub_action = "发布了动态"

    is_opus_article = opus_needs_detail or dyn_type == "DYNAMIC_TYPE_ARTICLE"
    opus_id = dyn_id if is_opus_article else ""

    return ParsedDynamic(
        dynamic_id=dyn_id,
        dynamic_type=dyn_type,
        uid=uid,
        author_name=author_name,
        author_face=author_face,
        is_vip=is_vip,
        pub_time=pub_time,
        pub_action=pub_action,
        pub_ts=pub_ts,
        is_top=is_top,
        topic_name=topic_name,
        title=title,
        segments=segments,
        plain_text=plain_text,
        images=images,
        video=video_card,
        article=article_card,
        live=live_card,
        additional=additional_card,
        invalid_tips=invalid_tips,
        orig=orig_parsed,
        dynamic_url=f"https://t.bilibili.com/{dyn_id}" if dyn_id else "",
        opus_id=opus_id,
        is_opus_article=is_opus_article,
    )


def _parse_hex_color(raw: str | None) -> tuple[int, int, int] | None:
    if not raw:
        return None
    m = re.search(r"#([0-9a-fA-F]{6})", str(raw))
    if not m:
        return None
    hex_str = m.group(1)
    return (int(hex_str[0:2], 16), int(hex_str[2:4], 16), int(hex_str[4:6], 16))


def _map_opus_font_size(raw_size: int | float | None) -> int | None:
    if not raw_size:
        return None
    try:
        s = float(raw_size)
        if s <= 0:
            return None
        # B站 Opus 默认正文 17 -> 映射到渲染器 24px
        return max(18, min(36, int(round(s * (24.0 / 17.0)))))
    except Exception:
        return None


def _parse_opus_text_nodes(nodes: list[dict[str, Any]] | None) -> tuple[list[RichTextSegment], str]:
    segments: list[RichTextSegment] = []
    plain_parts: list[str] = []

    for node in nodes or []:
        ntype = str(node.get("type") or "")
        if ntype == "TEXT_NODE_TYPE_WORD":
            word = node.get("word") or {}
            text = str(word.get("words") or "")
            if not text:
                continue
            style = word.get("style") or {}
            bold = bool(style.get("bold"))
            color = _parse_hex_color(word.get("color"))
            font_size = _map_opus_font_size(word.get("font_size"))
            segments.append(
                RichTextSegment(
                    kind="text",
                    text=text,
                    bold=bold,
                    color=color,
                    font_size=font_size,
                )
            )
            plain_parts.append(text)
        elif ntype == "TEXT_NODE_TYPE_RICH":
            rich = node.get("rich") or {}
            rtype = str(rich.get("type") or "")
            text = str(rich.get("text") or rich.get("orig_text") or "")
            if rtype == "RICH_TEXT_NODE_TYPE_EMOJI":
                emoji = rich.get("emoji") or {}
                icon_url = _fix_url(emoji.get("icon_url"))
                emoji_text = str(emoji.get("text") or text)
                if icon_url:
                    segments.append(RichTextSegment(kind="emoji", text=emoji_text, emoji_url=icon_url))
                else:
                    segments.append(RichTextSegment(kind="text", text=emoji_text))
                plain_parts.append(emoji_text)
            elif text:
                segments.append(RichTextSegment(kind="highlight", text=text))
                plain_parts.append(text)
        elif ntype == "TEXT_NODE_TYPE_FORMULA":
            formula = node.get("formula") or {}
            latex = str(formula.get("latex_content") or "")
            if latex:
                segments.append(RichTextSegment(kind="text", text=latex))
                plain_parts.append(latex)

    return segments, "".join(plain_parts)


def enrich_dynamic_with_opus(dyn: ParsedDynamic, opus_info: dict[str, Any]) -> None:
    """用 Opus 详情接口的完整段落数据补全 ParsedDynamic"""
    item = (opus_info or {}).get("item") or {}
    modules = item.get("modules") or []
    if not modules:
        return

    top_images: list[str] = []
    paragraphs: list[OpusParagraph] = []
    plain_lines: list[str] = []

    for mod in modules:
        mtype = mod.get("module_type")
        if mtype == "MODULE_TYPE_TOP":
            top = mod.get("module_top") or {}
            display = top.get("display") or {}
            album = display.get("album") or {}
            for pic in album.get("pics") or []:
                u = _fix_url(pic.get("url"))
                if u:
                    top_images.append(u)
        elif mtype == "MODULE_TYPE_TITLE":
            title_mod = mod.get("module_title") or {}
            t = str(title_mod.get("text") or "").strip()
            if t:
                dyn.title = t
        elif mtype == "MODULE_TYPE_CONTENT":
            content = mod.get("module_content") or {}
            for para in content.get("paragraphs") or []:
                ptype = int(para.get("para_type") or 0)
                align = int(para.get("align") or (para.get("format") or {}).get("align") or 0)

                if ptype == 1:
                    nodes = (para.get("text") or {}).get("nodes") or []
                    segs, plain = _parse_opus_text_nodes(nodes)
                    if segs:
                        paragraphs.append(OpusParagraph(kind="text", align=align, segments=segs))
                        if plain.strip():
                            plain_lines.append(plain.strip())
                elif ptype == 2:
                    pic_obj = para.get("pic") or {}
                    urls: list[str] = []
                    comments: list[str] = []
                    for pic in pic_obj.get("pics") or []:
                        u = _fix_url(pic.get("url"))
                        if u:
                            urls.append(u)
                            comments.append(str(pic.get("comment") or "").strip())
                    if urls:
                        paragraphs.append(OpusParagraph(kind="image", align=align, images=urls, comments=comments))
                elif ptype == 3:
                    paragraphs.append(OpusParagraph(kind="line"))
                elif ptype == 4:
                    # 引用块
                    bq = para.get("blockquote") or {}
                    nodes = (bq.get("text") or {}).get("nodes") or (para.get("text") or {}).get("nodes") or []
                    segs, plain = _parse_opus_text_nodes(nodes)
                    if segs:
                        paragraphs.append(OpusParagraph(kind="text", align=align, segments=segs, is_quote=True))
                        if plain.strip():
                            plain_lines.append(plain.strip())
                elif ptype == 5:
                    # 列表项
                    lst = para.get("list") or {}
                    for li in lst.get("items") or []:
                        nodes = li.get("nodes") or []
                        segs, plain = _parse_opus_text_nodes(nodes)
                        if segs:
                            segs.insert(0, RichTextSegment(kind="text", text="• ", bold=True))
                            paragraphs.append(OpusParagraph(kind="text", align=0, segments=segs))
                            if plain.strip():
                                plain_lines.append("• " + plain.strip())
                elif ptype == 7:
                    # 标题段落
                    hd = para.get("heading") or {}
                    nodes = hd.get("nodes") or []
                    segs, plain = _parse_opus_text_nodes(nodes)
                    for s in segs:
                        s.bold = True
                        s.font_size = s.font_size or 28
                    if segs:
                        paragraphs.append(OpusParagraph(kind="text", align=align, segments=segs))
                        if plain.strip():
                            plain_lines.append(plain.strip())

    if paragraphs:
        dyn.opus_top_images = top_images
        dyn.opus_paragraphs = paragraphs
        if plain_lines:
            dyn.plain_text = "\n".join(plain_lines)
