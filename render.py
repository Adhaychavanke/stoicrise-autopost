"""StoicRise template: tweet-style quote card. Photos are 4:5, reels are 9:16 with music."""
import math
import random
import subprocess
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
ASSETS = HERE / "assets"
MUSIC = HERE / "music"

# ---- Template settings (change once, every post follows) ----
NAME = "StoicRise"
HANDLE = "@stoicrisee"
PHOTO_SIZE = (1080, 1350)      # 4:5 photo post
REEL_SIZE = (1080, 1920)       # 9:16 reel
REEL_SECONDS = 9               # reel length; it loops on Facebook (testing 9 s from 29 Dec 2026)
BG = (0, 0, 0)
NAME_COLOR = (240, 240, 240)
HANDLE_COLOR = (125, 128, 132)
TEXT_COLOR = (238, 238, 238)
BADGE_BLUE = (29, 155, 240)

MARGIN_X = 90
AVATAR = 118
NAME_SIZE = 44
HANDLE_SIZE = 38
QUOTE_SIZE = 46
LINE_GAP = 62                  # distance between lines
PARA_GAP = 50                  # extra space for an empty line between paragraphs

FONT_NAME = str(ASSETS / "Inter-SemiBold.otf")
FONT_HANDLE = str(ASSETS / "Inter-Regular.otf")
FONT_TEXT = str(ASSETS / "Inter-Light.otf")


def _avatar(size):
    logo = Image.open(ASSETS / "logo.jpg").convert("RGB")
    s = size * 4
    logo = logo.resize((s, s), Image.LANCZOS)
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, s - 1, s - 1), fill=255)
    out = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    out.paste(logo, (0, 0), mask)
    return out.resize((size, size), Image.LANCZOS)


def _badge(size):
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c, pts, n = s / 2, [], 24
    for i in range(n):
        a = 2 * math.pi * i / n - math.pi / 2
        r = s / 2 if i % 2 == 0 else s / 2 * 0.86
        pts.append((c + r * math.cos(a), c + r * math.sin(a)))
    d.polygon(pts, fill=BADGE_BLUE)
    d.line([(s * .30, s * .52), (s * .44, s * .65), (s * .71, s * .37)],
           fill=(255, 255, 255), width=int(s * .09), joint="curve")
    return img.resize((size, size), Image.LANCZOS)


def _wrap(text, font, draw, max_w):
    """Keeps your line breaks and empty lines; wraps only lines that are too wide.
    Returns a list where None means 'empty line between paragraphs'."""
    out = []
    for para in text.strip().split("\n"):
        if not para.strip():
            if out and out[-1] is not None:
                out.append(None)
            continue
        cur = ""
        for w in para.split():
            test = (cur + " " + w).strip()
            if draw.textlength(test, font=font) <= max_w:
                cur = test
            else:
                out.append(cur)
                cur = w
        out.append(cur)
    while out and out[-1] is None:
        out.pop()
    return out


