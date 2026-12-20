#!/usr/bin/env python3
"""
Generate the GitHub profile assets for haroon-forge.

Reads   : profile.config.json  (+ data.json cache, README.md template blocks)
Writes  : assets/profile-card.svg, assets/snake.svg, assets/btn-*.svg, data.json
          and refreshes the marked blocks / cache-busting hashes in README.md

Only the Python standard library is used, so it runs on a bare GitHub Actions
runner with no `pip install` step.

Usage:
    python scripts/generate.py            # refresh everything
    python scripts/generate.py --offline  # rebuild SVGs from cached data.json only
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
CONFIG_PATH = ROOT / "profile.config.json"
DATA_PATH = ROOT / "data.json"
README_PATH = ROOT / "README.md"

# Subject of the commits the Refresh profile workflow creates. They are authored as the
# user (so the history shows no bot), which means GitHub also counts them as the user's
# activity - so the stats below subtract them to avoid a self-perpetuating refresh loop.
REFRESH_COMMIT_PREFIX = "chore: update profile stats"

# ──────────────────────────────────────────────────────────────────────────────
# Palette (sampled from the reference design)
# ──────────────────────────────────────────────────────────────────────────────
BG = "#0d1017"
CARD = "#161b21"
DEEP = "#010409"
BORDER = "#23282f"
BORDER2 = "#2a323c"
TEXT = "#e6edf3"
BODY = "#c9d1d9"
OUT = "#a9b3bf"
MUTED = "#8b949e"
DIM = "#6e7681"
GREEN = "#7ee787"
PURPLE = "#c5b5fc"
RED = "#f97d6f"
YELLOW = "#e0b239"
TRAFFIC_GREEN = "#7de887"
CONTRIB = ["#161b21", "#1c5a2c", "#237a39", "#2fa34a", "#7ee787"]

FONT = (
    "'JetBrains Mono','Cascadia Code','Fira Code',Consolas,"
    "'SF Mono',Menlo,'DejaVu Sans Mono','Liberation Mono',monospace"
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def log(*args):
    print("[generate]", *args, flush=True)


def esc(value) -> str:
    """Escape text for XML/HTML content."""
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# ──────────────────────────────────────────────────────────────────────────────
# Networking helpers
# ──────────────────────────────────────────────────────────────────────────────
def http_get(url: str, headers: dict | None = None, timeout: int = 25, retries: int = 2) -> bytes:
    req_headers = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - network errors vary
            last_error = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_error  # type: ignore[misc]


def strip_tags(fragment: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


def scrape_profile(username: str) -> dict:
    """Scrape public profile fields from the GitHub profile page (no token needed)."""
    page = http_get(f"https://github.com/{username}").decode("utf-8", "replace")
    found: dict = {}

    m = re.search(r'itemprop="name"[^>]*>(.*?)</span>', page, re.S)
    if m:
        name = strip_tags(m.group(1))
        if name:
            found["name"] = name

    m = re.search(r'class="p-note user-profile-bio[^"]*"[^>]*>(.*?)</div>\s*</div>', page, re.S)
    if not m:
        m = re.search(r'class="p-note user-profile-bio[^"]*"[^>]*>(.*?)</div>', page, re.S)
    if m:
        bio = strip_tags(m.group(1))
        if bio:
            found["bio"] = bio

    for tab, key in (("followers", "followers"), ("following", "following")):
        m = re.search(
            r'href="https://github\.com/%s\?tab=%s"[^>]*>(.*?)</a>' % (re.escape(username), tab),
            page,
            re.S,
        )
        if m:
            text = strip_tags(m.group(1)).replace(" ", "")
            mm = re.match(r"([\d,]+)", text)
            if mm:
                found[key] = int(mm.group(1).replace(",", ""))

    for prop, key in (("homeLocation", "location"), ("url", "blog"), ("email", "email")):
        m = re.search(r'itemprop="%s"[^>]*>(.*?)</(?:li|span|a)>' % prop, page, re.S)
        if m:
            value = strip_tags(m.group(1))
            if value and value.lower() not in ("http://", "https://"):
                found[key] = value

    return found


def scrape_contributions(username: str) -> tuple[dict, int | None]:
    """Return ({'YYYY-MM-DD': level 0..4}, total_last_year) from the public calendar."""
    page = http_get(f"https://github.com/users/{username}/contributions").decode("utf-8", "replace")
    days: dict[str, int] = {}
    for m in re.finditer(
        r'<td[^>]*data-date="(\d{4}-\d{2}-\d{2})"[^>]*data-level="(\d)"', page
    ):
        date_str, level = m.group(1), int(m.group(2))
        days[date_str] = max(days.get(date_str, 0), min(level, 4))
    total = None
    plain = re.sub(r"<[^>]+>", " ", page)
    mm = re.search(r"([\d,]+)\s*contributions?\s+in the last year", plain)
    if mm:
        total = int(mm.group(1).replace(",", ""))
    return days, total


def is_refresh_commit(item: dict, username: str) -> bool:
    """True for commits created by the Refresh profile workflow in the profile repo."""
    repo = ((item.get("repository") or {}).get("full_name") or "").lower()
    message = ((item.get("commit") or {}).get("message") or "").strip()
    return repo == f"{username}/{username}".lower() and message.startswith(REFRESH_COMMIT_PREFIX)


def fetch_rest(username: str, token: str) -> dict:
    """Fetch profile + stats through the GitHub REST API (authenticated)."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    result: dict = {}

    try:
        user = json.loads(http_get(f"https://api.github.com/users/{username}", headers=headers))
        for key in ("followers", "following", "public_repos"):
            if user.get(key) is not None:
                result[{"public_repos": "repos"}.get(key, key)] = user[key]
        profile = {}
        for key in ("name", "bio", "location", "blog", "email"):
            if user.get(key):
                profile[key] = user[key]
        if profile:
            result["profile"] = profile
    except Exception as exc:  # noqa: BLE001
        log("REST /users failed:", exc)

    try:
        repos = json.loads(
            http_get(
                f"https://api.github.com/users/{username}/repos?per_page=100&type=owner",
                headers=headers,
            )
        )
        if isinstance(repos, list):
            result["stars"] = sum(
                int(r.get("stargazers_count") or 0) for r in repos if not r.get("fork")
            )
            if "repos" not in result:
                result["repos"] = len([r for r in repos if not r.get("fork") and not r.get("private")])
    except Exception as exc:  # noqa: BLE001
        log("REST /repos failed:", exc)

    try:
        query = urllib.parse.quote(f"is:pr author:{username}")
        data = json.loads(
            http_get(
                f"https://api.github.com/search/issues?q={query}&per_page=1", headers=headers
            )
        )
        if data.get("total_count") is not None:
            result["pull_requests"] = int(data["total_count"])
    except Exception as exc:  # noqa: BLE001
        log("REST pr search failed:", exc)

    try:
        query = urllib.parse.quote(f"author:{username}")
        data = json.loads(
            http_get(
                f"https://api.github.com/search/commits?q={query}&per_page=100", headers=headers
            )
        )
        if data.get("total_count") is not None:
            items = data.get("items") or []
            refresh = [it for it in items if is_refresh_commit(it, username)]
            result["commits"] = max(int(data["total_count"]) - len(refresh), 0)
            result["refresh_commit_dates"] = [
                (((it.get("commit") or {}).get("author") or {}).get("date") or "")[:10]
                for it in refresh
            ]
    except Exception as exc:  # noqa: BLE001
        log("REST commit search failed:", exc)

    return result


