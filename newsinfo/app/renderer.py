from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import qrcode
from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.dynamic_parser import (
    AdditionalCard,
    ArticleCard,
    LiveCard,
    OpusParagraph,
    ParsedDynamic,
    RichTextSegment,
    VideoCard,
)

logger = logging.getLogger(__name__)

# B站风格配色
BG_OUTER = (241, 242, 243)       # #F1F2F3 浅灰外背景
BG_CARD = (255, 255, 255)        # #FFFFFF 白色卡片
BG_ORIG = (246, 247, 248)        # #F6F7F8 转发嵌套卡片底色
BG_MEDIA = (244, 245, 247)       # 媒体卡片浅灰底
BORDER_COLOR = (227, 229, 231)   # #E3E5E7 细边框
DIVIDER_COLOR = (238, 240, 242)  # 分隔线

TEXT_PRIMARY = (24, 25, 28)      # #18191C 主文字
TEXT_SECONDARY = (97, 102, 109)  # #61666D 次级文字
TEXT_MUTED = (148, 153, 160)     # #9499A0 弱提示文字

BILI_PINK = (251, 114, 153)      # #FB7299 B站粉
BILI_BLUE = (0, 174, 236)        # #00AEEC B站蓝
BILI_TOPIC_BG = (235, 247, 253)  # 话题胶囊浅蓝底
LIVE_PINK = (255, 102, 153)

CARD_WIDTH = 760
OUTER_PAD = 24
CARD_PAD = 28
CONTENT_WIDTH = CARD_WIDTH - CARD_PAD * 2

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.bilibili.com/",
}