def draw_card(quote, size):
    W, H = size
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    qsize, gap, pgap = QUOTE_SIZE, LINE_GAP, PARA_GAP
    max_w = W - 2 * MARGIN_X
    f_text = ImageFont.truetype(FONT_TEXT, qsize)
    lines = _wrap(quote, f_text, d, max_w)
    if len([l for l in lines if l]) > 11:          # long lists: slightly smaller text
        qsize, gap, pgap = 40, 54, 28
        f_text = ImageFont.truetype(FONT_TEXT, qsize)
        lines = _wrap(quote, f_text, d, max_w)

    header_h = AVATAR
    text_h = sum(pgap if l is None else gap for l in lines)
    block_h = header_h + 40 + text_h
    top = max(80, (H - block_h) // 2 - 20)         # block sits in the middle, like the examples

    av = _avatar(AVATAR)
    img.paste(av, (MARGIN_X, top), av)
    f_name = ImageFont.truetype(FONT_NAME, NAME_SIZE)
    f_handle = ImageFont.truetype(FONT_HANDLE, HANDLE_SIZE)
    tx = MARGIN_X + AVATAR + 22
    d.text((tx, top + 14), NAME, font=f_name, fill=NAME_COLOR)
    nw = d.textlength(NAME, font=f_name)
    badge = _badge(40)
    img.paste(badge, (int(tx + nw + 10), top + 19), badge)
    d.text((tx, top + 66), HANDLE, font=f_handle, fill=HANDLE_COLOR)

    y = top + header_h + 40
    for line in lines:
        if line is None:
            y += pgap
            continue
        d.text((MARGIN_X, y), line, font=f_text, fill=TEXT_COLOR)
        y += gap
    return img


def render(quote, out_path):
    """Photo post (4:5)."""
    draw_card(quote, PHOTO_SIZE).save(out_path, "JPEG", quality=95)
    return out_path


def _ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return "ffmpeg"


MUSIC_STATE = HERE / "music_state.txt"   # remembers which track was used last


def next_track():
    """Takes the tracks in turn (1, 2, 3, 4, 1, 2 ...) so every track is used equally."""
    tracks = sorted(MUSIC.glob("*.mp3")) + sorted(MUSIC.glob("*.m4a")) + sorted(MUSIC.glob("*.wav"))
    if not tracks:
        return None
    try:
        last = int(MUSIC_STATE.read_text().strip())
    except (OSError, ValueError):
        last = -1
    i = (last + 1) % len(tracks)
    MUSIC_STATE.write_text(str(i))
    return tracks[i]


def _seamless(ff, track, need, out_wav):
    """Silence trimmed from both ends; a short track is repeated with small crossfades (no gap or click)."""
    clean = Path(out_wav).with_name("clean.wav")
    trim = ("silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
            "silenceremove=start_periods=1:start_threshold=-45dB,areverse")
    subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(track), "-af", trim, "-ar", "44100", "-ac", "2",
                    str(clean)], check=True)
    try:
        import wave
        with wave.open(str(clean)) as w:
            dur = w.getnframes() / w.getframerate()
    except Exception:
        dur = 0
    if dur <= 0.5:
        return track
    if dur >= need:
        return clean
    xf, n = 0.25, 2
    while n * dur - (n - 1) * xf < need:
        n += 1
    cmd = [ff, "-y", "-loglevel", "error"]
    for _ in range(n):
        cmd += ["-i", str(clean)]
    chain, last = [], "[0:a]"
    for i in range(1, n):
        chain.append(f"{last}[{i}:a]acrossfade=d={xf}:c1=tri:c2=tri[a{i}]")
        last = f"[a{i}]"
    cmd += ["-filter_complex", ";".join(chain), "-map", last, str(out_wav)]
    subprocess.run(cmd, check=True)
    return Path(out_wav)


def render_reel(quote, out_path, track=None):
    """Reel (9:16): the same card, still, with music. Short so it loops cleanly."""
    out_path = Path(out_path)
    frame = out_path.with_suffix(".jpg")
    draw_card(quote, REEL_SIZE).save(frame, "JPEG", quality=95)
    track = track or next_track()
    if track:
        track = _seamless(_ffmpeg(), track, REEL_SECONDS + 1, out_path.with_suffix(".wav"))
    cmd = [_ffmpeg(), "-y", "-loglevel", "error", "-loop", "1", "-framerate", "30", "-i", str(frame)]
    if track:
        cmd += ["-i", str(track), "-map", "0:v", "-map", "1:a",
                "-af", f"afade=t=in:d=0.15,afade=t=out:st={REEL_SECONDS - 0.3}:d=0.3",
                "-c:a", "aac", "-b:a", "160k"]
    cmd += ["-t", str(REEL_SECONDS), "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage",
            "-pix_fmt", "yuv420p", "-r", "30", "-movflags", "+faststart", str(out_path)]
    subprocess.run(cmd, check=True)
    return out_path


if __name__ == "__main__":
    # Preview: draws the first few quotes as photos and one reel into output/
    from autopost import read_blocks, QUEUE
    out = HERE / "output"
    out.mkdir(exist_ok=True)
    qs = read_blocks(QUEUE)
    for i, q in enumerate(qs[:6], 1):
        render(q, out / f"{i:02d}.jpg")
    if qs:
        render_reel(qs[0], out / "reel.mp4")
    print("done - check the output folder")