def detect_mime(raw: bytes) -> str:
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def compute_streaks(days: dict) -> tuple[int, int]:
    """Return (current streak, longest streak) from {'YYYY-MM-DD': level}."""
    active = sorted(dt.date.fromisoformat(d) for d, lv in days.items() if int(lv) > 0)
    if not active:
        return 0, 0
    longest = current_run = 1
    for prev, cur in zip(active, active[1:]):
        current_run = current_run + 1 if (cur - prev).days == 1 else 1
        longest = max(longest, current_run)

    active_set = set(active)
    last_day = dt.date.fromisoformat(max(days))
    start = None
    if last_day in active_set:
        start = last_day
    elif (last_day - dt.timedelta(days=1)) in active_set:
        start = last_day - dt.timedelta(days=1)
    streak = 0
    cursor = start
    while cursor is not None and cursor in active_set:
        streak += 1
        cursor -= dt.timedelta(days=1)
    return streak, longest


def collect(cfg: dict, cached: dict, offline: bool = False) -> dict:
    username = cfg["username"]
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

    data = {
        "followers": int(cached.get("followers", 0) or 0),
        "following": int(cached.get("following", 0) or 0),
        "repos": int(cached.get("repos", 0) or 0),
        "commits": int(cached.get("commits", 0) or 0),
        "pull_requests": int(cached.get("pull_requests", 0) or 0),
        "stars": int(cached.get("stars", 0) or 0),
        "streak": int(cached.get("streak", 0) or 0),
        "longest_streak": int(cached.get("longest_streak", 0) or 0),
        "total_contributions": cached.get("total_contributions"),
        "days": dict(cached.get("days") or {}),
        "avatar_mime": cached.get("avatar_mime", ""),
        "avatar_b64": cached.get("avatar_b64", ""),
        "profile": dict(cached.get("profile") or {}),
    }

    if not offline:
        # 1) Public profile page (works with or without a token)
        try:
            scraped = scrape_profile(username)
            for key, value in scraped.items():
                if key in ("followers", "following"):
                    data[key] = value
                elif value:
                    data["profile"][key] = value
        except Exception as exc:  # noqa: BLE001
            log("profile scrape failed:", exc)

        # 2) Contribution calendar
        calendar_scraped = False
        try:
            days, total = scrape_contributions(username)
            if days:
                data["days"] = days
                data["total_contributions"] = (
                    total if total is not None else sum(1 for v in days.values() if v > 0)
                )
                calendar_scraped = True
        except Exception as exc:  # noqa: BLE001
            log("contributions scrape failed:", exc)

        # 3) Authenticated REST (precise stats)
        if token:
            rest = fetch_rest(username, token)
            for key in ("followers", "following", "repos", "stars", "commits", "pull_requests"):
                if rest.get(key) is not None:
                    data[key] = int(rest[key])
            for key, value in (rest.get("profile") or {}).items():
                if value:
                    data["profile"][key] = value
            # The calendar counts the workflow's own refresh commits (authored as the user).
            # Leave them out of the total so a refresh never triggers another refresh by itself.
            refresh_dates = rest.get("refresh_commit_dates") or []
            if calendar_scraped and refresh_dates and data.get("total_contributions") is not None:
                cutoff = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=365)).isoformat()
                recent = sum(1 for d in refresh_dates if d and d >= cutoff)
                data["total_contributions"] = max(int(data["total_contributions"]) - recent, 0)
        else:
            log("no GITHUB_TOKEN set - keeping cached REST stats (commits, PRs, stars, repos)")

        # 4) Avatar (embedded as a data URI so the SVG stays self-contained)
        try:
            raw = http_get(f"https://github.com/{username}.png?size=240")
            mime = detect_mime(raw)
            if mime and len(raw) < 600_000:
                data["avatar_mime"] = mime
                data["avatar_b64"] = base64.b64encode(raw).decode("ascii")
            else:
                log("avatar response not a supported image - keeping cached avatar")
        except Exception as exc:  # noqa: BLE001
            log("avatar fetch failed:", exc)

    if not data["avatar_b64"]:
        data["avatar_mime"] = ""
    data["streak"], data["longest_streak"] = compute_streaks(data["days"])
    if data["total_contributions"] is None and data["days"]:
        data["total_contributions"] = sum(1 for v in data["days"].values() if v > 0)
    return data


