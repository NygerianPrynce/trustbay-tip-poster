"""Turn a raw phone clip into a finished vertical social video.

Steps: transcribe (whisper.cpp) -> trim dead air -> write title/caption ->
draw overlays (TIP #N stamp, header, word-by-word captions, follow CTA) ->
compose 1080x1920 MP4 with ffmpeg.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent
MODEL_PATH = ROOT / "models" / "ggml-base.en.bin"
W, H = 1080, 1920
FPS = 30


def log(msg: str, cb=None):
    print(msg, flush=True)
    if cb:
        cb(msg)


def run(cmd: list[str]) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd[:3])}...\n{p.stderr[-2000:]}")
    return p.stdout


def load_config() -> dict:
    return json.loads((ROOT / "config.json").read_text())


# --------------------------------------------------------------------------- fonts

_font_cache: dict = {}


def font(size: int, weight: str = "Bold") -> ImageFont.FreeTypeFont:
    key = (size, weight)
    if key not in _font_cache:
        p = ROOT / "fonts" / f"Poppins-{weight}.ttf"
        if not p.exists():
            p = ROOT / "fonts" / "Poppins-Bold.ttf"
        _font_cache[key] = ImageFont.truetype(str(p), size)
    return _font_cache[key]


def hex_rgb(h: str, a: int = 255):
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), a)


# --------------------------------------------------------------------------- probe

def probe(path: Path) -> dict:
    out = json.loads(run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:stream_side_data=rotation:format=duration",
        "-of", "json", str(path)]))
    st = out["streams"][0]
    w, h = st["width"], st["height"]
    rot = 0
    for sd in st.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(sd["rotation"])
    if abs(rot) in (90, 270):
        w, h = h, w
    return {"width": w, "height": h, "duration": float(out["format"]["duration"])}


# --------------------------------------------------------------------------- transcription

@dataclass
class Word:
    start: float
    end: float
    text: str


def transcribe(video: Path, work: Path) -> list[Word]:
    wav = work / "audio.wav"
    run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", "-ar", "16000", "-ac", "1", str(wav)])
    base = work / "words"
    run(["whisper-cli", "-m", str(MODEL_PATH), "-f", str(wav), "-ml", "1", "-sow",
         "-ojf", "-of", str(base), "-np"])
    data = json.loads((work / "words.json").read_text())
    words: list[Word] = []
    for seg in data.get("transcription", []):
        t = seg["text"].strip()
        if not t or re.fullmatch(r"[\[\(].*[\]\)]", t):  # [MUSIC], (laughs)...
            continue
        s = seg["offsets"]["from"] / 1000.0
        e = seg["offsets"]["to"] / 1000.0
        # whisper sometimes splits a word and punctuation into two segments
        if words and re.fullmatch(r"[.,!?;:'\"-]+", t):
            words[-1].text += t
            words[-1].end = e
            continue
        words.append(Word(s, e, t))
    return words


# --------------------------------------------------------------------------- title + caption

FALLBACK_TITLE = "Check This Before You Buy"
STOP = set("""a about actually after again all also alright always am an and any are as at be because been
before being but buy buying by can check could did do does doesn't don't doing end every for from get getting
going gonna good got guys had has have here home homes house how i if in into is it it's its just know learn
like little look lot make many me more most much my need new no not now of off ok okay on one only operate or
other otherwise our out really right see should so some somebody something sure than that that's the their
them then there these they they're thing things this those to today too up us very want was way we well were
what when where which while who will with without would you your you're yourself follow supposed doing job
important companies company made such""".split())


def guess_title(transcript: str) -> str:
    """No-AI fallback: build a title from the most-mentioned topic word."""
    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    for i, raw in enumerate(re.findall(r"[A-Za-z']+", transcript.lower())):
        if len(raw) < 4 or raw in STOP:
            continue
        counts[raw] = counts.get(raw, 0) + 1
        first.setdefault(raw, i)
    if not counts:
        return FALLBACK_TITLE
    word = max(counts, key=lambda w: (counts[w], -first[w]))
    if counts[word] < 2:
        return FALLBACK_TITLE
    if not word.endswith("s"):
        word += "s"
    return f"Check Your {word.title()}"


def build_caption(cfg: dict, tip_no: int, title: str, body: str, extra_tags: list[str] | None = None) -> str:
    tags = cfg.get("hashtags", "").split()
    for t in extra_tags or []:
        t = "#" + re.sub(r"[^A-Za-z0-9]", "", t)
        if len(t) > 2 and t.lower() not in {x.lower() for x in tags}:
            tags.append(t)
    book = f"Book your home inspection: {cfg['website']}" if cfg.get("website") else ""
    parts = [f"{cfg['series_name'].title()} #{tip_no}: {title}", body.strip(), book, " ".join(tags)]
    return "\n\n".join(p for p in parts if p)


def write_copy(transcript: str, tip_no: int, cfg: dict, title_hint: str | None) -> dict:
    """Return {'title', 'caption'}; uses Claude if an API key is configured."""
    hashtags = cfg.get("hashtags", "")
    if os.environ.get("ANTHROPIC_API_KEY") and transcript.strip():
        try:
            import anthropic

            client = anthropic.Anthropic()
            prompt = (
                f"A home inspector recorded a short social video, tip #{tip_no} in a series "
                "of tips for people buying a home. Transcript:\n\n"
                f"<transcript>{transcript}</transcript>\n\n"
                + (f"The inspector wants the title to be about: {title_hint}\n\n" if title_hint else "")
                + "Write:\n"
                "- title: 2-5 punchy words for the on-screen cover, Title Case, no tip number, "
                "no emoji (e.g. 'Test Your Door Stops').\n"
                "- caption: social post text, 2-4 short sentences in a friendly expert voice "
                "summarising the tip and why it matters, ending with a call to follow for more tips. "
                "No hashtags, at most one emoji. Only state what the transcript supports."
            )
            resp = client.messages.create(
                model="claude-opus-5-5",
                max_tokens=2000,
                output_config={
                    "effort": "low",
                    "format": {
                        "type": "json_schema",
                        "schema": {
                            "type": "object",
                            "properties": {"title": {"type": "string"}, "caption": {"type": "string"}},
                            "required": ["title", "caption"],
                            "additionalProperties": False,
                        },
                    },
                },
                messages=[{"role": "user", "content": prompt}],
            )
            if resp.stop_reason not in ("refusal", "max_tokens"):
                text = next(b.text for b in resp.content if b.type == "text")
                data = json.loads(text)
                title = data["title"].strip()
                caption = data["caption"].strip()
                return {"title": title, "caption": build_caption(cfg, tip_no, title, caption)}
        except Exception as e:  # fall through to template
            print(f"Claude copywriting failed, using template: {e}")

    title = (title_hint or "").strip() or guess_title(transcript)
    sentences = re.split(r"(?<=[.!?])\s+", transcript.strip())
    summary = " ".join(sentences[:3]).strip()
    body = (summary + "\n\nFollow for more tips before you buy your next home! 🏡").strip()
    return {"title": title, "caption": build_caption(cfg, tip_no, title, body)}


# --------------------------------------------------------------------------- drawing helpers

def text_size(d: ImageDraw.ImageDraw, txt: str, f) -> tuple[int, int]:
    b = d.textbbox((0, 0), txt, font=f)
    return b[2] - b[0], b[3] - b[1]


def wrap_to_width(d, txt: str, f, max_w: int) -> list[str]:
    words = txt.split()
    lines, cur = [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if text_size(d, trial, f)[0] <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def balanced(d, txt: str, f, max_w: int) -> list[str]:
    """Wrap, then even out line lengths so titles don't end with one orphan word."""
    lines = wrap_to_width(d, txt, f, max_w)
    if len(lines) != 2:
        return lines
    words = txt.split()
    best = None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        m = max(text_size(d, a, f)[0], text_size(d, b, f)[0])
        if m <= max_w and (best is None or m < best[0]):
            best = (m, [a, b])
    return best[1] if best else lines


