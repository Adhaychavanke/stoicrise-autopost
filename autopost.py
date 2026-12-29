"""
Fully automatic MoneyyRefined poster.

Every run it:
  1. tops up the quote queue with new AI quotes (Google Gemini, free tier) when it runs low
  2. throws away any quote that matches or is too close to anything already posted
  3. fills every empty time slot in the next 48 hours with Facebook's own scheduler,
     so posts go out at the exact minute even if GitHub runs late

Files:
  quotes.txt      queue of quotes waiting to be posted (blank line between quotes)
  history.txt     every quote ever scheduled - the "never repeat" list
  scheduled.json  time slots already handed to Facebook
  style.txt       tells the AI what kind of quotes to write
  caption.txt     caption used on every post
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path

import requests

from render import render, render_reel

HERE = Path(__file__).parent
QUEUE = HERE / "quotes.txt"
HISTORY = HERE / "history.txt"
SCHEDULED = HERE / "scheduled.json"
STYLE = HERE / "style.txt"
CAPTION = HERE / "caption.txt"

GRAPH = "https://graph.facebook.com/v23.0"
IST = timezone(timedelta(hours=5, minutes=30))

# ---------------- Posting times (India time) ----------------
POSTS_PER_DAY = 20
# Busy window: one post every half hour. Times are 24-hour clock.
PEAK_START = (23, 0)        # 11:00 PM
PEAK_END = (3, 0)           # 3:00 AM  (for 11 AM - 3 PM use (11, 0) and (15, 0))
LIVE_MODE = True             # True: post live at each time slot. False: hand 48h of posts to Facebook's scheduler
CATCH_UP_MINUTES = 75        # live mode: a slot GitHub ran late for still gets posted within this time
DAYS_AHEAD = 2               # scheduler mode: keep the next 48 hours scheduled
MIN_LEAD_MINUTES = 20        # Facebook needs slots at least ~10 min ahead


# StoicRise: fixed posting times (India time), photo and reel alternating.
# India time. 4:30-10:30 AM = US evening, 5:30-8:30 PM = US morning, 10:30 PM-12:30 AM = US lunch.
# Minute :37/:07 avoids GitHub's busy :00. If you change these, change the cron lines in post.yml too.
SLOT_TIMES = [
    "00:07", "00:37", "01:37", "02:37", "03:07", "04:37", "05:07", "05:37",
    "06:37", "18:07", "18:37", "19:37", "20:37", "21:37", "22:37", "23:37",
]
# 10 reels (3 in your strongest window, 12-3 AM India), 6 photos spread through the day.
PHOTO_SLOTS = ["00:37", "03:07", "05:37", "18:07", "20:37", "23:37"]
REEL_SLOTS = [t for t in SLOT_TIMES if t not in PHOTO_SLOTS]


def daily_times():
    return sorted(int(t[:2]) * 60 + int(t[3:]) for t in SLOT_TIMES)


def _old_daily_times():
    """Half-hourly in the busy window, the rest spread evenly over the other hours."""
    start = PEAK_START[0] * 60 + PEAK_START[1]
    end = PEAK_END[0] * 60 + PEAK_END[1]
    peak_len = (end - start) % 1440
    peak = [(start + m) % 1440 for m in range(0, peak_len + 1, 30)]
    rest_n = POSTS_PER_DAY - len(peak)
    gap = (1440 - peak_len) / (rest_n + 1)
    rest = [round((end + gap * (i + 1)) / 5) * 5 % 1440 for i in range(rest_n)]
    return sorted(set(peak + rest))


# ---------------- Quote supply ----------------
RESERVE_BELOW = 10           # use reserve.txt only when the queue is this low
REFILL_BELOW = 60            # ask the AI for more when the queue drops below this
BATCH_SIZE = 20              # quotes asked for per AI call
SIMILARITY_LIMIT = 0.80      # 0-1; above this two quotes count as "the same"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-flash-lite-latest"


# ---------- helpers for the quote files ----------
def read_blocks(path):
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    # Quotes are separated by a line with only --- (so a quote can contain empty lines)
    parts = re.split(r"\n\s*---\s*\n", "\n" + text + "\n")
    return [re.sub(r"\n{3,}", "\n\n", b.strip()) for b in parts if b.strip()]


def write_blocks(path, blocks):
    path.write_text("\n---\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8")


STOP = set("a an the of to and or but is are be you your i me my we it in on for with at as that this what who if not no so do don't can than then its it's".split())


def content_words(n):
    return {w for w in n.split() if w not in STOP}


def norm(q):
    q = q.lower().replace("’", "'")
    q = re.sub(r"[^a-z0-9' ]+", " ", q)
    return re.sub(r"\s+", " ", q).strip()


class Dedup:
    """Remembers every quote; says no to exact copies and near-copies."""

    def __init__(self, quotes):
        self.seen = [norm(q) for q in quotes]
        self.exact = set(self.seen)

    def is_repeat(self, q):
        n = norm(q)
        if not n or n in self.exact:
            return True
        words = set(n.split())
        cw = content_words(n)
        for old in self.seen:
            ow = set(old.split())
            # same key words reshuffled or trimmed = repeat
            if len(cw) >= 3 and len(cw & content_words(old)) / len(cw) >= 0.8:
                return True
            # quick filter, then a careful letter-by-letter comparison
            if len(words & ow) / max(1, len(words | ow)) < 0.4:
                continue
            if SequenceMatcher(None, n, old).ratio() >= SIMILARITY_LIMIT:
                return True
        return False

    def add(self, q):
        n = norm(q)
        self.seen.append(n)
        self.exact.add(n)


# ---------- AI quote writers ----------
# 1st choice: GitHub Models (free, built into GitHub Actions, no key needed)
# 2nd choice: Google Gemini (free key in the GEMINI_API_KEY secret)
# Free AI services, tried in this order. The ones that need a key are skipped
# automatically when that key isn't saved as a GitHub secret.
#   (name, url, key environment variable or None, models)
OPENAI_STYLE_SERVICES = [
    ("GitHub Models", "https://models.github.ai/inference/chat/completions", "GITHUB_TOKEN",
     ["openai/gpt-4.1-mini", "openai/gpt-4o-mini"]),
    ("Pollinations (no key)", "https://text.pollinations.ai/openai", None, [None]),
    ("Pollinations (key)", "https://gen.pollinations.ai/v1/chat/completions", "POLLINATIONS_API_KEY", [None]),
    ("Groq", "https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY",
     ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]),
    ("OpenRouter", "https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY",
     ["meta-llama/llama-3.3-70b-instruct:free", "deepseek/deepseek-chat-v3-0324:free"]),
]
GEMINI_MODELS = [m for m in [os.environ.get("GEMINI_MODEL"), "gemini-flash-lite-latest", "gemini-flash-latest",
                             "gemma-3-27b-it", "gemma-3-12b-it"] if m]
RESERVE = HERE / "reserve.txt"     # last resort: quotes used only when every AI fails


def build_prompt(n, avoid):
    style = STYLE.read_text(encoding="utf-8") if STYLE.exists() else ""
    recent = "\n".join(f"- {q.replace(chr(10), ' / ')}" for q in avoid[-150:])
    return f"""{style}