# ──────────────────────────────────────────────────────────────────────────────
# Text helpers
# ──────────────────────────────────────────────────────────────────────────────
def fmt_count(value) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = 0
    if n < 100_000:
        return f"{n:,}"
    if n < 10_000_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return f"{n / 1_000_000:.1f}m".replace(".0m", "m")


def wrap_text(text: str, max_chars: int) -> list[str]:
    words = str(text).split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    for word in words:
        while len(word) > max_chars:  # hard-split very long tokens
            if current:
                lines.append(current)
                current = ""
            lines.append(word[: max_chars - 1] + "…")
            word = word[max_chars - 1 :]
        candidate = f"{current} {word}".strip()
        if len(candidate) <= max_chars or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    if len(lines) > 3:
        lines = lines[:3]
        lines[2] = lines[2][: max_chars - 1] + "…"
    return lines


def build_info_rows(cfg: dict) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    if cfg.get("location"):
        rows.append(("Location", str(cfg["location"])))
    if cfg.get("website"):
        rows.append(("Site", re.sub(r"^https?://", "", str(cfg["website"])).rstrip("/")))
    if cfg.get("email"):
        rows.append(("Mail", str(cfg["email"])))
    for social in cfg.get("socials", []):
        label = str(social.get("label") or "Link")
        value = str(social.get("handle") or social.get("url") or "")
        if value:
            rows.append((label, value))
    trimmed: list[tuple[str, str]] = []
    for label, value in rows[:4]:
        budget = max(6, 31 - len(label) - 2)
        if len(value) > budget:
            value = value[: budget - 1] + "…"
        trimmed.append((label, value))
    return trimmed


