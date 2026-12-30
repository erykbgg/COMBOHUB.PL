mport io
import os
import textwrap
import aiohttp
from PIL import Image, ImageDraw, ImageFont

import config as cfg

CARD_W = 1280
CARD_H = 720
BANNER_H = 310


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "arialbd.ttf" if bold else "arial.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


async def fetch_avatar_bytes(url: str) -> bytes | None:
    if not url:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    return await resp.read()
    except Exception:
        return None
    return None


def render_suggestion_card(
    author_name: str,
    content: str,
    created_at_str: str,
    yes_count: int,
    no_count: int,
    avatar_bytes: bytes | None = None,
) -> io.BytesIO:
    # Tło ciemno-fioletowe
    img = Image.new("RGBA", (CARD_W, CARD_H), (18, 12, 34, 255))
    draw = ImageDraw.Draw(img)

    # Baner COMBOHUB.PL na górze
    if os.path.isfile(cfg.BANNER_FILE):
        try:
            banner = Image.open(cfg.BANNER_FILE).convert("RGBA")
            bw, bh = banner.size
            scale = max(CARD_W / bw, BANNER_H / bh)
            nw, nh = int(bw * scale), int(bh * scale)
            banner = banner.resize((nw, nh), Image.Resampling.LANCZOS)
            left = (nw - CARD_W) // 2
            top = (nh - BANNER_H) // 2
            banner = banner.crop((left, top, left + CARD_W, top + BANNER_H))
            img.paste(banner, (0, 0))
        except Exception:
            pass

    # Delikatny gradient / przyciemnienie przejścia pod banerem
    overlay = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    for y in range(BANNER_H - 90, BANNER_H + 40):
        t = max(0.0, min(1.0, (y - (BANNER_H - 90)) / 130.0))
        alpha = int(t * 245)
        odraw.line([(0, y), (CARD_W, y)], fill=(18, 12, 34, alpha))
    img = Image.alpha_composite(img, overlay)
    draw = ImageDraw.Draw(img)

    # Główna karta propozycji (ciemno-fioletowa z neonową ramką)
    card_box = (36, 290, CARD_W - 36, CARD_H - 28)
    draw.rounded_rectangle(card_box, radius=24, fill=(28, 19, 48, 255), outline=(147, 71, 255, 255), width=3)

    font_badge = _load_font(22, bold=True)
    font_date = _load_font(22, bold=False)
    font_author = _load_font(36, bold=True)
    font_text = _load_font(26, bold=False)
    font_btn = _load_font(24, bold=True)
    font_footer = _load_font(21, bold=False)

    # Badge PROPOZYCJA
    draw.rounded_rectangle((74, 326, 290, 368), radius=10, fill=(65, 36, 120, 255), outline=(180, 120, 255, 255), width=2)
    draw.text((100, 334), "PROPOZYCJA", font=font_badge, fill=(235, 220, 255, 255))

    # Data i godzina po prawej
    date_w = draw.textlength(created_at_str, font=font_date)
    draw.text((CARD_W - 76 - date_w, 335), created_at_str, font=font_date, fill=(195, 178, 225, 255))

    # Avatar autora (bez czapki Mikołaja)
    av_size = 96
    av_x, av_y = 74, 396
    draw.rounded_rectangle((av_x - 3, av_y - 3, av_x + av_size + 3, av_y + av_size + 3), radius=18, outline=(168, 85, 247, 255), width=3)
    if avatar_bytes:
        try:
            av = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA").resize((av_size, av_size), Image.Resampling.LANCZOS)
            mask = Image.new("L", (av_size, av_size), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, av_size, av_size), radius=14, fill=255)
            img.paste(av, (av_x, av_y), mask)
        except Exception:
            draw.rounded_rectangle((av_x, av_y, av_x + av_size, av_y + av_size), radius=14, fill=(60, 40, 95, 255))
    else:
        draw.rounded_rectangle((av_x, av_y, av_x + av_size, av_y + av_size), radius=14, fill=(60, 40, 95, 255))

    # Nick autora
    clean_author = author_name.upper()[:28]
    draw.text((196, 398), clean_author, font=font_author, fill=(255, 255, 255, 255))

    # Treść propozycji (zawijana do 2–3 linii)
    wrapped_lines: list[str] = []
    for raw_line in (content or "").splitlines():
        wrapped_lines.extend(textwrap.wrap(raw_line, width=58) or [""])
    wrapped_lines = wrapped_lines[:3]
    text_y = 446
    for line in wrapped_lines:
        draw.text((196, text_y), line, font=font_text, fill=(224, 214, 242, 255))
        text_y += 32

    # Pasek głosowania TAK / NIE
    total = yes_count + no_count
    bar_y = 546
    yes_txt = f"TAK {yes_count}"
    no_txt = f"NIE {no_count}"

    # Zielony badge TAK
    draw.rounded_rectangle((74, bar_y, 204, bar_y + 48), radius=12, fill=(34, 197, 94, 255))
    yw = draw.textlength(yes_txt, font=font_btn)
    draw.text((74 + (130 - yw) / 2, bar_y + 10), yes_txt, font=font_btn, fill=(10, 26, 16, 255))

    # Czerwony badge NIE
    draw.rounded_rectangle((CARD_W - 204, bar_y, CARD_W - 74, bar_y + 48), radius=12, fill=(239, 68, 68, 255))
    nw = draw.textlength(no_txt, font=font_btn)
    draw.text((CARD_W - 204 + (130 - nw) / 2, bar_y + 10), no_txt, font=font_btn, fill=(255, 255, 255, 255))

    # Segmentowy pasek pomiędzy badge'ami
    segments = 24
    track_x1 = 224
    track_x2 = CARD_W - 224
    gap = 6
    seg_w = (track_x2 - track_x1 - gap * (segments - 1)) / segments
    if total > 0:
        yes_segs = round((yes_count / total) * segments)
    else:
        yes_segs = 0

    for i in range(segments):
        sx1 = track_x1 + i * (seg_w + gap)
        sx2 = sx1 + seg_w
        if total == 0:
            col = (56, 42, 86, 255)
        elif i < yes_segs:
            col = (34, 197, 94, 255)
        else:
            col = (239, 68, 68, 255)
        draw.rounded_rectangle((sx1, bar_y + 10, sx2, bar_y + 38), radius=5, fill=col)

    # Linia przerywana nad stopką
    dash_y = 618
    for dx in range(74, CARD_W - 74, 18):
        draw.line([(dx, dash_y), (min(dx + 10, CARD_W - 74), dash_y)], fill=(96, 68, 148, 255), width=2)

    # Stopka
    draw.text((74, 636), "PROPOZYCJE • COMBOHUB.PL", font=font_footer, fill=(182, 162, 218, 255))
    status_txt = "BRAK GŁOSÓW" if total == 0 else f"ŁĄCZNIE GŁOSÓW: {total}"
    sw = draw.textlength(status_txt, font=font_footer)
    draw.text((CARD_W - 74 - sw, 636), status_txt, font=font_footer, fill=(182, 162, 218, 255))

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return buf