Write {n} NEW quotes.
Rules:
- Follow the mix of themes and formats in the style guide.
- Use empty lines between parts, like the examples (hook line, empty line, message, empty line, punchline).
- Normal quotes: about 12 to 50 words in total.
- Lists: a heading line, then up to 12 very short lines (for example "No fear." "No excuses.").
- Never mention specific dates or years.
- Every quote must have a different idea. Do not reword the examples or the list below.
- No hashtags, no emojis, no numbering, no quotation marks, no author names.
- Separate quotes with a line containing only ###

Already used (do NOT repeat or reword these):
{recent}
"""


def openai_style_text(name, url, key_env, models, prompt):
    headers = {"Content-Type": "application/json"}
    if key_env:
        key = os.environ.get(key_env)
        if not key:
            return ""                      # no key saved for this service - skip quietly
        headers["Authorization"] = f"Bearer {key}"
    for model in models:
        try:
            body = {"temperature": 1.0, "messages": [{"role": "user", "content": prompt}]}
            if model:
                body["model"] = model              # None = let the service pick its default
            r = requests.post(url, headers=headers, timeout=120, json=body)
        except requests.RequestException as e:
            print(f"{name} ({model}) did not answer: {e}")
            continue
        try:
            text = r.json()["choices"][0]["message"]["content"] or ""
            if text.strip():
                return text
        except (ValueError, KeyError, IndexError, TypeError):
            pass
        print(f"{name} ({model}) status {r.status_code}: {r.text[:150]!r}")
        if r.status_code == 429:
            time.sleep(15)
    return ""


def gemini_text(prompt):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        print("No GEMINI_API_KEY - skipping Gemini")
        return ""
    for model in dict.fromkeys(GEMINI_MODELS):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            try:
                r = requests.post(url, headers={"x-goog-api-key": key},
                                  json={"contents": [{"parts": [{"text": prompt}]}],
                                        "generationConfig": {"temperature": 1.0}},
                                  timeout=120)
            except requests.RequestException as e:
                print(f"Gemini ({model}) did not answer: {e}")
                continue
            if r.status_code == 200:
                try:
                    return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                except (ValueError, KeyError, IndexError, TypeError):
                    print(f"Gemini ({model}) gave an unreadable reply: {r.text[:200]!r}")
                    break
            print(f"Gemini ({model}) busy/error {r.status_code}, try {attempt + 1} of 2")
            if r.status_code in (429, 500, 503):
                time.sleep(10 * (attempt + 1))      # busy: wait and try again
            else:
                break                               # other errors: try the next model
    return ""


def parse_quotes(text):
    out = []
    for block in re.split(r"\n\s*#{3,}\s*\n?", text):
        raw = [l.strip() for l in block.strip().split("\n")]
        listy = sum(bool(re.match(r"^\d+[.)]\s", l)) for l in raw if l) >= 4
        strip = r"^[\s\-\*\"“]+|[\"”\s]+$" if listy else r"^[\s\-\*\d\.\)\"“]+|[\"”\s]+$"
        lines = []
        for l in raw:
            l = re.sub(strip, "", l) if l else ""
            if l or (lines and lines[-1]):
                lines.append(l)                  # keep ONE empty line between paragraphs
        while lines and not lines[-1]:
            lines.pop()
        text_lines = [l for l in lines if l]
        words = sum(len(l.split()) for l in text_lines)
        if not text_lines or "#" in block:
            continue
        normal = len(text_lines) <= 8 and 6 <= words <= 60
        listpost = len(text_lines) <= 16 and words <= 90
        if (normal or listpost) and all(len(l) <= 220 for l in text_lines):
            out.append("\n".join(lines))
    return out


def ai_quotes(n, avoid):
    prompt = build_prompt(n, avoid)
    writers = [(name, lambda p, a=(name, url, k, m): openai_style_text(*a, p))
               for name, url, k, m in OPENAI_STYLE_SERVICES]
    writers.insert(3, ("Gemini", gemini_text))     # after GitHub + free Pollinations
    for name, writer in writers:
        try:
            quotes = parse_quotes(writer(prompt))
        except Exception as e:
            print(f"{name} failed: {e}")
            quotes = []
        if quotes:
            print(f"{name} wrote {len(quotes)} usable quotes")
            return quotes
    print("Every AI service failed this time")
    return []


# ---------- time slots ----------
def upcoming_slots(now):
    times = daily_times()
    today = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    slots = [today + timedelta(days=d, minutes=m)
             for d in range(DAYS_AHEAD + 1) for m in times]
    lead = now + timedelta(minutes=MIN_LEAD_MINUTES)
    limit = now + timedelta(days=DAYS_AHEAD)
    return [s for s in slots if lead < s <= limit]


# ---------- Facebook ----------
def schedule_on_facebook(image, caption, when):
    page_id = os.environ["FB_PAGE_ID"]
    token = os.environ["FB_PAGE_TOKEN"]
    with open(image, "rb") as f:
        r = requests.post(
            f"{GRAPH}/{page_id}/photos",
            data={"message": caption, "published": "false",
                  "scheduled_publish_time": str(int(when.timestamp())),
                  "access_token": token},
            files={"source": ("post.jpg", f, "image/jpeg")},
            timeout=120,
        )
    if r.status_code != 200:
        raise RuntimeError(f"Facebook error: {r.text}")
    return r.json()


HOOK_CAPTIONS = [            # quote starts with ... -> caption's first line becomes ...
    ("son,", "Dear Son,"),
    ("dear son", "Dear Son,"),
    ("dear bro", "Dear bro:"),
    ("rule no", "Rule no 1 :"),
    ("bro to bro", "Bro to Bro :"),
    ("man to man", "Man to Man :"),
]


def caption_for(quote, caption):
    """Use the quote's hook as the caption's first line, keep the rest (hashtags) the same."""
    first, _, rest = caption.partition("\n")
    q = quote.strip().lower()
    for start, line in HOOK_CAPTIONS:
        if q.startswith(start):
            first = line
            break
    return (first + ("\n" + rest if rest else "")).strip()


def caption_body(text):
    return (text or "").strip().partition("\n")[2].strip()


def post_live_on_facebook(image, caption):
    page_id = os.environ["FB_PAGE_ID"]
    token = os.environ["FB_PAGE_TOKEN"]
    with open(image, "rb") as f:
        r = requests.post(f"{GRAPH}/{page_id}/photos",
                          data={"message": caption, "access_token": token},
                          files={"source": ("post.jpg", f, "image/jpeg")}, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"Facebook error: {r.text}")
    return r.json()


APP_ID = "2185243242360209"   # the MoneyyRefined Facebook app


def remove_bot_scheduled_posts(scheduled):
    """Live mode: delete hidden posts that the OLD scheduler method left behind.
    Only posts made by this bot's app are touched. Their time slots are freed."""
    page_id = os.environ["FB_PAGE_ID"]
    token = os.environ["FB_PAGE_TOKEN"]
    url = f"{GRAPH}/{page_id}/scheduled_posts"
    params = {"fields": "id,application,scheduled_publish_time", "limit": 100, "access_token": token}
    removed = 0
    while url:
        r = requests.get(url, params=params, timeout=60)
        if r.status_code != 200:
            print("Could not read scheduled posts:", r.text[:200])
            break
        data = r.json()
        for post in data.get("data", []):
            app = (post.get("application") or {}).get("id")
            if app != APP_ID:
                continue                                  # not ours - leave it alone
            d = requests.delete(f"{GRAPH}/{post['id']}", params={"access_token": token}, timeout=60)
            if d.status_code == 200:
                removed += 1
                t = post.get("scheduled_publish_time")
                if t:
                    when = datetime.fromtimestamp(int(t), timezone.utc).isoformat() if str(t).isdigit() \
                        else datetime.fromisoformat(str(t).replace("+0000", "+00:00")).astimezone(timezone.utc).isoformat()
                    if when in scheduled:
                        scheduled.remove(when)
            else:
                print(f"Could not delete old scheduled post {post['id']}: {d.text[:150]}")
        url = data.get("paging", {}).get("next")
        params = None
    if removed:
        print(f"Removed {removed} hidden posts left by the old scheduler - live posting takes over")
    return removed