def calendar_start(days: dict) -> tuple[dt.date | None, int]:
    if not days:
        return None, 0
    dates = sorted(dt.date.fromisoformat(d) for d in days)
    first, last = dates[0], dates[-1]
    start = first - dt.timedelta(days=(first.weekday() + 1) % 7)  # back to Sunday
    ncols = ((last - start).days // 7) + 1
    return start, ncols


# ──────────────────────────────────────────────────────────────────────────────
# Card SVG  (the "profile + terminal window" hero, 840 x 584)
# ──────────────────────────────────────────────────────────────────────────────
def render_card(cfg: dict, data: dict) -> str:
    W, H = 840, 584
    PY, PH = 14, 556
    PB = PY + PH  # 570
    LX, LW = 14, 252
    RX, RW = 278, 548
    username = cfg["username"]
    name = str(cfg.get("name") or data["profile"].get("name") or username)
    bio = str(cfg.get("bio") or data["profile"].get("bio") or "")
    info_rows = build_info_rows(cfg)

    out: list[str] = []
    out.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
        f'viewBox="0 0 {W} {H}" role="img">'
    )
    out.append(f"<style>text{{font-family:{FONT};}}</style>")

    # Panels
    out.append(
        f'<rect x="{LX}" y="{PY}" width="{LW}" height="{PH}" rx="16" fill="{BG}" stroke="{BORDER}"/>'
    )
    out.append(
        f'<rect x="{RX}" y="{PY}" width="{RW}" height="{PH}" rx="16" fill="{BG}" stroke="{BORDER}"/>'
    )

    # ── Left panel: profile ────────────────────────────────────────────────
    cx = LX + LW // 2
    R = 95
    cy = PY + 26 + R  # 135
    out.append(
        f'<circle cx="{cx}" cy="{cy}" r="{R + 7}" fill="none" stroke="{GREEN}" '
        f'stroke-opacity="0.10" stroke-width="6"/>'
    )
    out.append(
        f'<circle cx="{cx}" cy="{cy}" r="{R}" fill="{CARD}" stroke="{GREEN}" stroke-width="2.5"/>'
    )
    if data.get("avatar_b64"):
        inner = R - 4
        out.append(f'<clipPath id="avatarClip"><circle cx="{cx}" cy="{cy}" r="{inner}"/></clipPath>')
        out.append(
            f'<image x="{cx - inner}" y="{cy - inner}" width="{inner * 2}" height="{inner * 2}" '
            f'href="data:{data["avatar_mime"]};base64,{data["avatar_b64"]}" '
            f'clip-path="url(#avatarClip)" preserveAspectRatio="xMidYMid slice"/>'
        )
    else:
        out.append(
            f'<text x="{cx}" y="{cy + 12}" text-anchor="middle" font-size="36" '
            f'font-weight="700" fill="{PURPLE}">&lt;/&gt;</text>'
        )

    tx = LX + 26
    content_w = LW - 52  # 226? -> 200
    bio_lines = wrap_text(bio, int(content_w / (11.2 * 0.6)))
    name_size = min(28.0, content_w / max(1, len(name)) / 0.62) if name else 28.0
    name_size = max(18.0, name_size)

    boxes_y = PB - 22 - 62  # 486
    box_h = 62

    def positions(shift: float):
        nb = cy + R + 46 + shift
        hb = nb + 22
        b0 = hb + 28
        if bio_lines:
            bl = b0 + (len(bio_lines) - 1) * 18
            d1 = bl + 12
        else:
            bl = hb
            d1 = hb
        if info_rows:
            i0 = d1 + 24
            il = i0 + (len(info_rows) - 1) * 21
            d2 = il + 12
        else:
            i0 = d1
            il = d1
            d2 = d1
        return nb, hb, b0, d1, i0, il, d2

    nb, hb, b0, d1, i0, il, d2 = positions(0)
    slack = boxes_y - d2 - 18
    shift = min(slack, 44) if slack > 0 else 0
    if shift:
        nb, hb, b0, d1, i0, il, d2 = positions(shift)

    # name + handle
    out.append(
        f'<text x="{tx}" y="{nb}" font-size="{name_size:.1f}" font-weight="700" '
        f'fill="{TEXT}" letter-spacing="-0.3">{esc(name)}</text>'
    )
    out.append(
        f'<text x="{tx}" y="{hb}" font-size="13" fill="{MUTED}">@{esc(username)}</text>'
    )

    # bio
    for i, line in enumerate(bio_lines):
        out.append(
            f'<text x="{tx}" y="{b0 + i * 18}" font-size="11.2" fill="{BODY}">{esc(line)}</text>'
        )

    if bio_lines:
        out.append(f'<line x1="{tx}" y1="{d1}" x2="{LX + LW - 26}" y2="{d1}" stroke="{BORDER}"/>')

    # info rows
    for i, (label, value) in enumerate(info_rows):
        out.append(
            f'<text x="{tx}" y="{i0 + i * 21}" font-size="10.8">'
            f'<tspan fill="{MUTED}">{esc(label)}:</tspan>'
            f'<tspan fill="{BODY}">&#160;{esc(value)}</tspan></text>'
        )
    if info_rows:
        out.append(f'<line x1="{tx}" y1="{d2}" x2="{LX + LW - 26}" y2="{d2}" stroke="{BORDER}"/>')

    # followers / following boxes
    boxes = [
        (tx, f"[{fmt_count(data.get('followers', 0))}]", "followers", GREEN),
        (tx + 104, f"[{fmt_count(data.get('following', 0))}]", "following", PURPLE),
    ]
    for bx, value, label, color in boxes:
        bw = content_w - 104  # 96
        out.append(
            f'<rect x="{bx}" y="{boxes_y}" width="{bw}" height="{box_h}" rx="10" '
            f'fill="{CARD}" stroke="{BORDER}"/>'
        )
        fs = min(20.0, (bw - 22) / (len(value) * 0.6))
        out.append(
            f'<text x="{bx + 12}" y="{boxes_y + 27}" font-size="{fs:.1f}" font-weight="700" '
            f'fill="{color}">{esc(value)}</text>'
        )
        out.append(
            f'<text x="{bx + 12}" y="{boxes_y + 46}" font-size="10.5" fill="{MUTED}">{label}</text>'
        )

    # ── Right panel: terminal window ───────────────────────────────────────
    cxl = RX + 20  # 298
    cxr = RX + RW - 20  # 806
    pw = cxr - cxl  # 508

    # title bar
    for i, color in enumerate((RED, YELLOW, TRAFFIC_GREEN)):
        out.append(f'<circle cx="{RX + 24 + i * 18}" cy="{PY + 26}" r="5" fill="{color}"/>')
    out.append(
        f'<text x="{RX + 82}" y="{PY + 30}" font-size="11.5">'
        f'<tspan fill="{MUTED}">{esc(username)}</tspan>'
        f'<tspan fill="{DIM}">&#160;/&#160;</tspan>'
        f'<tspan fill="{BODY}">README.md</tspan></text>'
    )
    out.append(
        f'<line x1="{RX + 16}" y1="{PY + 52}" x2="{RX + RW - 16}" y2="{PY + 52}" stroke="{BORDER}"/>'
    )

    # heading
    prefix = str(cfg.get("heading") or "Hi, I'm")
    head_size = min(34.0, pw / max(1, (len(prefix) + 1 + len(name))) / 0.62)
    out.append(
        f'<text x="{cxl}" y="{PY + 104}" font-size="{head_size:.1f}" font-weight="800" '
        f'letter-spacing="-0.5">'
        f'<tspan fill="{TEXT}">{esc(prefix)}</tspan>'
        f'<tspan fill="{TEXT}">&#160;</tspan>'
        f'<tspan fill="{GREEN}">{esc(name)}</tspan></text>'
    )

    # tagline: typewriter reveal (SMIL clip) + blinking "_" cursor.
    # The base width of the clip rect is the FULL width, so browsers without SMIL
    # simply show the complete line; the animation overrides it from t=0.
    tag = str(cfg.get("tagline") or "")
    line = f"> {tag}_"
    tag_size = min(15.0, pw / max(1, len(line)) / 0.6)
    ty = PY + 136
    full_w = len(line) * tag_size * 0.62 + 6
    dur = 2.3
    out.append(
        f'<clipPath id="tagClip"><rect x="{cxl}" y="{ty - tag_size - 2:.1f}" width="{full_w:.1f}" height="{tag_size + 8:.1f}">'
        f'<animate attributeName="width" values="0;0;{full_w:.1f};{full_w:.1f}" keyTimes="0;0.16;0.9;1" '
        f'dur="{dur:.1f}s" begin="0s" fill="freeze"/></rect></clipPath>'
    )
    t = esc(tag).replace(" ", "&#160;")
    out.append(
        f'<text x="{cxl}" y="{ty}" font-size="{tag_size:.1f}" fill="{PURPLE}" clip-path="url(#tagClip)">'
        f'<tspan>&gt;&#160;{t}</tspan>'
        f'<tspan fill="{GREEN}">_'
        f'<animate attributeName="opacity" values="1;1;0;0;1" keyTimes="0;0.42;0.5;0.92;1" '
        f'dur="1.1s" begin="{dur:.1f}s" repeatCount="indefinite"/></tspan></text>'
    )

    # command box
    box_x, box_y, box_w, box_h = cxl, PY + 154, pw, 102
    out.append(
        f'<rect x="{box_x}" y="{box_y}" width="{box_w}" height="{box_h}" rx="10" '
        f'fill="{DEEP}" stroke="{BORDER}"/>'
    )
    lx = box_x + 18
    max_cmd_chars = int((box_w - 36) / (12.2 * 0.6))
    roles = str(cfg.get("roles") or "")[:max_cmd_chars]
    working_on = str(cfg.get("now_working_on") or "")[:max_cmd_chars]
    cmd_lines = [
        ("cmd", "whoami"),
        ("out", roles),
        ("cmd", "now --working-on"),
        ("out", working_on),
    ]
    for i, (kind, text) in enumerate(cmd_lines):
        yb = box_y + 24 + i * 21
        if kind == "cmd":
            out.append(
                f'<text x="{lx}" y="{yb}" font-size="12.2">'
                f'<tspan fill="{GREEN}" font-weight="700">$</tspan>'
                f'<tspan fill="{TEXT}">&#160;{esc(text)}</tspan></text>'
            )
        else:
            out.append(f'<text x="{lx}" y="{yb}" font-size="12.2" fill="{OUT}">{esc(text)}</text>')

    # skill pills
    pill_h, pill_fs, pill_pad, pill_gap = 26, 11.5, 12, 7
    row_y = PY + 270  # 284
    px = cxl
    for idx, skill in enumerate(cfg.get("skills", [])):
        if isinstance(skill, dict):
            label = str(skill.get("name") or "")
            accent = str(skill.get("accent") or ("green" if idx % 2 == 0 else "purple"))
        else:
            label = str(skill)
            accent = "green" if idx % 2 == 0 else "purple"
        if not label:
            continue
        color = GREEN if accent == "green" else PURPLE
        w = round(len(label) * pill_fs * 0.6 + pill_pad * 2, 1)
        if px + w > cxr and px > cxl:
            px = cxl
            row_y += pill_h + 6
        if row_y + pill_h > PY + 340:
            break  # out of room (max two rows)
        out.append(
            f'<rect x="{px:.1f}" y="{row_y}" width="{w:.1f}" height="{pill_h}" rx="{pill_h / 2}" '
            f'fill="{CARD}" stroke="{BORDER2}"/>'
        )
        out.append(
            f'<text x="{px + w / 2:.1f}" y="{row_y + 17}" text-anchor="middle" font-size="{pill_fs}" '
            f'fill="{color}">{esc(label)}</text>'
        )
        px += w + pill_gap

    # stat cards
    sy, sc_h, sc_gap = PY + 340, 84, 8
    sc_w = (pw - 3 * sc_gap) / 4
    cards = [
        ("commits", data.get("commits", 0), GREEN),
        ("pull requests", data.get("pull_requests", 0), PURPLE),
        ("stars earned", data.get("stars", 0), GREEN),
        ("day streak", data.get("streak", 0), PURPLE),
    ]
    for i, (label, value, color) in enumerate(cards):
        sx = cxl + i * (sc_w + sc_gap)
        out.append(
            f'<rect x="{sx:.1f}" y="{sy}" width="{sc_w:.1f}" height="{sc_h}" rx="12" '
            f'fill="{CARD}" stroke="{BORDER}"/>'
        )
        text = f"[{fmt_count(value)}]"
        fs = min(21.0, (sc_w - 26) / (len(text) * 0.6))
        out.append(
            f'<text x="{sx + 13:.1f}" y="{sy + 40}" font-size="{fs:.1f}" font-weight="700" '
            f'fill="{color}">{esc(text)}</text>'
        )
        out.append(
            f'<text x="{sx + 13:.1f}" y="{sy + 62}" font-size="10.3" fill="{MUTED}">{esc(label)}</text>'
        )

    # contribution caption + legend
    cap_y = PY + 446
    total = data.get("total_contributions")
    caption = (
        f"{int(total):,} contributions in the last year"
        if total is not None
        else "Contributions in the last year"
    )
    out.append(f'<text x="{cxl}" y="{cap_y}" font-size="10.3" fill="{MUTED}">{esc(caption)}</text>')

    leg_fs, sw, swgap = 10.0, 8.0, 2.5
    char_w = leg_fs * 0.6
    sw_total = 5 * sw + 4 * swgap
    x_more = cxr - 4 * char_w
    x_sw = x_more - 6 - sw_total
    x_less = x_sw - 6 - 4 * char_w
    out.append(f'<text x="{x_less:.1f}" y="{cap_y}" font-size="{leg_fs}" fill="{MUTED}">Less</text>')
    for k in range(5):
        out.append(
            f'<rect x="{x_sw + k * (sw + swgap):.1f}" y="{cap_y - 8.5}" width="{sw}" height="{sw}" '
            f'rx="2" fill="{CONTRIB[k]}"/>'
        )
    out.append(f'<text x="{x_more:.1f}" y="{cap_y}" font-size="{leg_fs}" fill="{MUTED}">More</text>')

    # contribution grid
    days = data.get("days") or {}
    start, ncols = calendar_start(days)
    if start and ncols:
        ncols = min(ncols, 53)
        pitch, cell = 10, 8
        grid_w = ncols * pitch - (pitch - cell)
        gx0 = RX + (RW - grid_w) / 2
        gy0 = PY + 456  # 470
        for date_str, level in days.items():
            d = dt.date.fromisoformat(date_str)
            col = (d - start).days // 7
            row = (d.weekday() + 1) % 7
            if not (0 <= col < ncols):
                continue
            lv = max(0, min(4, int(level)))
            out.append(
                f'<rect x="{gx0 + col * pitch:.1f}" y="{gy0 + row * pitch:.1f}" width="{cell}" '
                f'height="{cell}" rx="2.5" fill="{CONTRIB[lv]}"/>'
            )

    out.append("</svg>")
    return "\n".join(out) + "\n"