def _find_font(bold: bool = False) -> str | None:
    candidates = (
        [
            r"C:\Windows\Fonts\msyhbd.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
            r"C:\Windows\Fonts\NotoSansSC-VF.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ]
        if bold
        else [
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\NotoSansSC-VF.ttf",
            r"C:\Windows\Fonts\simhei.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ]
    )
    for path in candidates:
        if Path(path).exists():
            return path
    return None


class FontPalette:
    def __init__(self) -> None:
        self.regular_path = _find_font(bold=False)
        self.bold_path = _find_font(bold=True) or self.regular_path
        self._cache: dict[tuple[bool, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}

    def get(self, size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        key = (bold, size)
        if key not in self._cache:
            path = self.bold_path if bold else self.regular_path
            if path:
                try:
                    self._cache[key] = ImageFont.truetype(path, size=size)
                except Exception:
                    self._cache[key] = ImageFont.load_default()
            else:
                self._cache[key] = ImageFont.load_default()
        return self._cache[key]


fonts = FontPalette()


def _text_width(text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> float:
    if not text:
        return 0.0
    try:
        return float(font.getlength(text))
    except Exception:
        bbox = font.getbbox(text)
        return float(bbox[2] - bbox[0])


def _truncate_text(text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_width: int) -> str:
    if _text_width(text, font) <= max_width:
        return text
    ellipsis = "..."
    ell_w = _text_width(ellipsis, font)
    out = ""
    for ch in text:
        if _text_width(out + ch, font) + ell_w > max_width:
            break
        out += ch
    return out + ellipsis


def _wrap_plain_text(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int | None = None,
) -> list[str]:
    lines: list[str] = []
    for para in text.splitlines() or [""]:
        if not para:
            lines.append("")
            continue
        cur = ""
        for ch in para:
            if cur and _text_width(cur + ch, font) > max_width:
                lines.append(cur)
                cur = ch
            else:
                cur += ch
        if cur:
            lines.append(cur)

    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _truncate_text(lines[-1], font, max_width)
    return lines


def _make_rounded_image(img: Image.Image, radius: int) -> Image.Image:
    rgba = img.convert("RGBA")
    mask = Image.new("L", rgba.size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([(0, 0), (rgba.width - 1, rgba.height - 1)], radius=radius, fill=255)
    result = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    result.paste(rgba, (0, 0), mask)
    return result


def _make_circle_avatar(img: Image.Image | None, size: int) -> Image.Image:
    if img is None:
        avatar = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(avatar)
        draw.ellipse([(0, 0), (size - 1, size - 1)], fill=(251, 114, 153, 255))
        return avatar

    fitted = ImageOps.fit(img.convert("RGBA"), (size, size), method=Image.Resampling.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse([(0, 0), (size - 1, size - 1)], fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(fitted, (0, 0), mask)
    return out


async def _download_images(urls: set[str]) -> dict[str, Image.Image]:
    results: dict[str, Image.Image] = {}
    valid_urls = [u for u in urls if u and u.startswith("http")]
    if not valid_urls:
        return results

    sem = asyncio.Semaphore(10)

    async def fetch_one(client: httpx.AsyncClient, url: str) -> None:
        async with sem:
            try:
                resp = await client.get(url, headers=HTTP_HEADERS)
                resp.raise_for_status()
                im = Image.open(io.BytesIO(resp.content))
                im.load()
                results[url] = im.convert("RGBA")
            except Exception as exc:
                logger.warning("下载图片失败 %s: %s", url, exc)

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        await asyncio.gather(*(fetch_one(client, u) for u in valid_urls))
    return results


def _collect_urls(dyn: ParsedDynamic, urls: set[str]) -> None:
    if dyn.author_face:
        urls.add(dyn.author_face)
    for seg in dyn.segments:
        if seg.kind == "emoji" and seg.emoji_url:
            urls.add(seg.emoji_url)
    for img in dyn.images[:9]:
        urls.add(img)
    for img in dyn.opus_top_images:
        urls.add(img)
    for para in dyn.opus_paragraphs:
        for img in para.images:
            urls.add(img)
        for seg in para.segments:
            if seg.kind == "emoji" and seg.emoji_url:
                urls.add(seg.emoji_url)
    if dyn.video and dyn.video.cover:
        urls.add(dyn.video.cover)
    if dyn.article and dyn.article.cover:
        urls.add(dyn.article.cover)
    if dyn.live and dyn.live.cover:
        urls.add(dyn.live.cover)
    if dyn.additional and dyn.additional.cover:
        urls.add(dyn.additional.cover)
    if dyn.orig:
        _collect_urls(dyn.orig, urls)


def _layout_rich_text(
    segments: list[RichTextSegment],
    default_font_size: int,
    max_width: int,
) -> list[dict[str, Any]]:
    """将富文本段落按像素宽度切分为行，支持普通/高亮/彩色/粗体/多字号与行内表情"""
    lines: list[dict[str, Any]] = [{"tokens": [], "width": 0.0, "max_size": default_font_size}]

    def new_line() -> None:
        lines.append({"tokens": [], "width": 0.0, "max_size": default_font_size})

    for seg in segments:
        seg_size = seg.font_size or default_font_size
        if seg.kind == "emoji" and seg.emoji_url:
            emoji_size = int(seg_size * 1.18)
            w = float(emoji_size + 2)
            if lines[-1]["width"] > 0 and lines[-1]["width"] + w > max_width:
                new_line()
            lines[-1]["tokens"].append(
                {
                    "type": "emoji",
                    "url": seg.emoji_url,
                    "text": seg.text,
                    "width": w,
                    "size": emoji_size,
                }
            )
            lines[-1]["width"] += w
            lines[-1]["max_size"] = max(lines[-1]["max_size"], seg_size)
        else:
            color = seg.color or (BILI_BLUE if seg.kind == "highlight" else TEXT_PRIMARY)
            font = fonts.get(seg_size, bold=seg.bold)
            for ch in seg.text:
                if ch == "\r":
                    continue
                if ch == "\n":
                    new_line()
                    continue
                w = _text_width(ch, font)
                if lines[-1]["width"] > 0 and lines[-1]["width"] + w > max_width:
                    new_line()
                line = lines[-1]
                toks = line["tokens"]
                if (
                    toks
                    and toks[-1]["type"] == "text"
                    and toks[-1]["color"] == color
                    and toks[-1]["bold"] == seg.bold
                    and toks[-1]["size"] == seg_size
                ):
                    toks[-1]["text"] += ch
                    toks[-1]["width"] += w
                else:
                    toks.append(
                        {
                            "type": "text",
                            "text": ch,
                            "color": color,
                            "bold": seg.bold,
                            "size": seg_size,
                            "font": font,
                            "width": w,
                        }
                    )
                line["width"] += w
                line["max_size"] = max(line["max_size"], seg_size)

    while len(lines) > 1 and not lines[-1]["tokens"]:
        lines.pop()
    return lines


def _render_rich_text_block(
    segments: list[RichTextSegment],
    width: int,
    img_map: dict[str, Image.Image],
    font_size: int = 24,
    line_height: int = 36,
    bg_color: tuple[int, int, int] = BG_CARD,
    align: int = 0,
) -> Image.Image | None:
    if not segments:
        return None

    lines = _layout_rich_text(segments, font_size, width)
    if not any(ln["tokens"] for ln in lines):
        return None

    row_heights = [max(line_height, int(ln["max_size"] * 1.48)) for ln in lines]
    total_h = sum(row_heights)
    canvas = Image.new("RGBA", (width, total_h), (*bg_color, 255))
    draw = ImageDraw.Draw(canvas)

    y = 0
    for ln, rh in zip(lines, row_heights):
        if align == 1:
            x = max(0.0, (width - ln["width"]) / 2.0)
        elif align == 2:
            x = max(0.0, width - ln["width"])
        else:
            x = 0.0

        for token in ln["tokens"]:
            if token["type"] == "text":
                ty = y + max(0, (rh - token["size"]) // 2 - 2)
                draw.text((x, ty), token["text"], font=token["font"], fill=token["color"])
                x += token["width"]
            elif token["type"] == "emoji":
                e_size = token["size"]
                e_img = img_map.get(token["url"])
                if e_img is not None:
                    resized = e_img.resize((e_size, e_size), Image.Resampling.LANCZOS)
                    ey = y + max(0, (rh - e_size) // 2)
                    canvas.paste(resized, (int(x) + 1, ey), resized)
                else:
                    fallback_font = fonts.get(font_size, bold=False)
                    draw.text((x, y + 2), token.get("text", ""), font=fallback_font, fill=TEXT_SECONDARY)
                x += token["width"]
        y += rh

    return canvas


def _render_topic_pill(topic_name: str, bg_color: tuple[int, int, int]) -> Image.Image:
    font = fonts.get(20, bold=False)
    label = f"# {topic_name}"
    tw = int(_text_width(label, font))
    pill_w = tw + 26
    pill_h = 34
    canvas = Image.new("RGBA", (pill_w, pill_h), (*bg_color, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([(0, 0), (pill_w - 1, pill_h - 1)], radius=17, fill=BILI_TOPIC_BG)
    draw.text((13, 5), label, font=font, fill=BILI_BLUE)
    return canvas


def _render_images_grid(
    image_urls: list[str],
    width: int,
    img_map: dict[str, Image.Image],
    bg_color: tuple[int, int, int] = BG_CARD,
) -> Image.Image | None:
    imgs = [img_map[u] for u in image_urls[:9] if u in img_map]
    if not imgs:
        return None

    count = len(imgs)
    gap = 10

    # 单图：按原比例自适应显示
    if count == 1:
        im = imgs[0]
        target_w = min(width, max(360, int(width * 0.92)))
        scale = target_w / im.width
        target_h = int(im.height * scale)
        is_long = False
        max_h = 1280
        if target_h > max_h:
            is_long = True
            resized = im.resize((target_w, target_h), Image.Resampling.LANCZOS)
            cropped = resized.crop((0, 0, target_w, max_h))
            target_h = max_h
        else:
            cropped = im.resize((target_w, max(1, target_h)), Image.Resampling.LANCZOS)

        rounded = _make_rounded_image(cropped, radius=12)
        if is_long:
            d = ImageDraw.Draw(rounded)
            badge_font = fonts.get(18, bold=True)
            bw, bh = 58, 30
            bx, by = target_w - bw - 12, target_h - bh - 12
            d.rounded_rectangle([(bx, by), (bx + bw, by + bh)], radius=6, fill=(0, 0, 0, 170))
            d.text((bx + 11, by + 4), "长图", font=badge_font, fill=(255, 255, 255, 255))

        canvas = Image.new("RGBA", (width, target_h), (*bg_color, 255))
        canvas.paste(rounded, (0, 0), rounded)
        return canvas

    # 多图：2/4 张用 2 列，其余用 3 列
    cols = 2 if count in (2, 4) else 3
    rows = (count + cols - 1) // cols
    cell = (width - gap * (cols - 1)) // cols
    total_h = rows * cell + gap * (rows - 1)

    canvas = Image.new("RGBA", (width, total_h), (*bg_color, 255))
    for idx, im in enumerate(imgs):
        r = idx // cols
        c = idx % cols
        fitted = ImageOps.fit(im, (cell, cell), method=Image.Resampling.LANCZOS)
        rounded = _make_rounded_image(fitted, radius=10)
        canvas.paste(rounded, (c * (cell + gap), r * (cell + gap)), rounded)

    return canvas


def _render_video_card(
    video: VideoCard,
    width: int,
    img_map: dict[str, Image.Image],
    bg_color: tuple[int, int, int] = BG_CARD,
) -> Image.Image:
    cover_h = int(width * 9 / 16)
    title_font = fonts.get(24, bold=True)
    meta_font = fonts.get(19, bold=False)

    title_lines = _wrap_plain_text(video.title or "B站投稿视频", title_font, width - 32, max_lines=2)
    info_h = 18 + len(title_lines) * 32 + 34
    total_h = cover_h + info_h

    card = Image.new("RGBA", (width, total_h), (*BG_CARD, 255))
    draw = ImageDraw.Draw(card)

    # 封面区域
    cover_im = img_map.get(video.cover)
    if cover_im is not None:
        fitted = ImageOps.fit(cover_im, (width, cover_h), method=Image.Resampling.LANCZOS)
        card.paste(fitted, (0, 0))
    else:
        draw.rectangle([(0, 0), (width, cover_h)], fill=(224, 227, 232, 255))

    # 左上角粉色角标（投稿视频 / 番剧更新 / 合集更新等）
    badge_font = fonts.get(18, bold=True)
    badge_text = video.badge or "投稿视频"
    bw = int(_text_width(badge_text, badge_font)) + 20
    draw.rounded_rectangle([(14, 14), (14 + bw, 44)], radius=6, fill=(*BILI_PINK, 235))
    draw.text((24, 18), badge_text, font=badge_font, fill=(255, 255, 255, 255))

    # 右下角时长胶囊
    if video.duration:
        dur_font = fonts.get(18, bold=False)
        dw = int(_text_width(video.duration, dur_font)) + 18
        dx = width - dw - 14
        dy = cover_h - 42
        draw.rounded_rectangle([(dx, dy), (dx + dw, dy + 28)], radius=6, fill=(0, 0, 0, 170))
        draw.text((dx + 9, dy + 3), video.duration, font=dur_font, fill=(255, 255, 255, 255))

    # 中央半透明播放按钮圆圈
    cx, cy, cr = width // 2, cover_h // 2, 34
    draw.ellipse([(cx - cr, cy - cr), (cx + cr, cy + cr)], fill=(0, 0, 0, 130))
    draw.polygon([(cx - 10, cy - 14), (cx - 10, cy + 14), (cx + 16, cy)], fill=(255, 255, 255, 240))

    # 底部信息区
    draw.rectangle([(0, cover_h), (width, total_h)], fill=(*BG_CARD, 255))
    y = cover_h + 14
    for line in title_lines:
        draw.text((16, y), line, font=title_font, fill=TEXT_PRIMARY)
        y += 32

    meta_parts = []
    if video.play_text:
        meta_parts.append(f"播放 {video.play_text}")
    if video.danmaku_text:
        meta_parts.append(f"弹幕 {video.danmaku_text}")
    if video.bvid:
        meta_parts.append(video.bvid)
    meta_str = "   ·   ".join(meta_parts) if meta_parts else "点击扫码观看视频"
    draw.text((16, y + 4), meta_str, font=meta_font, fill=TEXT_MUTED)

    rounded = _make_rounded_image(card, radius=12)
    outer = Image.new("RGBA", (width, total_h), (*bg_color, 255))
    outer.paste(rounded, (0, 0), rounded)
    ImageDraw.Draw(outer).rounded_rectangle(
        [(0, 0), (width - 1, total_h - 1)],
        radius=12,
        outline=(*BORDER_COLOR, 255),
        width=1,
    )
    return outer


def _render_article_card(
    article: ArticleCard,
    width: int,
    img_map: dict[str, Image.Image],
    bg_color: tuple[int, int, int] = BG_CARD,
) -> Image.Image:
    cover_im = img_map.get(article.cover) if article.cover else None
    has_cover = cover_im is not None
    cover_h = int(width * 0.42) if has_cover else 0

    title_font = fonts.get(24, bold=True)
    desc_font = fonts.get(20, bold=False)
    tag_font = fonts.get(17, bold=True)

    title_lines = _wrap_plain_text(article.title or "B站专栏", title_font, width - 32, max_lines=2)
    desc_lines = _wrap_plain_text(article.desc, desc_font, width - 32, max_lines=2) if article.desc else []

    info_h = 20 + len(title_lines) * 32 + (len(desc_lines) * 28 + 8 if desc_lines else 0) + 14
    total_h = cover_h + info_h

    card = Image.new("RGBA", (width, total_h), (*BG_CARD, 255))
    draw = ImageDraw.Draw(card)

    if has_cover and cover_im is not None:
        fitted = ImageOps.fit(cover_im, (width, cover_h), method=Image.Resampling.LANCZOS)
        card.paste(fitted, (0, 0))
        bw = int(_text_width(article.label, tag_font)) + 20
        draw.rounded_rectangle([(14, 14), (14 + bw, 42)], radius=6, fill=(*BILI_BLUE, 235))
        draw.text((24, 17), article.label, font=tag_font, fill=(255, 255, 255, 255))

    y = cover_h + 16
    for line in title_lines:
        draw.text((16, y), line, font=title_font, fill=TEXT_PRIMARY)
        y += 32
    if desc_lines:
        y += 4
        for line in desc_lines:
            draw.text((16, y), line, font=desc_font, fill=TEXT_SECONDARY)
            y += 28

    rounded = _make_rounded_image(card, radius=12)
    outer = Image.new("RGBA", (width, total_h), (*bg_color, 255))
    outer.paste(rounded, (0, 0), rounded)
    ImageDraw.Draw(outer).rounded_rectangle(
        [(0, 0), (width - 1, total_h - 1)],
        radius=12,
        outline=(*BORDER_COLOR, 255),
        width=1,
    )
    return outer


def _render_live_card(
    live: LiveCard,
    width: int,
    img_map: dict[str, Image.Image],
    bg_color: tuple[int, int, int] = BG_CARD,
) -> Image.Image:
    cover_h = int(width * 9 / 16)
    title_font = fonts.get(24, bold=True)
    meta_font = fonts.get(19, bold=False)
    badge_font = fonts.get(18, bold=True)

    title_lines = _wrap_plain_text(live.title or "正在直播", title_font, width - 32, max_lines=2)
    info_h = 18 + len(title_lines) * 32 + 34
    total_h = cover_h + info_h

    card = Image.new("RGBA", (width, total_h), (*BG_CARD, 255))
    draw = ImageDraw.Draw(card)

    cover_im = img_map.get(live.cover)
    if cover_im is not None:
        fitted = ImageOps.fit(cover_im, (width, cover_h), method=Image.Resampling.LANCZOS)
        card.paste(fitted, (0, 0))
    else:
        draw.rectangle([(0, 0), (width, cover_h)], fill=(235, 224, 232, 255))

    badge_text = "直播中" if live.live_status == 1 else "直播回放"
    badge_color = LIVE_PINK if live.live_status == 1 else TEXT_MUTED
    bw = int(_text_width(badge_text, badge_font)) + 20
    draw.rounded_rectangle([(14, 14), (14 + bw, 44)], radius=6, fill=(*badge_color, 240))
    draw.text((24, 18), badge_text, font=badge_font, fill=(255, 255, 255, 255))

    y = cover_h + 14
    for line in title_lines:
        draw.text((16, y), line, font=title_font, fill=TEXT_PRIMARY)
        y += 32

    meta = "   ·   ".join(p for p in [live.area_name, f"{live.online_text} 人看过" if live.online_text else ""] if p)
    draw.text((16, y + 4), meta or "哔哩哔哩直播", font=meta_font, fill=TEXT_MUTED)

    rounded = _make_rounded_image(card, radius=12)
    outer = Image.new("RGBA", (width, total_h), (*bg_color, 255))
    outer.paste(rounded, (0, 0), rounded)
    ImageDraw.Draw(outer).rounded_rectangle(
        [(0, 0), (width - 1, total_h - 1)],
        radius=12,
        outline=(*BORDER_COLOR, 255),
        width=1,
    )
    return outer


def _render_header(
    dyn: ParsedDynamic,
    width: int,
    img_map: dict[str, Image.Image],
    compact: bool = False,
    bg_color: tuple[int, int, int] = BG_CARD,
) -> Image.Image:
    avatar_size = 44 if compact else 64
    h = avatar_size + 4
    canvas = Image.new("RGBA", (width, h), (*bg_color, 255))
    draw = ImageDraw.Draw(canvas)

    avatar = _make_circle_avatar(img_map.get(dyn.author_face), avatar_size)
    canvas.paste(avatar, (0, 2), avatar)

    text_x = avatar_size + (14 if compact else 18)
    name_font = fonts.get(22 if compact else 26, bold=True)
    sub_font = fonts.get(18 if compact else 20, bold=False)

    name_color = BILI_PINK if dyn.is_vip else TEXT_PRIMARY
    display_name = f"@{dyn.author_name}" if compact else dyn.author_name
    max_name_w = width - text_x - (10 if compact else 110)
    draw.text((text_x, 2 if compact else 4), _truncate_text(display_name, name_font, max_name_w), font=name_font, fill=name_color)

    sub_parts = [p for p in [dyn.pub_time, dyn.pub_action] if p]
    sub_text = "  ·  ".join(sub_parts)
    draw.text((text_x, 28 if compact else 38), _truncate_text(sub_text, sub_font, width - text_x), font=sub_font, fill=TEXT_MUTED)

    if not compact:
        # 右上角 B站动态粉色小标签
        tag_font = fonts.get(17, bold=True)
        tag = "B站动态"
        tw = int(_text_width(tag, tag_font)) + 20
        tx = width - tw
        draw.rounded_rectangle([(tx, 10), (width - 1, 38)], radius=14, fill=(255, 240, 244, 255))
        draw.text((tx + 10, 13), tag, font=tag_font, fill=BILI_PINK)

    return canvas


def _render_opus_image_para(
    urls: list[str],
    comments: list[str],
    width: int,
    img_map: dict[str, Image.Image],
    bg_color: tuple[int, int, int],
) -> Image.Image | None:
    imgs = [(u, img_map[u], comments[idx] if idx < len(comments) else "") for idx, u in enumerate(urls) if u in img_map]
    if not imgs:
        return None

    if len(imgs) > 1:
        return _render_images_grid([u for u, _, _ in imgs], width=width, img_map=img_map, bg_color=bg_color)

    _, im, comment = imgs[0]
    # 细长装饰分隔线图：居中原比例绘制，不强行放大拉伸或圆角裁切
    if im.height <= 45 and im.width / max(1, im.height) >= 8:
        tw = min(width, im.width)
        th = max(2, int(im.height * (tw / im.width)))
        resized = im.resize((tw, th), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (width, th + 8), (*bg_color, 255))
        canvas.paste(resized, ((width - tw) // 2, 4), resized)
        return canvas

    target_w = width
    scale = target_w / max(1, im.width)
    target_h = max(1, int(im.height * scale))
    max_h = 2400
    if target_h > max_h:
        resized = im.resize((target_w, target_h), Image.Resampling.LANCZOS).crop((0, 0, target_w, max_h))
        target_h = max_h
    else:
        resized = im.resize((target_w, target_h), Image.Resampling.LANCZOS)

    rounded = _make_rounded_image(resized, radius=10)
    comment_h = 0
    comment_lines: list[str] = []
    c_font = fonts.get(18, bold=False)
    if comment:
        comment_lines = _wrap_plain_text(comment, c_font, width - 20, max_lines=3)
        comment_h = 8 + len(comment_lines) * 26

    canvas = Image.new("RGBA", (width, target_h + comment_h), (*bg_color, 255))
    canvas.paste(rounded, (0, 0), rounded)
    if comment_lines:
        draw = ImageDraw.Draw(canvas)
        cy = target_h + 8
        for line in comment_lines:
            lw = _text_width(line, c_font)
            draw.text((max(0.0, (width - lw) / 2.0), cy), line, font=c_font, fill=TEXT_MUTED)
            cy += 26
    return canvas


def _render_opus_paragraphs(
    paragraphs: list[OpusParagraph],
    width: int,
    img_map: dict[str, Image.Image],
    bg_color: tuple[int, int, int],
    compact: bool = False,
) -> list[tuple[Image.Image, int]]:
    blocks: list[tuple[Image.Image, int]] = []
    base_size = 21 if compact else 24
    base_lh = 32 if compact else 36

    for para in paragraphs:
        if para.kind == "text":
            if para.is_quote:
                inner_w = width - 28
                txt_blk = _render_rich_text_block(
                    para.segments,
                    width=inner_w,
                    img_map=img_map,
                    font_size=base_size - 1,
                    line_height=base_lh - 2,
                    bg_color=BG_ORIG,
                    align=para.align,
                )
                if txt_blk is not None:
                    q_h = txt_blk.height + 20
                    q_img = Image.new("RGBA", (width, q_h), (*bg_color, 255))
                    qd = ImageDraw.Draw(q_img)
                    qd.rounded_rectangle([(0, 0), (width - 1, q_h - 1)], radius=8, fill=(*BG_ORIG, 255))
                    qd.rectangle([(0, 8), (5, q_h - 8)], fill=(*BILI_BLUE, 255))
                    q_img.paste(txt_blk, (18, 10), txt_blk)
                    blocks.append((q_img, 14))
            else:
                txt_blk = _render_rich_text_block(
                    para.segments,
                    width=width,
                    img_map=img_map,
                    font_size=base_size,
                    line_height=base_lh,
                    bg_color=bg_color,
                    align=para.align,
                )
                if txt_blk is not None:
                    blocks.append((txt_blk, 14))
        elif para.kind == "image":
            img_blk = _render_opus_image_para(para.images, para.comments, width=width, img_map=img_map, bg_color=bg_color)
            if img_blk is not None:
                blocks.append((img_blk, 16))
        elif para.kind == "line":
            line_img = Image.new("RGBA", (width, 16), (*bg_color, 255))
            ImageDraw.Draw(line_img).line([(20, 8), (width - 20, 8)], fill=(*DIVIDER_COLOR, 255), width=2)
            blocks.append((line_img, 14))

    return blocks


def _render_additional_card(
    add: AdditionalCard,
    width: int,
    img_map: dict[str, Image.Image],
    bg_color: tuple[int, int, int] = BG_CARD,
) -> Image.Image:
    pad = 14
    cover_im = img_map.get(add.cover) if add.cover else None
    has_cover = cover_im is not None
    thumb_w = 132 if has_cover else 0
    thumb_h = 84 if has_cover else 0
    text_x = pad + (thumb_w + 14 if has_cover else 0)
    text_w = width - text_x - pad

    badge_font = fonts.get(16, bold=True)
    title_font = fonts.get(21, bold=True)
    desc_font = fonts.get(18, bold=False)

    title_lines = _wrap_plain_text(add.title or add.badge or "相关内容", title_font, text_w, max_lines=2)
    meta_text = "  ·  ".join(p for p in [add.desc1, add.desc2] if p)
    content_h = (26 if add.badge else 0) + len(title_lines) * 28 + (24 if meta_text else 0)
    card_h = max(pad * 2 + content_h, pad * 2 + thumb_h)

    canvas = Image.new("RGBA", (width, card_h), (*bg_color, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        [(0, 0), (width - 1, card_h - 1)],
        radius=10,
        fill=(*BG_ORIG, 255),
        outline=(*BORDER_COLOR, 255),
        width=1,
    )

    if has_cover and cover_im is not None:
        fitted = ImageOps.fit(cover_im, (thumb_w, thumb_h), method=Image.Resampling.LANCZOS)
        rounded = _make_rounded_image(fitted, radius=8)
        canvas.paste(rounded, (pad, (card_h - thumb_h) // 2), rounded)

    y = pad
    if add.badge:
        bw = int(_text_width(add.badge, badge_font)) + 16
        draw.rounded_rectangle([(text_x, y), (text_x + bw, y + 24)], radius=5, fill=(*BILI_TOPIC_BG, 255))
        draw.text((text_x + 8, y + 3), add.badge, font=badge_font, fill=BILI_BLUE)
        y += 30

    for line in title_lines:
        draw.text((text_x, y), line, font=title_font, fill=TEXT_PRIMARY)
        y += 28

    if meta_text:
        draw.text((text_x, y + 2), _truncate_text(meta_text, desc_font, text_w), font=desc_font, fill=TEXT_MUTED)

    return canvas


def _render_invalid_tips(tips: str, width: int, bg_color: tuple[int, int, int] = BG_CARD) -> Image.Image:
    font = fonts.get(21, bold=False)
    h = 56
    canvas = Image.new("RGBA", (width, h), (*bg_color, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([(0, 0), (width - 1, h - 1)], radius=10, fill=(240, 241, 243, 255))
    draw.text((16, 16), _truncate_text(tips, font, width - 32), font=font, fill=TEXT_MUTED)
    return canvas


def _render_body_blocks(
    dyn: ParsedDynamic,
    width: int,
    img_map: dict[str, Image.Image],
    bg_color: tuple[int, int, int],
    compact: bool = False,
) -> list[tuple[Image.Image, int]]:
    """返回 [(区块图片, 下方间距), ...]"""
    blocks: list[tuple[Image.Image, int]] = []

    if dyn.invalid_tips:
        blocks.append((_render_invalid_tips(dyn.invalid_tips, width, bg_color), 14))
        return blocks

    if dyn.topic_name:
        blocks.append((_render_topic_pill(dyn.topic_name, bg_color), 12))

    # 完整 Opus 长图文渲染模式
    if dyn.opus_paragraphs:
        if dyn.opus_top_images:
            if len(dyn.opus_top_images) > 1:
                top_blk = _render_images_grid(dyn.opus_top_images, width=width, img_map=img_map, bg_color=bg_color)
            else:
                top_blk = _render_opus_image_para(dyn.opus_top_images, [], width=width, img_map=img_map, bg_color=bg_color)
            if top_blk is not None:
                blocks.append((top_blk, 18))

        if dyn.title:
            t_font = fonts.get(25 if compact else 30, bold=True)
            t_lines = _wrap_plain_text(dyn.title, t_font, width)
            lh = 36 if compact else 42
            t_img = Image.new("RGBA", (width, len(t_lines) * lh), (*bg_color, 255))
            td = ImageDraw.Draw(t_img)
            for i, line in enumerate(t_lines):
                td.text((0, i * lh), line, font=t_font, fill=TEXT_PRIMARY)
            blocks.append((t_img, 16))

        blocks.extend(_render_opus_paragraphs(dyn.opus_paragraphs, width=width, img_map=img_map, bg_color=bg_color, compact=compact))
        if dyn.additional is not None:
            blocks.append((_render_additional_card(dyn.additional, width=width, img_map=img_map, bg_color=bg_color), 16))
        return blocks

    if dyn.title:
        t_font = fonts.get(24 if compact else 28, bold=True)
        t_lines = _wrap_plain_text(dyn.title, t_font, width)
        lh = 34 if compact else 38
        t_img = Image.new("RGBA", (width, len(t_lines) * lh), (*bg_color, 255))
        td = ImageDraw.Draw(t_img)
        for i, line in enumerate(t_lines):
            td.text((0, i * lh), line, font=t_font, fill=TEXT_PRIMARY)
        blocks.append((t_img, 10))

    text_block = _render_rich_text_block(
        dyn.segments,
        width=width,
        img_map=img_map,
        font_size=22 if compact else 24,
        line_height=33 if compact else 36,
        bg_color=bg_color,
    )
    if text_block is not None:
        blocks.append((text_block, 16))

    if dyn.images:
        grid = _render_images_grid(dyn.images, width=width, img_map=img_map, bg_color=bg_color)
        if grid is not None:
            blocks.append((grid, 16))

    if dyn.video is not None:
        blocks.append((_render_video_card(dyn.video, width=width, img_map=img_map, bg_color=bg_color), 16))

    if dyn.article is not None:
        blocks.append((_render_article_card(dyn.article, width=width, img_map=img_map, bg_color=bg_color), 16))

    if dyn.live is not None:
        blocks.append((_render_live_card(dyn.live, width=width, img_map=img_map, bg_color=bg_color), 16))

    if dyn.additional is not None:
        blocks.append((_render_additional_card(dyn.additional, width=width, img_map=img_map, bg_color=bg_color), 16))

    return blocks


def _render_orig_card(
    orig: ParsedDynamic,
    width: int,
    img_map: dict[str, Image.Image],
) -> Image.Image:
    pad = 20
    inner_w = width - pad * 2
    blocks: list[tuple[Image.Image, int]] = []
    blocks.append((_render_header(orig, inner_w, img_map, compact=True, bg_color=BG_ORIG), 14))
    blocks.extend(_render_body_blocks(orig, inner_w, img_map, bg_color=BG_ORIG, compact=True))

    content_h = sum(b.height + sp for b, sp in blocks) - (blocks[-1][1] if blocks else 0)
    total_h = pad * 2 + max(content_h, 40)

    canvas = Image.new("RGBA", (width, total_h), (*BG_CARD, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([(0, 0), (width - 1, total_h - 1)], radius=12, fill=(*BG_ORIG, 255))

    y = pad
    for blk, sp in blocks:
        canvas.paste(blk, (pad, y), blk)
        y += blk.height + sp

    return canvas


def _render_footer(dyn: ParsedDynamic, width: int) -> Image.Image:
    qr_size = 92
    h = 114
    canvas = Image.new("RGBA", (width, h), (*BG_CARD, 255))
    draw = ImageDraw.Draw(canvas)

    draw.line([(0, 0), (width, 0)], fill=(*DIVIDER_COLOR, 255), width=2)

    title_font = fonts.get(20, bold=True)
    sub_font = fonts.get(17, bold=False)

    draw.text((0, 22), "扫一扫查看 B站原动态", font=title_font, fill=TEXT_SECONDARY)
    url_text = dyn.dynamic_url or f"https://space.bilibili.com/{dyn.uid}/dynamic"
    draw.text((0, 52), _truncate_text(url_text, sub_font, width - qr_size - 24), font=sub_font, fill=BILI_BLUE)
    gen_str = f"UID {dyn.uid}  ·  抓取于 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    draw.text((0, 79), gen_str, font=sub_font, fill=TEXT_MUTED)

    # 生成二维码
    qr = qrcode.QRCode(border=1, box_size=4)
    qr.add_data(url_text)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#18191C", back_color="white").convert("RGBA")
    qr_img = qr_img.resize((qr_size, qr_size), Image.Resampling.NEAREST)
    canvas.paste(qr_img, (width - qr_size, 14), qr_img)

    return canvas


async def render_dynamic_to_image(dyn: ParsedDynamic, output_path: Path) -> Path:
    """异步下载素材并使用 Pillow 绘制高还原 B站动态卡片长图"""
    urls: set[str] = set()
    _collect_urls(dyn, urls)
    img_map = await _download_images(urls)

    blocks: list[tuple[Image.Image, int]] = []
    blocks.append((_render_header(dyn, CONTENT_WIDTH, img_map, compact=False, bg_color=BG_CARD), 20))
    blocks.extend(_render_body_blocks(dyn, CONTENT_WIDTH, img_map, bg_color=BG_CARD, compact=False))

    if dyn.orig is not None:
        blocks.append((_render_orig_card(dyn.orig, CONTENT_WIDTH, img_map), 18))

    blocks.append((_render_footer(dyn, CONTENT_WIDTH), 0))

    card_inner_h = sum(b.height + sp for b, sp in blocks)
    card_h = CARD_PAD * 2 + card_inner_h

    total_w = CARD_WIDTH + OUTER_PAD * 2
    total_h = card_h + OUTER_PAD * 2

    root = Image.new("RGBA", (total_w, total_h), (*BG_OUTER, 255))
    draw = ImageDraw.Draw(root)

    # 主白色圆角卡片 + 柔和边框
    card_rect = [(OUTER_PAD, OUTER_PAD), (OUTER_PAD + CARD_WIDTH - 1, OUTER_PAD + card_h - 1)]
    draw.rounded_rectangle(card_rect, radius=18, fill=(*BG_CARD, 255), outline=(*BORDER_COLOR, 255), width=1)

    y = OUTER_PAD + CARD_PAD
    x = OUTER_PAD + CARD_PAD
    for blk, sp in blocks:
        root.paste(blk, (x, y), blk)
        y += blk.height + sp

    output_path.parent.mkdir(parents=True, exist_ok=True)
    _save_optimized_image(root.convert("RGB"), output_path)
    return output_path


def _save_optimized_image(
    rgb: Image.Image,
    output_path: Path,
    png_soft_limit_bytes: int = 6 * 1024 * 1024,
    max_bytes: int = 12 * 1024 * 1024,
) -> None:
    """
    智能保存拼图：
    - 常规短图优先保存无损 PNG（文字最锐利）；
    - 超长动态若高度 > 8000px 或 PNG 体积 > 6MB，自动转为高画质 JPEG 并控在 12MB 以内，
      避免撞上 QQ Highway 30MB 单图上传上限（error_code=921）。
    """
    w, h = rgb.size
    use_jpeg = h > 8000

    if not use_jpeg:
        buf = io.BytesIO()
        rgb.save(buf, format="PNG", optimize=True)
        raw = buf.getvalue()
        if len(raw) <= png_soft_limit_bytes:
            output_path.write_bytes(raw)
            return

    # JPEG 单边硬件限制 65500px，极端超长图先安全等比缩放
    img = rgb
    if img.height > 60000:
        scale = 60000 / img.height
        img = img.resize((max(1, int(img.width * scale)), 60000), Image.Resampling.LANCZOS)

    for quality in (90, 85, 80, 75, 68):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
        raw = buf.getvalue()
        if len(raw) <= max_bytes or quality == 68:
            if len(raw) > max_bytes:
                # 极端情况继续微缩尺寸，确保远低于 QQ 30MB 限制
                scale = (max_bytes / len(raw)) ** 0.5 * 0.92
                resized = img.resize(
                    (max(360, int(img.width * scale)), max(360, int(img.height * scale))),
                    Image.Resampling.LANCZOS,
                )
                buf2 = io.BytesIO()
                resized.save(buf2, format="JPEG", quality=75, optimize=True)
                raw = buf2.getvalue()
            logger.info(
                "超长拼图已自动启用高画质 JPEG 压缩 (%dx%d -> %.2f MB, q=%d)",
                w,
                h,
                len(raw) / (1024 * 1024),
                quality,
            )
            output_path.write_bytes(raw)
            return