def post_reel_live(video, caption):
    """Publish a Reel on the Page (3 steps: start, upload, finish)."""
    page_id = os.environ["FB_PAGE_ID"]
    token = os.environ["FB_PAGE_TOKEN"]
    r = requests.post(f"{GRAPH}/{page_id}/video_reels",
                      data={"upload_phase": "start", "access_token": token}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"Facebook reel start error: {r.text}")
    video_id = r.json()["video_id"]
    upload_url = r.json().get("upload_url") or f"https://rupload.facebook.com/video-upload/v23.0/{video_id}"
    data = Path(video).read_bytes()
    u = requests.post(upload_url, data=data, timeout=300,
                      headers={"Authorization": f"OAuth {token}", "offset": "0",
                               "file_size": str(len(data))})
    if u.status_code != 200:
        raise RuntimeError(f"Facebook reel upload error: {u.text}")
    f = requests.post(f"{GRAPH}/{page_id}/video_reels",
                      data={"upload_phase": "finish", "video_id": video_id, "video_state": "PUBLISHED",
                            "description": caption, "access_token": token}, timeout=120)
    if f.status_code != 200:
        raise RuntimeError(f"Facebook reel finish error: {f.text}")
    return video_id


def due_slot(now):
    """Live mode: the most recent time slot that is due now (or a little late)."""
    ist = now.astimezone(IST)
    today = ist.replace(hour=0, minute=0, second=0, microsecond=0)
    candidates = [today + timedelta(days=d, minutes=m) for d in (-1, 0) for m in daily_times()]
    due = [c for c in candidates if c <= ist + timedelta(minutes=5)
           and ist - c <= timedelta(minutes=CATCH_UP_MINUTES)]
    return max(due) if due else None