# ──────────────────────────────────────────────────────────────────────────────
# Snake SVG  (snake slithers across the contribution grid and eats cells)
# ──────────────────────────────────────────────────────────────────────────────
def render_snake(cfg: dict, data: dict) -> str:
    W, H = 840, 176
    NROWS = 7
    days = data.get("days") or {}
    start, ncols = calendar_start(days)
    if not start or not ncols:
        ncols = 53
        start = None
    ncols = min(ncols, 53)

    pitch, cell = 13, 10
    grid_w = ncols * pitch - (pitch - cell)
    grid_h = NROWS * pitch - (pitch - cell)
    x0 = (W - grid_w) / 2
    y0 = (H - grid_h) / 2

    def xc(col: float) -> float:
        return x0 + col * pitch + cell / 2

    def yc(row: float) -> float:
        return y0 + row * pitch + cell / 2

    # serpentine order over every cell
    order: list[tuple[int, int]] = []
    for r in range(NROWS):
        cols = range(ncols) if r % 2 == 0 else range(ncols - 1, -1, -1)
        for c in cols:
            order.append((c, r))

    sx, sy = xc(order[0][0]), yc(order[0][1])
    seg = [f"M{sx:.1f} {sy:.1f}"]
    prev = order[0]
    for c, r in order[1:]:
        if c != prev[0]:
            seg.append(f"H{xc(c):.1f}")
        else:
            seg.append(f"V{yc(r):.1f}")
        prev = (c, r)
    ex, ey = xc(order[-1][0]), yc(order[-1][1])
    exit_x, top_y, left_x = W + 70, -70, -70
    seg.append(f"L{exit_x} {ey:.1f}")
    seg.append(f"L{exit_x} {top_y}")
    seg.append(f"L{left_x} {top_y}")
    seg.append(f"L{left_x} {sy:.1f}")
    seg.append("Z")
    path_d = " ".join(seg)

    visible_len = (len(order) - 1) * pitch
    return_len = (
        (exit_x - ex) + (ey - top_y) + (exit_x - left_x) + (sy - top_y) + (sx - left_x)
    )
    total_len = visible_len + return_len
    dur = 50.0
    index_of = {pos: i for i, pos in enumerate(order)}

    out: list[str] = []
    out.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img">'
    )
    out.append(f'<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="16" fill="{BG}" stroke="{BORDER}"/>')
    out.append(f'<defs><path id="snakePath" d="{path_d}"/></defs>')

    # contribution cells (eaten when the snake head arrives)
    if start:
        for date_str, level in days.items():
            d = dt.date.fromisoformat(date_str)
            col = (d - start).days // 7
            row = (d.weekday() + 1) % 7
            if not (0 <= col < ncols):
                continue
            lv = max(0, min(4, int(level)))
            rx_, ry_ = x0 + col * pitch, y0 + row * pitch
            if lv > 0:
                i = index_of.get((col, row), 0)
                k = (i * pitch) / total_len
                k2 = min(1.0, k + 0.0025)
                out.append(
                    f'<rect x="{rx_:.1f}" y="{ry_:.1f}" width="{cell}" height="{cell}" rx="2.5" '
                    f'fill="{CONTRIB[lv]}"><animate attributeName="fill" '
                    f'values="{CONTRIB[lv]};{CONTRIB[lv]};{BG}" keyTimes="0;{k:.4f};{k2:.4f}" '
                    f'dur="{dur:.0f}s" repeatCount="indefinite"/></rect>'
                )
            else:
                out.append(
                    f'<rect x="{rx_:.1f}" y="{ry_:.1f}" width="{cell}" height="{cell}" rx="2.5" '
                    f'fill="{CONTRIB[0]}"/>'
                )

    # snake: head + trailing segments, all following the same path
    motion = (
        f'<animateMotion dur="{dur:.0f}s" repeatCount="indefinite"{{begin}}>'
        f'<mpath xlink:href="#snakePath" href="#snakePath"/></animateMotion>'
    )
    # A negative begin makes a segment run AHEAD along the path, so the head
    # gets the largest negative offset and the tail starts at 0.
    nseg = 14
    delay = 0.115
    for k in range(nseg):
        begin_sec = -((nseg - 1 - k) * delay)
        if k == 0:
            out.append(
                '<rect x="-6.5" y="-6.5" width="13" height="13" rx="3.5" fill="#b9f6c0">'
                + motion.format(begin=f' begin="{begin_sec:.3f}s"')
                + "</rect>"
            )
        else:
            opacity = max(0.45, 1 - k * 0.042)
            out.append(
                f'<rect x="-5.5" y="-5.5" width="11" height="11" rx="3" fill="{GREEN}" opacity="{opacity:.2f}">'
                + motion.format(begin=f' begin="{begin_sec:.3f}s"' if begin_sec else "")
                + "</rect>"
            )

    out.append("</svg>")
    return "\n".join(out) + "\n"