def fit_lines(d, txt: str, max_w: int, max_lines: int, start: int, min_size: int = 40, weight="Bold"):
    size = start
    while size > min_size:
        f = font(size, weight)
        lines = balanced(d, txt, f, max_w)
        if len(lines) <= max_lines and all(text_size(d, l, f)[0] <= max_w for l in lines):
            return f, lines
        size -= 4
    f = font(min_size, weight)
    return f, wrap_to_width(d, txt, f, max_w)


def draw_centered_lines(d, lines, f, cx, top, fill, stroke=0, stroke_fill=(0, 0, 0, 255), gap=10):
    y = top
    for line in lines:
        w, h = text_size(d, line, f)
        bb = d.textbbox((0, 0), line, font=f)
        d.text((cx - w / 2 - bb[0], y - bb[1]), line, font=f, fill=fill,
               stroke_width=stroke, stroke_fill=stroke_fill)
        y += h + gap
    return y


def pill(d, cx, top, txt, f, fill, text_fill, pad_x=34, pad_y=18):
    w, h = text_size(d, txt, f)
    box = (cx - w / 2 - pad_x, top, cx + w / 2 + pad_x, top + h + pad_y * 2)
    d.rounded_rectangle(box, radius=(h + pad_y * 2) // 2, fill=fill)
    bb = d.textbbox((0, 0), txt, font=f)
    d.text((cx - w / 2 - bb[0], top + pad_y - bb[1]), txt, font=f, fill=text_fill)
    return box[3]


def shadowed(layer: Image.Image, radius=10, opacity=150) -> Image.Image:
    """Add a soft drop shadow under everything drawn in `layer`."""
    alpha = layer.split()[3]
    sh = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    sh.putalpha(alpha.point(lambda a: a * opacity // 255).filter(ImageFilter.GaussianBlur(radius)))
    out = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    out.alpha_composite(sh, (0, 6))
    out.alpha_composite(layer)
    return out


# --------------------------------------------------------------------------- layout

TOP_BAND = 470  # branding bar height (logo, website, tip badge, title)
BOTTOM_BAND = 150  # booking line at the bottom


@dataclass
class Layout:
    video_x: int
    video_y: int
    video_w: int
    video_h: int
    caption_y: int  # vertical centre of caption block
    portrait: bool


def make_layout(src_w: int, src_h: int) -> Layout:
    """Fit the whole clip between the bars. Never crop: nothing he films gets cut off."""
    avail_h = H - TOP_BAND - BOTTOM_BAND
    scale = min(W / src_w, avail_h / src_h)
    vw = round(src_w * scale / 2) * 2
    vh = round(src_h * scale / 2) * 2
    vx = (W - vw) // 2
    vy = TOP_BAND + (avail_h - vh) // 2
    portrait = src_h > src_w
    cap = int(vy + vh * 0.8) if portrait else min(H - BOTTOM_BAND - 120, vy + vh + 170)
    return Layout(vx, vy, vw, vh, cap, portrait)


# --------------------------------------------------------------------------- overlay layers
# Styled after trustbayhomeinspection.com: near-black bars, green square-cornered
# buttons with black text, Poppins, green magnifying-glass logo.

LOGO_PATH = ROOT / "assets" / "logo-icon.png"


def logo(height: int) -> Image.Image:
    im = Image.open(LOGO_PATH).convert("RGBA")
    return im.resize((round(im.width * height / im.height), height), Image.LANCZOS)


def block(d, cx, top, txt, f, fill, text_fill, pad_x=30, pad_y=16):
    """Square-cornered button like the site's 'Schedule Now'."""
    w, h = text_size(d, txt, f)
    box = (cx - w / 2 - pad_x, top, cx + w / 2 + pad_x, top + h + pad_y * 2)
    d.rectangle(box, fill=fill)
    bb = d.textbbox((0, 0), txt, font=f)
    d.text((cx - w / 2 - bb[0], top + pad_y - bb[1]), txt, font=f, fill=text_fill)
    return box[3]


def lockup(img: Image.Image, cx: float, top: int, size: int, cfg: dict, tagline: bool = False) -> int:
    """Logo icon + TRUSTBAY wordmark (+ optional tagline). Returns bottom y."""
    d = ImageDraw.Draw(img)
    icon = logo(size)
    f = font(int(size * 0.62), "SemiBold")
    name = cfg.get("business_name", "")
    tw, th = text_size(d, name, f)
    gap = int(size * 0.22)
    total = icon.width + gap + tw
    x = cx - total / 2
    img.alpha_composite(icon, (int(x), top))
    bb = d.textbbox((0, 0), name, font=f)
    d.text((x + icon.width + gap - bb[0], top + (size - th) / 2 - bb[1]), name, font=f, fill=(255, 255, 255, 255))
    bottom = top + size
    if tagline and cfg.get("tagline"):
        ft = font(int(size * 0.3), "SemiBold")
        t = cfg["tagline"]
        w, h = text_size(d, t, ft)
        bt = d.textbbox((0, 0), t, font=ft)
        d.text((x + icon.width + gap + (tw - w) / 2 - bt[0], bottom + 2 - bt[1]), t, font=ft,
               fill=hex_rgb(cfg.get("logo_color", cfg["accent_color"])))
        bottom += h + 6
    return bottom


@dataclass
class Overlays:
    cfg: dict
    tip_no: int
    title: str
    layout: Layout
    _cache: dict = field(default_factory=dict)

    def header(self) -> Image.Image:
        if "header" in self._cache:
            return self._cache["header"]
        cfg = self.cfg
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        bar = hex_rgb(cfg["primary_color"], 240)
        d.rectangle((0, 0, W, TOP_BAND), fill=bar)
        d.rectangle((0, H - BOTTOM_BAND, W, H), fill=bar)
        d.rectangle((0, TOP_BAND - 6, W, TOP_BAND), fill=hex_rgb(cfg["accent_color"]))
        d.rectangle((0, H - BOTTOM_BAND, W, H - BOTTOM_BAND + 6), fill=hex_rgb(cfg["accent_color"]))
        # top bar: logo / website / tip badge / title, spaced out and centred in the bar
        top = Image.new("RGBA", (W, TOP_BAND * 2), (0, 0, 0, 0))
        td = ImageDraw.Draw(top)
        y = lockup(top, W / 2, 0, 64, cfg)
        site = cfg.get("website", "")
        if site:
            fs = font(32, "SemiBold")
            sw, sh = text_size(td, site, fs)
            bb = td.textbbox((0, 0), site, font=fs)
            td.text(((W - sw) / 2 - bb[0], y + 20 - bb[1]), site, font=fs,
                    fill=hex_rgb(cfg.get("logo_color", cfg["accent_color"])))
            y += 20 + sh
        badge = f"{cfg['series_name']} #{self.tip_no}"
        y = block(td, W / 2, y + 42, badge, font(36, "SemiBold"), hex_rgb(cfg["accent_color"]), (0, 0, 0, 255), 28, 14)
        f, lines = fit_lines(td, self.title.upper(), 990, 2, 66, 40, weight="Bold")
        draw_centered_lines(td, lines, f, W / 2, y + 34, (255, 255, 255, 255), gap=10)
        box = top.getbbox()
        content = top.crop((0, box[1], W, box[3]))
        img.alpha_composite(content, (0, max(24, (TOP_BAND - 6 - content.height) // 2)))
        # bottom: always-on booking line
        if site:
            f1, f2 = font(30, "SemiBold"), font(40, "Bold")
            t1, t2 = "BOOK YOUR HOME INSPECTION", site
            w1, h1 = text_size(d, t1, f1)
            w2, h2 = text_size(d, t2, f2)
            top = H - BOTTOM_BAND + (BOTTOM_BAND - h1 - h2 - 12) / 2 + 3
            b1, b2 = d.textbbox((0, 0), t1, font=f1), d.textbbox((0, 0), t2, font=f2)
            d.text(((W - w1) / 2 - b1[0], top - b1[1]), t1, font=f1, fill=hex_rgb(cfg["accent_color"]))
            d.text(((W - w2) / 2 - b2[0], top + h1 + 12 - b2[1]), t2, font=f2, fill=(255, 255, 255, 255))
        self._cache["header"] = img
        return img

    def cover(self) -> Image.Image:
        """Big "TIP #N" stamp over the live video for the first seconds (= the thumbnail)."""
        if "cover" in self._cache:
            return self._cache["cover"]
        cfg, L = self.cfg, self.layout
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        txt = f"TIP #{self.tip_no}"
        fn = font(150, "Bold")
        tw, th = text_size(d, txt, fn)
        bb = d.textbbox((0, 0), txt, font=fn)
        pad_x, pad_y = 60, 34
        cy = L.video_y + L.video_h * (0.5 if not L.portrait else 0.4)
        x0, y0 = (W - tw) / 2 - pad_x, cy - th / 2 - pad_y
        x1, y1 = (W + tw) / 2 + pad_x, cy + th / 2 + pad_y
        d.rectangle((x0, y0, x1, y1), fill=hex_rgb(cfg["accent_color"]))
        d.text(((W - tw) / 2 - bb[0], cy - th / 2 - bb[1]), txt, font=fn, fill=(0, 0, 0, 255))
        img = shadowed(img, 16, 160)
        self._cache["cover"] = img
        return img

    def caption(self, chunk: list[str], active: int) -> Image.Image:
        key = ("cap", tuple(chunk), active)
        if key in self._cache:
            return self._cache[key]
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        words = [w.upper() for w in chunk]
        size = 84
        while size > 48:
            f = font(size, "ExtraBold")
            space = text_size(d, "A A", f)[0] - text_size(d, "AA", f)[0]
            lines = wrap_to_width(d, " ".join(words), f, 940)
            if len(lines) <= 2:
                break
            size -= 6
        line_words, idx = [], 0
        for line in lines:
            n = len(line.split())
            line_words.append(list(range(idx, idx + n)))
            idx += n
        lh = text_size(d, "AY", f)[1]
        total_h = len(line_words) * lh + (len(line_words) - 1) * 18
        y = self.layout.caption_y - total_h / 2
        hl = hex_rgb(self.cfg["caption_highlight_color"])
        for ids in line_words:
            widths = [text_size(d, words[i], f)[0] for i in ids]
            lw = sum(widths) + space * (len(ids) - 1)
            x = (W - lw) / 2
            for i, ww in zip(ids, widths):
                bb = d.textbbox((0, 0), words[i], font=f)
                d.text((x - bb[0], y - bb[1]), words[i], font=f,
                       fill=hl if i == active else (255, 255, 255, 255),
                       stroke_width=9, stroke_fill=(0, 0, 0, 255))
                x += ww + space
            y += lh + 18
        img = shadowed(img, 8, 120)
        self._cache[key] = img
        return img

    def outro(self) -> Image.Image:
        """End card shown after he stops talking: where to book + follow."""
        if "outro" in self._cache:
            return self._cache["outro"]
        cfg = self.cfg
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rectangle((0, TOP_BAND, W, H - BOTTOM_BAND), fill=hex_rgb(cfg["primary_color"], 228))
        mid = (TOP_BAND + H - BOTTOM_BAND) / 2
        y = int(mid - 430)
        y = lockup(img, W / 2, y, 110, cfg, tagline=True)
        fq = font(64, "Bold")
        y = y + 90
        for line in ("BUYING A HOME?", "GET IT INSPECTED."):
            lw, lh = text_size(d, line, fq)
            bb = d.textbbox((0, 0), line, font=fq)
            d.text(((W - lw) / 2 - bb[0], y - bb[1]), line, font=fq, fill=(255, 255, 255, 255))
            y += lh + 14
        y = block(d, W / 2, y + 50, "BOOK YOUR INSPECTION", font(54, "Bold"),
                  hex_rgb(cfg["accent_color"]), (0, 0, 0, 255), 46, 26)
        site = cfg.get("website", "")
        if site:
            fs = font(50, "Bold")
            sw, sh = text_size(d, site, fs)
            bb = d.textbbox((0, 0), site, font=fs)
            d.text(((W - sw) / 2 - bb[0], y + 34 - bb[1]), site, font=fs, fill=(255, 255, 255, 255))
            y += 34 + sh
        d.rectangle((W / 2 - 70, y + 60, W / 2 + 70, y + 66), fill=hex_rgb(cfg["accent_color"]))
        ff = font(38, "SemiBold")
        t = f"Follow for Tip #{self.tip_no + 1}  {cfg.get('handle', '')}".strip()
        tw, _ = text_size(d, t, ff)
        bb = d.textbbox((0, 0), t, font=ff)
        d.text(((W - tw) / 2 - bb[0], y + 100 - bb[1]), t, font=ff,
               fill=hex_rgb(cfg.get("logo_color", cfg["accent_color"])))
        self._cache["outro"] = img
        return img


def chunk_words(words: list[Word], max_words=3, max_gap=0.6) -> list[list[int]]:
    chunks, cur = [], []
    for i, w in enumerate(words):
        if cur:
            prev = words[cur[-1]]
            if (len(cur) >= max_words or w.start - prev.end > max_gap
                    or re.search(r"[.!?,;:]$", prev.text)):
                chunks.append(cur)
                cur = []
        cur.append(i)
    if cur:
        chunks.append(cur)
    return chunks


def build_overlay_track(words: list[Word], dur: float, end_card: float, ov: Overlays, cfg: dict,
                        work: Path) -> Path:
    """Write a PNG sequence + ffconcat list describing the overlay over time."""
    intro = float(cfg.get("intro_seconds", 2.2))
    speech_end = dur
    dur = dur + end_card
    fade_steps = 6
    fade_len = 0.3

    # caption state: (start, end, chunk_text_list, active_index)
    cap_events = []
    for ch in chunk_words(words):
        texts = [words[i].text for i in ch]
        for k, i in enumerate(ch):
            s = words[i].start
            e = words[ch[k + 1]].start if k + 1 < len(ch) else words[i].end + 0.25
            cap_events.append((s, min(e, dur), texts, k))

    times = {0.0, dur, intro, speech_end}
    for k in range(fade_steps + 1):
        times.add(intro + fade_len * k / fade_steps)
        times.add(speech_end + fade_len * k / fade_steps)
    for s, e, *_ in cap_events:
        times.update((s, e))
    times = sorted(t for t in times if 0 <= t <= dur)
    times = [t for i, t in enumerate(times) if i == 0 or t - times[i - 1] > 1 / FPS / 2]

    frames_dir = work / "overlay"
    shutil.rmtree(frames_dir, ignore_errors=True)
    frames_dir.mkdir()
    seen: dict[str, str] = {}
    entries = []
    for a, b in zip(times, times[1:]):
        mid = (a + b) / 2
        frame = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        frame.alpha_composite(ov.header())
        if mid < intro + fade_len:
            alpha = 1.0 if mid < intro else max(0.0, 1 - (mid - intro) / fade_len)
            cov = ov.cover()
            if alpha < 1:
                cov = cov.copy()
                cov.putalpha(cov.split()[3].point(lambda v: int(v * alpha)))
            frame.alpha_composite(cov)
        for s, e, texts, k in cap_events:
            if s <= mid < e and mid < speech_end:
                frame.alpha_composite(ov.caption(texts, k))
                break
        if mid >= speech_end:
            out_a = min(1.0, (mid - speech_end) / fade_len)
            end = ov.outro()
            if out_a < 1:
                end = end.copy()
                end.putalpha(end.split()[3].point(lambda v: int(v * out_a)))
            frame.alpha_composite(end)
        key = hashlib.md5(frame.tobytes()).hexdigest()
        if key not in seen:
            p = frames_dir / f"{len(seen):04d}.png"
            frame.save(p, compress_level=1)
            seen[key] = p.name
        entries.append((seen[key], b - a))

    lst = frames_dir / "list.ffconcat"
    with lst.open("w") as fh:
        fh.write("ffconcat version 1.0\n")
        for name, d in entries:
            fh.write(f"file '{name}'\nduration {d:.4f}\n")
        fh.write(f"file '{entries[-1][0]}'\n")
    return lst


# --------------------------------------------------------------------------- edit plan + render

@dataclass
class Segment:
    """A piece of the original clip to keep (source seconds), with an optional punch-in."""
    start: float
    end: float
    zoom: float = 1.0
    fx: float = 0.5  # where to zoom: 0 = left/top, 1 = right/bottom
    fy: float = 0.5


@dataclass
class Plan:
    segments: list[Segment]
    title: str
    caption: str
    rotate: int = 0
    brightness: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    word_fixes: dict[int, str] = field(default_factory=dict)
    hidden_words: set[int] = field(default_factory=set)


@dataclass
class Job:
    video: Path
    out: Path
    work: Path
    info: dict
    words: list[Word]
    cfg: dict
    tip_no: int
    title_hint: str | None
    progress: object = None

    @property
    def transcript(self) -> str:
        return " ".join(w.text for w in self.words)


def even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


def snap(t: float) -> float:
    return round(t * FPS) / FPS


def clean_segments(segs: list[Segment], duration: float) -> list[Segment]:
    out: list[Segment] = []
    for sg in sorted(segs, key=lambda x: x.start):
        a, b = snap(max(0.0, sg.start)), snap(min(duration, sg.end))
        if out and a < out[-1].end:
            a = out[-1].end
        if b - a >= 0.2:
            out.append(Segment(a, b, min(1.35, max(1.0, sg.zoom)),
                               min(1.0, max(0.0, sg.fx)), min(1.0, max(0.0, sg.fy))))
    if not out:
        raise ValueError("The edit keeps nothing.")
    return out


def default_plan(job: Job) -> Plan:
    """No-AI edit: trim the dead air at the start and end."""
    words, dur = job.words, job.info["duration"]
    t0 = max(0.0, words[0].start - 0.15) if words else 0.0
    t1 = min(dur, words[-1].end + 0.6) if words else dur
    if t1 - t0 < 3:
        t0, t1 = 0.0, dur
    copy = write_copy(job.transcript, job.tip_no, job.cfg, job.title_hint)
    return Plan([Segment(t0, t1)], copy["title"], copy["caption"])


def has_audio(path: Path) -> bool:
    return bool(run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                     "stream=index", "-of", "csv=p=0", str(path)]).strip())


def frames_at(video: Path, times: list[float], width: int = 480) -> list[bytes]:
    """JPEG stills at the given seconds."""
    out = []
    for t in times:
        p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, t):.3f}", "-i", str(video),
                            "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "5",
                            "-f", "image2pipe", "-c:v", "mjpeg", "-"], capture_output=True)
        out.append(p.stdout)
    return out