def sync_captions(caption):
    """Make every already-scheduled post use the current caption.txt (its first line is kept)."""
    page_id = os.environ["FB_PAGE_ID"]
    token = os.environ["FB_PAGE_TOKEN"]
    url = f"{GRAPH}/{page_id}/scheduled_posts"
    params = {"fields": "id,message", "limit": 100, "access_token": token}
    fixed = checked = 0
    while url:
        r = requests.get(url, params=params, timeout=60)
        if r.status_code != 200:
            print("Could not read scheduled posts:", r.text[:300])
            return
        data = r.json()
        for post in data.get("data", []):
            checked += 1
            msg = (post.get("message") or "").strip()
            if "PASTE YOUR CAPTION" in msg.upper() or caption_body(msg) != caption_body(caption):
                first = msg.partition("\n")[0].strip()
                if not first or "PASTE YOUR CAPTION" in first.upper():
                    first = caption.partition("\n")[0]
                rest = caption.partition("\n")[2]
                new = (first + ("\n" + rest if rest else "")).strip()
                u = requests.post(f"{GRAPH}/{post['id']}",
                                  data={"message": new, "access_token": token}, timeout=60)
                if u.status_code == 200:
                    fixed += 1
                else:
                    print(f"Could not update caption of {post['id']}: {u.text[:200]}")
        url = data.get("paging", {}).get("next")
        params = None                      # the "next" link already has them
    print(f"Captions: checked {checked} scheduled posts, updated {fixed}")