# ──────────────────────────────────────────────────────────────────────────────
# Pill buttons for the "connect" section
# ──────────────────────────────────────────────────────────────────────────────
ICON_PATHS = {
    "github": (
        "M12 .297c-6.63 0-12 5.373-12 12 0 5.303 3.438 9.8 8.205 11.385.6.113.82-.258.82-.577 "
        "0-.285-.01-1.04-.015-2.04-3.338.724-4.042-1.61-4.042-1.61C4.422 18.07 3.633 17.7 3.633 17.7"
        "c-1.087-.744.084-.729.084-.729 1.205.084 1.838 1.236 1.838 1.236 1.07 1.835 2.809 1.305 "
        "3.495.998.108-.776.417-1.305.76-1.605-2.665-.3-5.466-1.332-5.466-5.93 0-1.31.465-2.38 "
        "1.235-3.22-.135-.303-.54-1.523.105-3.176 0 0 1.005-.322 3.3 1.23.96-.267 1.98-.399 3-.405 "
        "1.02.006 2.04.138 3 .405 2.28-1.552 3.285-1.23 3.285-1.23.645 1.653.24 2.873.12 3.176.765.84 "
        "1.23 1.91 1.23 3.22 0 4.61-2.805 5.625-5.475 5.92.42.36.81 1.096.81 2.22 0 1.606-.015 "
        "2.896-.015 3.286 0 .315.21.69.825.57C20.565 22.092 24 17.592 24 12.297c0-6.627-5.373-12-12-12"
    ),
    "linkedin": (
        "M20.447 20.452h-3.554v-5.569c0-1.328-.027-3.037-1.852-3.037-1.853 0-2.136 1.445-2.136 "
        "2.939v5.667H9.351V9h3.414v1.561h.046c.477-.9 1.637-1.85 3.37-1.85 3.601 0 4.267 2.37 "
        "4.267 5.455v6.286zM5.337 7.433c-1.144 0-2.063-.926-2.063-2.065 0-1.138.92-2.063 2.063-2.063 "
        "1.14 0 2.064.925 2.064 2.063 0 1.139-.925 2.065-2.064 2.065zm1.782 13.019H3.555V9h3.564v11.452z"
        "M22.225 0H1.771C.792 0 0 .774 0 1.729v20.542C0 23.227.792 24 1.771 24h20.451C23.2 24 24 23.227 "
        "24 22.271V1.729C24 .774 23.2 0 22.225 0z"
    ),
}