def render(plan: Plan, job: Job) -> dict:
    cfg, info = job.cfg, job.info
    segs = clean_segments(plan.segments, info["duration"])

    # captions follow the cut: move every kept word onto the new timeline
    out_words: list[Word] = []
    offset = 0.0
    for sg in segs:
        for i, w in enumerate(job.words):
            if i in plan.hidden_words:
                continue
            if sg.start <= (w.start + w.end) / 2 < sg.end:
                out_words.append(Word(offset + max(0.0, w.start - sg.start),
                                      offset + min(sg.end, w.end) - sg.start,
                                      plan.word_fixes.get(i, w.text)))
        offset += sg.end - sg.start
    dur = offset
    end_card = float(cfg.get("end_card_seconds", 3.5))
    total = dur + end_card

    sw, sh = info["width"], info["height"]
    if plan.rotate in (90, 270):
        sw, sh = sh, sw
    ew, eh = even(sw), even(sh)
    layout = make_layout(ew, eh)
    log("Designing the captions…", job.progress)
    ov = Overlays(cfg, job.tip_no, plan.title, layout)
    lst = build_overlay_track(out_words, dur, end_card, ov, cfg, job.work)

    log("Putting the video together…", job.progress)
    tonemap = "scale=in_color_matrix=auto:out_color_matrix=bt709:in_range=auto:out_range=tv"
    rot = {90: "transpose=1,", 180: "hflip,vflip,", 270: "transpose=2,"}.get(plan.rotate, "")
    b = min(0.2, max(-0.2, plan.brightness))
    c = min(1.4, max(0.7, plan.contrast))
    sat = min(1.5, max(0.6, plan.saturation))
    color = f"eq=brightness={b:.3f}:contrast={c:.3f}:saturation={sat:.3f}," if (b, c, sat) != (0, 1, 1) else ""
    inside = [f"gte(t,{sg.start:.4f})*lt(t,{sg.end:.4f})" for sg in segs]
    keep = "+".join(inside)
    zoom = "1" + "".join(f"+{x}*{sg.zoom - 1:.4f}" for x, sg in zip(inside, segs) if sg.zoom > 1)
    fx = "0.5" + "".join(f"+{x}*{sg.fx - 0.5:.4f}" for x, sg in zip(inside, segs) if sg.zoom > 1)
    fy = "0.5" + "".join(f"+{x}*{sg.fy - 0.5:.4f}" for x, sg in zip(inside, segs) if sg.zoom > 1)
    L = layout
    vf = (f"[0:v]setpts=PTS-STARTPTS,{tonemap},{rot}{color}fps={FPS},select='{keep}',"
          f"scale=w='trunc(iw*({zoom})/2)*2':h='trunc(ih*({zoom})/2)*2':eval=frame,"
          f"crop={ew}:{eh}:x='(in_w-out_w)*({fx})':y='(in_h-out_h)*({fy})',"
          f"setpts=N/{FPS}/TB,tpad=stop_mode=clone:stop_duration={end_card:.2f},split[a][b];"
          f"[a]scale=540:960:force_original_aspect_ratio=increase,crop=540:960,boxblur=20:3,"
          f"scale={W}:{H},eq=brightness=-0.25:saturation=0.9[bg];"
          f"[b]scale={L.video_w}:{L.video_h},setsar=1[fg];"
          f"[bg][fg]overlay={L.video_x}:{L.video_y}[base];"
          "[1:v]format=rgba[ov];[base][ov]overlay=0:0:format=auto,format=yuv420p[v];")
    audio_in = "0:a:0" if has_audio(job.video) else "2:a"
    n = len(segs)
    vf += f"[{audio_in}]asetpts=PTS-STARTPTS,aresample=48000,asplit={n}" + "".join(f"[s{k}]" for k in range(n)) + ";"
    for k, sg in enumerate(segs):  # tiny fades at every cut so there are no clicks
        ln = sg.end - sg.start
        vf += (f"[s{k}]atrim=start={sg.start:.4f}:end={sg.end:.4f},asetpts=PTS-STARTPTS,"
               f"afade=t=in:d=0.015,afade=t=out:st={max(0, ln - 0.02):.4f}:d=0.02[c{k}];")
    vf += "".join(f"[c{k}]" for k in range(n)) + f"concat=n={n}:v=0:a=1,"
    vf += (f"afade=t=out:st={max(0, dur - 0.4):.3f}:d=0.4,loudnorm=I=-14:TP=-1.5:LRA=11,"
           f"aresample=48000,apad=whole_dur={total:.3f}[aout]")

    final = job.out / "final.mp4"
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(job.video),
           "-f", "concat", "-safe", "0", "-i", str(lst)]
    if audio_in == "2:a":
        cmd += ["-f", "lavfi", "-t", f"{info['duration']:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
    cmd += ["-filter_complex", vf, "-map", "[v]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-profile:v", "high",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            "-t", f"{total:.3f}", str(final)]
    run(cmd)

    cover = job.out / "cover.jpg"
    run(["ffmpeg", "-v", "error", "-y", "-i", str(final), "-frames:v", "1", "-q:v", "2", str(cover)])
    return {"tip_no": job.tip_no, "title": plan.title, "caption": plan.caption,
            "transcript": " ".join(w.text for w in out_words), "duration": round(total, 2),
            "speech_seconds": round(dur, 2), "segments": [vars(sg) for sg in segs],
            "video": str(final), "cover": str(cover)}


# --------------------------------------------------------------------------- main entry

def process(video_path: str | Path, out_dir: str | Path, tip_no: int,
            title_hint: str | None = None, progress=None) -> dict:
    out = Path(out_dir)
    work = out / "work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    video = Path(video_path)

    log("Checking the video…", progress)
    info = probe(video)
    log("Listening and writing captions…", progress)
    words = transcribe(video, work)
    job = Job(video, out, work, info, words, load_config(), tip_no, title_hint, progress)

    meta = None
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            import editor_agent
            meta = editor_agent.edit(job)
        except Exception as e:  # never lose a video because the AI editor failed
            print(f"AI editor failed, using the standard edit: {e!r}", flush=True)
    if meta is None:
        meta = render(default_plan(job), job)
        meta["edited_by"] = "standard"

    (out / "meta.json").write_text(json.dumps(meta, indent=2))
    shutil.rmtree(work, ignore_errors=True)
    log("Video ready!", progress)
    return meta


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--out", default="output/test")
    ap.add_argument("--tip", type=int, default=1)
    ap.add_argument("--title")
    a = ap.parse_args()
    print(json.dumps(process(a.video, a.out, a.tip, a.title), indent=2))