def refill(queue, history, dedup, seen_in_queue):
    """Ask Gemini for more quotes. Runs AFTER scheduling, so it can never block posting."""
    tries = 0
    while len(queue) < REFILL_BELOW and tries < 2:
        tries += 1
        try:
            new = ai_quotes(BATCH_SIZE, history + queue)
        except Exception as e:
            print("AI refill failed, carrying on:", e)
            new = []
        added = 0
        for q in new:
            if not dedup.is_repeat(q) and not seen_in_queue.is_repeat(q):
                queue.append(q)
                seen_in_queue.add(q)
                added += 1
        print(f"AI wrote {len(new)} quotes, {added} were new enough to keep")
        if not new:
            break
    # Reserve is only for emergencies: when less than about one day of quotes is left
    if len(queue) < RESERVE_BELOW and RESERVE.exists():
        reserve = read_blocks(RESERVE)
        taken = 0
        while reserve and len(queue) < RESERVE_BELOW + 20:
            q = reserve.pop(0)
            if not dedup.is_repeat(q) and not seen_in_queue.is_repeat(q):
                queue.append(q)
                seen_in_queue.add(q)
                taken += 1
        write_blocks(RESERVE, reserve)
        if taken:
            print(f"Took {taken} quotes from reserve.txt ({len(reserve)} left there)")