STROKE_ICONS = {
    "mail": (
        '<rect x="2" y="4" width="20" height="16" rx="2"/>'
        '<path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>'
    ),
    "globe": (
        '<circle cx="12" cy="12" r="10"/><path d="M2 12h20"/>'
        '<path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>'
    ),
}


def render_badge(icon: str, label: str, accent: str) -> str:
    color = GREEN if accent == "green" else PURPLE
    fs, h = 12.5, 30.0
    pad_l, icon_s, gap, pad_r = 11.0, 14.0, 8.0, 18.0
    W = int(round(pad_l + icon_s + gap + len(label) * fs * 0.6 + pad_r))
    Hh = int(h)
    iy = (h - icon_s) / 2
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{Hh}" viewBox="0 0 {W} {Hh}" role="img">',
        f"<style>text{{font-family:{FONT};}}</style>",
        f'<rect x="0.5" y="0.5" width="{W - 1}" height="{Hh - 1}" rx="{h / 2 - 0.5}" fill="{CARD}" stroke="{BORDER2}"/>',
    ]
    if icon in ICON_PATHS:
        out.append(
            f'<g transform="translate({pad_l},{iy}) scale({icon_s / 24:.4f})">'
            f'<path fill="{color}" d="{ICON_PATHS[icon]}"/></g>'
        )
    else:
        out.append(
            f'<svg x="{pad_l}" y="{iy}" width="{icon_s}" height="{icon_s}" viewBox="0 0 24 24" '
            f'fill="none" stroke="{color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
            f"{STROKE_ICONS.get(icon, STROKE_ICONS['globe'])}</svg>"
        )
    out.append(
        f'<text x="{pad_l + icon_s + gap:.1f}" y="{h / 2 + fs * 0.36:.1f}" font-size="{fs}" '
        f'fill="{TEXT}">{esc(label)}</text>'
    )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def build_badges(cfg: dict) -> list[dict]:
    username = cfg["username"]
    badges: list[dict] = [
        {
            "file": "btn-github.svg",
            "icon": "github",
            "label": f"@{username}",
            "accent": "green",
            "url": f"https://github.com/{username}",
            "alt": f"GitHub - @{username}",
        }
    ]
    used = {"btn-github.svg"}

    def unique(name: str) -> str:
        candidate, n = name, 2
        while candidate in used:
            stem = name[:-4]
            candidate = f"{stem}-{n}.svg"
            n += 1
        used.add(candidate)
        return candidate

    for social in cfg.get("socials", []):
        url = str(social.get("url") or "").strip()
        if not url:
            continue
        label = str(social.get("label") or "Link")
        handle = str(social.get("handle") or url)
        is_linkedin = str(social.get("type") or "").lower() == "linkedin" or "linkedin.com" in url
        icon = "linkedin" if is_linkedin else "globe"
        accent = "purple" if is_linkedin else "green"
        button = social.get("button") or f"{label} · {handle}"
        base = "btn-linkedin.svg" if is_linkedin else "btn-link.svg"
        badges.append(
            {
                "file": unique(base),
                "icon": icon,
                "label": str(button),
                "accent": accent,
                "url": url,
                "alt": str(button),
            }
        )

    website = str(cfg.get("website") or "").strip()
    if website:
        url = website if re.match(r"^https?://", website) else f"https://{website}"
        disp = re.sub(r"^https?://", "", website).rstrip("/")
        badges.append(
            {
                "file": unique("btn-website.svg"),
                "icon": "globe",
                "label": disp,
                "accent": "purple",
                "url": url,
                "alt": disp,
            }
        )

    email = str(cfg.get("email") or "").strip()
    if email:
        badges.append(
            {
                "file": unique("btn-mail.svg"),
                "icon": "mail",
                "label": email,
                "accent": "green",
                "url": f"mailto:{email}",
                "alt": email,
            }
        )
    return badges