def main():
    dry_run = "--dry-run" in sys.argv
    now = datetime.now(timezone.utc)

    history = read_blocks(HISTORY)
    dedup = Dedup(history)

    # Clean the queue: drop anything already posted or duplicated inside the queue
    queue, seen_in_queue = [], Dedup([])
    for q in read_blocks(QUEUE):
        if not dedup.is_repeat(q) and not seen_in_queue.is_repeat(q):
            queue.append(q)
            seen_in_queue.add(q)

    scheduled = json.loads(SCHEDULED.read_text()) if SCHEDULED.exists() else []
    cutoff = (now - timedelta(days=1)).isoformat()
    scheduled = [s for s in scheduled if s >= cutoff]      # forget old slots
    taken = set(scheduled)
    caption = CAPTION.read_text(encoding="utf-8").strip()
    if "PASTE YOUR CAPTION" in caption.upper():
        print("caption.txt still has the placeholder text - put your real caption in it first")
        sys.exit(1)
    if not dry_run and not LIVE_MODE:
        try:
            sync_captions(caption)
        except Exception as e:
            print("Caption check failed, carrying on:", e)

    done = 0
    try:
        if LIVE_MODE:
            if not dry_run:
                try:
                    remove_bot_scheduled_posts(scheduled)
                    taken = set(scheduled)
                except Exception as e:
                    print("Cleanup of old scheduled posts failed, carrying on:", e)
            slot = due_slot(now)
            key = slot.astimezone(timezone.utc).isoformat() if slot else None
            if not slot:
                print("No time slot is due right now - nothing to post")
            elif key in taken:
                print(f"The {slot:%I:%M %p} IST slot was already posted")
            elif not queue:
                print("Queue is empty - add quotes or check the AI keys")
            else:
                quote = queue.pop(0)
                out = HERE / "output"
                out.mkdir(exist_ok=True)
                is_reel = f"{slot:%H:%M}" in REEL_SLOTS
                kind = "reel" if is_reel else "photo"
                if is_reel:
                    media = render_reel(quote, out / "post.mp4")
                else:
                    media = render(quote, out / "post.jpg")
                if dry_run:
                    print(f"[dry run] {kind} for {slot:%d %b %I:%M %p} IST -> {quote.splitlines()[0]}")
                elif is_reel:
                    post_reel_live(media, caption_for(quote, caption))
                    print(f"Posted live REEL for the {slot:%d %b %I:%M %p} IST slot -> {quote.splitlines()[0]}")
                else:
                    post_live_on_facebook(media, caption_for(quote, caption))
                    print(f"Posted live PHOTO for the {slot:%d %b %I:%M %p} IST slot -> {quote.splitlines()[0]}")
                history.append(quote)
                dedup.add(quote)
                scheduled.append(key)
                taken.add(key)
                done += 1
        for slot in ([] if LIVE_MODE else upcoming_slots(now)):
            key = slot.astimezone(timezone.utc).isoformat()
            if key in taken:
                continue
            if not queue:
                print("Queue is empty - add quotes or check the Gemini key")
                break
            quote = queue.pop(0)
            img = HERE / "output" / "post.jpg"
            img.parent.mkdir(exist_ok=True)
            render(quote, img)
            if dry_run:
                print(f"[dry run] {slot:%d %b %I:%M %p} IST -> {quote.splitlines()[0]}")
            else:
                schedule_on_facebook(img, caption_for(quote, caption), slot)
                print(f"Scheduled {slot:%d %b %I:%M %p} IST -> {quote.splitlines()[0]}")
            history.append(quote)
            dedup.add(quote)
            scheduled.append(key)
            taken.add(key)
            done += 1
        # Top up the queue for the next run (slots left empty now get filled then)
        refill(queue, history, dedup, seen_in_queue)
    finally:
        # Save progress even if Facebook failed halfway
        if not dry_run:
            write_blocks(HISTORY, history)
            write_blocks(QUEUE, queue)
            SCHEDULED.write_text(json.dumps(sorted(scheduled), indent=0))
        else:
            write_blocks(QUEUE, queue)
    print(f"Done: {done} new posts {'published' if LIVE_MODE else 'scheduled'}, {len(queue)} quotes waiting in the queue")


if __name__ == "__main__":
    main()