# ──────────────────────────────────────────────────────────────────────────────
# README block builders
# ──────────────────────────────────────────────────────────────────────────────
def render_projects_block(cfg: dict) -> str:
    lines = ["| Project | What it does | Built with |", "| :------ | :----------- | :--------- |"]
    for project in cfg.get("projects", []):
        name = str(project.get("name") or "").strip()
        desc = str(project.get("description") or "").strip()
        stack = project.get("stack") or ""
        if isinstance(stack, (list, tuple)):
            stack = " · ".join(str(s) for s in stack)
        if not name:
            continue
        title = f"**[{name}]({project['url']})**" if project.get("url") else f"**{name}**"
        lines.append(f"| {title} | {desc} | {stack} |")
    lines.append("")
    username = cfg["username"]
    lines.append(
        f'<sub>↳ more on <a href="https://github.com/{username}?tab=repositories">'
        f"github.com/{username}</a></sub>"
    )
    return "\n".join(lines)


def render_badges_block(badges: list[dict]) -> str:
    parts = [
        f'<a href="{esc(b["url"])}"><img src="assets/{b["file"]}?v=00000000" alt="{esc(b["alt"])}" height="30" /></a>'
        for b in badges
    ]
    return "\n".join(parts)


def replace_block(text: str, name: str, body: str) -> str:
    pattern = re.compile(
        r"(<!--\s*" + re.escape(name) + r":START\s*-->)(.*?)(<!--\s*" + re.escape(name) + r":END\s*-->)",
        re.S,
    )
    if not pattern.search(text):
        return text
    return pattern.sub(lambda m: f"{m.group(1)}\n{body.strip()}\n{m.group(3)}", text)


def update_readme(hashes: dict, cfg: dict, badges: list[dict]) -> bool:
    if not README_PATH.exists():
        return False
    original = README_PATH.read_text(encoding="utf-8")
    text = original

    # blocks first (they may introduce new asset references), then hashes
    text = replace_block(text, "PROJECTS", render_projects_block(cfg))
    text = replace_block(text, "BADGES", render_badges_block(badges))

    for name, digest in hashes.items():
        text = re.sub(
            r"(assets/" + re.escape(name) + r"\?v=)[0-9a-fA-F]{8}",
            lambda m, d=digest: m.group(1) + d,
            text,
        )

    if text != original:
        README_PATH.write_text(text, encoding="utf-8", newline="\n")
        return True
    return False


# ──────────────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────────────
def comparable(data: dict) -> dict:
    return {k: v for k, v in data.items() if k != "fetched_at"}


def main() -> int:
    offline = "--offline" in sys.argv[1:]
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cached = json.loads(DATA_PATH.read_text(encoding="utf-8")) if DATA_PATH.exists() else {}

    data = collect(cfg, cached, offline=offline)

    ASSETS.mkdir(parents=True, exist_ok=True)
    badges = build_badges(cfg)
    files: dict[str, str] = {
        "profile-card.svg": render_card(cfg, data),
        "snake.svg": render_snake(cfg, data),
    }
    for badge in badges:
        files[badge["file"]] = render_badge(badge["icon"], badge["label"], badge["accent"])

    # remove stale buttons
    for stale in ASSETS.glob("btn-*.svg"):
        if stale.name not in files:
            stale.unlink()

    hashes: dict[str, str] = {}
    changed_assets: list[str] = []
    for name, content in files.items():
        path = ASSETS / name
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8", newline="\n")
            changed_assets.append(name)
        hashes[name] = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]

    readme_changed = update_readme(hashes, cfg, badges)

    data_changed = False
    if not cached or comparable(cached) != comparable(data):
        payload = {"fetched_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        payload.update(comparable(data))
        DATA_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        data_changed = True

    log(
        "followers=%s following=%s repos=%s commits=%s prs=%s stars=%s streak=%s total_contrib=%s"
        % (
            data.get("followers"),
            data.get("following"),
            data.get("repos"),
            data.get("commits"),
            data.get("pull_requests"),
            data.get("stars"),
            data.get("streak"),
            data.get("total_contributions"),
        )
    )
    log("assets written:", ", ".join(changed_assets) if changed_assets else "(no changes)")
    log("README changed:", readme_changed, "| data.json changed:", data_changed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
