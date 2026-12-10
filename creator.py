"""Wigglesworth creator rewards system.

Existing Content Creators post a video link in the submissions channel. The bot
checks what it can automatically (duplicate links, video exists, duration,
public status, channel ownership) and either approves it or sends it to staff
review. Approved videos award Creator Credits, which can be redeemed for
in-game rewards fulfilled by staff.

Storage lives in DATA_DIR/creator.json so redeploys do not wipe progress.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import random
import re
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

import aiohttp
import discord

BUILD = "2026-12-09.9"  # bump on every push; printed at startup

bm = None
_bot = None

DATA_FILE = None
DATA = {}
_DECIDING: set[str] = set()

PREFIX = "."
HTTP_TIMEOUT = 12
SITE_DATA_URL = os.getenv(
    "CREATOR_SITE_DATA_URL",
    "https://raw.githubusercontent.com/testacc31222-netizen/"
    "wigglesworth-moderator-apps/main/data.live.json").strip()

# ---------- reward catalog (launch set) ----------
# All amounts are Creator Credits. Only the rewards staff approved for launch are
# listed here; add more entries later without touching the rest of the system.
REWARD_CATALOG = [
    {"id": "cash", "name": "In-game cash bundle", "price": 250, "kind": "In-game",
     "desc": "A bundle of in-game cash handed over by staff."},
    {"id": "wheel", "name": "Mystery Cosmetic Drop", "price": 400, "kind": "Cosmetic",
     "desc": "A random cosmetic is picked instantly and shown to you. Staff deliver it in-game within 12 hours."},
    {"id": "doublexp", "name": "Double XP weekend (whole server)", "price": 1500,
     "kind": "Community",
     "desc": "Staff turns on double XP for the whole server for one weekend."},
    {"id": "gold", "name": "Extra Gold", "price": 300, "kind": "In-game",
     "desc": "100 Gold delivered in-game by staff within 12 hours."},
    {"id": "gift", "name": "Gift a Drop", "price": 450, "kind": "Cosmetic",
     "desc": "Buy a Mystery Cosmetic Drop for another creator. They get a random "
              "cosmetic, picked instantly; staff deliver it in-game within 12 hours.",
     "aliases": ["giftadrop", "gift-a-drop"]},
    {"id": "reroll", "name": "Reroll Token", "price": 150, "kind": "Cosmetic",
     "desc": "Swap the cosmetic on your pending Mystery Drop once. The new "
              "cosmetic gets a fresh 12-hour delivery window.",
     "aliases": ["rerolltoken", "reroll-token"]},
    {"id": "doublecredit", "name": "2× Credits Voucher", "price": 600, "kind": "Boost",
     "desc": "Staff activate it within 12 hours; your next approved video earns "
              "double credits. Only one voucher can be active at a time.",
     "aliases": ["2x", "voucher", "double-credits", "doublecredits"]},
]

# Mystery Cosmetic Drop pool: every cosmetic has an equal chance (option 1A).
# Add/remove names here to change what buyers can win. Staff/admin-only items
# were deliberately left out of this pool.
COSMETIC_POOL = [
    "Deer Antelers", "Aurora Skin", "Day 1 Headband", "Beach Ball Hat",
    "Giant Candy Cane", "Cauldron Balloon", "Ghost Balloon", "Grave Balloon",
    "Pumpkin Balloon", "Balloon Sword", "Bow Tie", "Candy Cane",
    "Content Creator Badge", "Chickenrun text (only for chicken run)",
    "Breakable Coconut", "Cherry Hat", "Shirt launch day", "DiscoBall Skin",
    "Dum Sticky Note", "Devil Sahur", "Devil Sahur Bat", "Egg Hat",
    "Elf Hat", "Bib", "Carving Fork", "Pumpkin Pie", "Fire Eye",
    "Red Beenie", "Flash light 2", "Frostbite Skin", "Ghost Eye",
    "Gingerbread Man", "GlassSkin", "Gold Banana", "Gold Cane", "Gold Eyes",
    "Gold Monocle", "Gold Skin", "Gold Tophat", "Glitch Skin",
    "Gold Earring", "Hacker Eyes", "Hacker Skin", "Cone Hat", "Headband",
    "Head Goggles", "Plunger Hat", "BucketHat", "chef hat", "BlueSunhat",
    "GreenSunHat", "Ice Eye", "Leaf Blower", "Face Leaf", "LifeForm Skin",
    "Magma Skin", "Mod Menu Advanced", "Nose Ring", "Party Hat", "Shovel",
    "Pool Noodle", "Parasite Skin", "Pumpkin Head", "Rubber Duck Float",
    "Red Eyes", "Rake Holdable", "Rovar Skin", "Fez", "Reindeer Antlers",
    "Rudolph Nose", "Russian Hat", "Sus Chef Hat", "Scarf", "Slime Eye",
    "Snow Globe", "Space Skin", "Sus Plunger", "Sus Sun Hat", "S tung bat",
    "Stung head", "Tye-Dye skin", "Tiger Skin", "Top Hat", "Toxic Skin",
    "Toilet Paper Hat", "Train Whistle", "Tung Wings", "VIP SUIT",
    "Void Eyes", "Witch Hat", "White Eyes", "Witness Skin", "Wretched Skin",
    "Lumberjack Axe", "Hand Bell", "Santa Hat", "Christmas Lights",
    "Christmas Sweater",
]

# Mystery drop delivery window. Staff still deliver in-game manually, but the
# order card and `.creator orders` show the due time and flag overdue orders.
COSMETIC_DELIVERY_SECONDS = 12 * 60 * 60
# Every staff-delivered reward (drops, gifts, gold, voucher activation) is
# promised within this window; orders show the due time and flag overdue ones.
DELIVERY_SECONDS = COSMETIC_DELIVERY_SECONDS
DELIVERY_ITEMS = {"wheel", "gift", "gold", "doublecredit"}
# Mystery-box items announce ONLY in the channel the purchase was made in
# (the creator commands channel) — never in wiggle-vids / the showcase channel.
MYSTERY_ITEMS = {"wheel", "gift", "reroll"}

TIERS = [
    {"id": "creator", "name": "Creator", "videos": 0, "multiplier": 1.0,
     "perk": "Creator commands, credits, shop, leaderboard."},
    {"id": "plus", "name": "Creator Plus", "videos": 10, "multiplier": 1.25,
     "perk": "1.25x credits and priority review."},
    {"id": "partner", "name": "Creator Partner", "videos": 25, "multiplier": 1.5,
     "perk": "1.5x credits, custom title eligibility, event collabs."},
]

# Weekly missions. Bonus credits are awarded once per user per week.
MISSIONS = [
    {"videos": 1, "bonus": 25, "label": "Post 1 approved video"},
    {"videos": 3, "bonus": 100, "label": "Post 3 approved videos"},
    {"videos": 5, "bonus": 200, "label": "Post 5 approved videos"},
]

BASE_CREDITS = 50
LONG_VIDEO_SECONDS = 300
LONG_VIDEO_BONUS = 10

# Monthly in-game gold paid to every Content Creator. Staff deliver it in-game;
# the bot only tracks who is owed what and pings the owner.
MONTHLY_GOLD = 500

DEFAULTS = {
    "role_id": 0,
    "owner_id": 0,
    "submissions_channel": 0,
    "review_channel": 0,
    "approved_channel": 0,
    "command_channel": 0,
    "min_seconds": 10,
    "min_seconds_custom": False,
    "auto_approve": True,
    "require_linked_channel": True,
    "base_credits": BASE_CREDITS,
    "allowance_enabled": True,
    "allowance_gold": MONTHLY_GOLD,
}

VIDEO_HOSTS = {
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "tiktok": ("tiktok.com",),
    "twitch": ("twitch.tv",),
    "streamable": ("streamable.com",),
    "x": ("x.com", "twitter.com"),
    "medal": ("medal.tv",),
    "instagram": ("instagram.com",),
    "kick": ("kick.com",),
    "reddit": ("reddit.com", "redd.it"),
}
OEMBED = {
    "youtube": "https://www.youtube.com/oembed",
    "tiktok": "https://www.tiktok.com/oembed",
    "twitch": "https://twitch.tv/oembed",
    "streamable": "https://api.streamable.com/oembed.json",
    "x": "https://publish.twitter.com/oembed",
    "reddit": "https://www.reddit.com/oembed",
}

URL_RE = re.compile(r"https?://[^\s<>()\[\]{}\"']+")


# ---------- persistence ----------

def _path():
    global DATA_FILE
    if DATA_FILE is None:
        DATA_FILE = (bm.DATA_DIR if bm is not None else _fallback_dir()) / "creator.json"
    return DATA_FILE


def _fallback_dir():
    from pathlib import Path
    return Path(os.getenv("DATA_DIR", "") or Path(__file__).parent)


_STORE = None


def _store():
    """Return the shared store for creator data (falls back to plain file)."""
    global _STORE
    if _STORE is None or str(_STORE.path) != str(_path()):
        try:
            import shared_store
            _STORE = shared_store.SharedStore(_path())
        except ImportError:
            _STORE = None
    return _STORE


def load() -> dict:
    """Load the latest saved data from the server / shared store."""
    global DATA
    store = _store()
    if store is not None:
        DATA = store.load({"guilds": {}})
    else:
        p = _path()
        try:
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    DATA = raw
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[creator] load failed: {type(exc).__name__}: {exc}")
    DATA.setdefault("guilds", {})
    return DATA


def save() -> bool:
    """Persist to the server and shared store. False means nothing was saved."""
    store = _store()
    if store is not None:
        ok = store.save(DATA)
        if not ok:
            print(f"[creator] save failed: {store.status()['error']}")
        return ok
    try:
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(DATA, indent=2), encoding="utf-8")
        tmp.replace(p)
        return True
    except (OSError, TypeError, ValueError) as exc:
        print(f"[creator] save failed: {type(exc).__name__}: {exc}")
        return False


def refresh() -> None:
    """Pick up saves made by another bot instance sharing the same store."""
    global DATA
    store = _store()
    if store is None or not store.has_changed():
        return
    fresh = store.load({})
    if isinstance(fresh, dict) and fresh:
        DATA = fresh
        DATA.setdefault("guilds", {})


def persistence_status() -> dict:
    """Expose save state so staff can see whether changes really persisted."""
    store = _store()
    return store.status() if store is not None else {"error": "shared_store unavailable"}


async def _save_failed(ctx) -> None:
    """Tell staff a save did not persist, with the reason (never silent)."""
    err = persistence_status().get("error", "unknown error")
    await ctx.reply(f"⚠️ That change could not be saved and was not applied: {err}\n"
                    "Please try again.", mention_author=False)


def gdata(guild_id) -> dict:
    refresh()  # pick up changes saved by other instances / panel users
    gid = str(guild_id)
    if not DATA.get("guilds"):
        load()
    g = DATA["guilds"].setdefault(gid, {})
    g.setdefault("settings", dict(DEFAULTS))
    g.setdefault("creators", {})
    g.setdefault("submissions", {})
    g.setdefault("credits", {})
    g.setdefault("ledger", [])
    g.setdefault("redemptions", {})
    g.setdefault("missions", {})
    g.setdefault("allowances", {})
    g.setdefault("allowance_history", [])
    g.setdefault("withdrawals", {})
    g.setdefault("by_withdraw_message", {})
    g.setdefault("pending_withdrawals", {})
    g.setdefault("double_credit", {})
    g.setdefault("double_window", {})
    for k, v in DEFAULTS.items():
        g["settings"].setdefault(k, v)
    # Older saves were created when the default minimum was 60s, then 15s. Skits and
    # shorts are the norm here, so move an untouched old default to the current one.
    if not g["settings"].get("min_seconds_custom") and g["settings"].get("min_seconds") in (60, 15):
        g["settings"]["min_seconds"] = DEFAULTS["min_seconds"]
    return g


def new_id(prefix="VC-") -> str:
    return prefix + uuid.uuid4().hex[:6].upper()


def now_ts() -> float:
    return time.time()


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def week_key(ts: float | None = None) -> str:
    d = datetime.fromtimestamp(ts or now_ts(), tz=timezone.utc)
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"


# ---------- links ----------

def extract_url(text: str) -> str | None:
    m = URL_RE.search(text or "")
    if not m:
        return None
    return m.group(0).rstrip(".,;:!?)>]")


def platform_for(url: str) -> str | None:
    try:
        host = urlparse(url).netloc.lower().split("@")[-1].split(":")[0]
    except ValueError:
        return None
    host = host[4:] if host.startswith("www.") else host
    for name, domains in VIDEO_HOSTS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return name
    return None


def youtube_id(url: str) -> str | None:
    try:
        p = urlparse(url)
    except ValueError:
        return None
    host = p.netloc.lower()
    if host.endswith("youtu.be"):
        return p.path.strip("/").split("/")[0] or None
    if "youtube" in host:
        if p.path.startswith("/shorts/") or p.path.startswith("/live/") or p.path.startswith("/embed/"):
            parts = [x for x in p.path.split("/") if x]
            return parts[1] if len(parts) > 1 else None
        q = dict(parse_qsl(p.query))
        return q.get("v") or None
    return None


def normalize_url(url: str) -> str:
    """Canonical form for duplicate detection and stable storage."""
    platform = platform_for(url)
    if platform == "youtube":
        vid = youtube_id(url)
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
    try:
        p = urlparse(url)
    except ValueError:
        return url
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path.rstrip("/") or "/"
    keep = ("v", "id")
    query = [(k, v) for k, v in parse_qsl(p.query) if k in keep]
    return urlunparse((p.scheme or "https", host, path, "", urlencode(query), ""))


def is_short(url: str) -> bool:
    """Short-form vertical video (counts at a lower weight)."""
    low = (url or "").lower()
    return any(x in low for x in ("/shorts/", "tiktok.com", "/reel/", "clips.twitch.tv"))


# ---------- checks ----------

async def _get_json(session, url: str):
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT)) as r:
            if r.status != 200:
                return None
            ctype = (r.headers.get("content-type") or "").lower()
            if "json" not in ctype and "javascript" not in ctype:
                return None
            return await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError):
        return None


def parse_iso_duration(value: str | None) -> int | None:
    if not value:
        return None
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value)
    if not m:
        return None
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


def _names_match(a: str, b: str) -> bool:
    def norm(v):
        v = re.sub(r"[^a-z0-9]+", " ", (v or "").lower()).strip()
        return v
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = set(na.split()), set(nb.split())
    # "Mock Creator" (display name) vs "mockcreator" (@handle) is the same channel.
    if na.replace(" ", "") == nb.replace(" ", ""):
        return True
    return len(ta & tb) >= 2 or (len(ta) == 1 and ta <= tb) or (len(tb) == 1 and tb <= ta)


def channel_handle(url: str) -> str:
    """@handle / channel slug from a profile URL."""
    try:
        p = urlparse(url)
    except ValueError:
        return ""
    parts = [x for x in p.path.split("/") if x]
    if not parts:
        return ""
    return parts[0].lstrip("@").lower()


# ---------- channel linking (kept simple on purpose) ----------
# Creators link ONCE PER PLATFORM, in whatever form is easiest:
#   .creator link @YourHandle youtube        (bare handle + platform word)
#   .creator link youtube.com/@YourHandle    (no https:// needed)
#   .creator link https://www.youtube.com/@YourHandle
#   .creator link https://www.tiktok.com/@you
# Pasted a *video* link by mistake? We try to find its channel via oEmbed.

LINKABLE_PLATFORMS = ("youtube", "tiktok", "twitch", "kick", "instagram", "x", "reddit")

_PLATFORM_ALIASES = {
    "yt": "youtube", "youtube": "youtube",
    "tiktok": "tiktok", "tik tok": "tiktok",
    "twitch": "twitch",
    "kick": "kick",
    "insta": "instagram", "instagram": "instagram",
    "twitter": "x", "x": "x",
    "reddit": "reddit",
}

_RESERVED_FIRST_SEGMENTS = {
    "videos", "video", "clips", "clip", "p", "reel", "reels", "explore",
    "watch", "shorts", "live", "embed", "status", "home", "search",
    "comments", "gallery", "photo", "photos",
}


def canonical_platform(raw: str = "") -> str:
    return _PLATFORM_ALIASES.get((raw or "").strip().lower(), "")


def _link_error(message: str, **extra) -> dict:
    out = {"ok": False, "error": message, "platform": "", "url": "", "handle": ""}
    out.update(extra)
    return out


def _is_video_url(platform: str, url: str) -> bool:
    try:
        parts = [x for x in urlparse(url).path.split("/") if x]
    except ValueError:
        return False
    low = [p.lower() for p in parts]
    if platform == "youtube":
        # /@handle, /channel/UC.., /user/.., /c/.. are channels, everything
        # else with a video id (watch?v=, youtu.be/.., /shorts/..) is a video.
        if low and low[0].startswith("@"):
            return False
        if low and low[0] in ("channel", "user", "c"):
            return False
        return bool(youtube_id(url))
    if platform == "tiktok":
        return "video" in low or "photo" in low
    if platform == "twitch":
        return bool(low) and low[0] in ("videos", "clip", "clips")
    if platform == "kick":
        return bool(low) and low[0] in ("videos", "clips", "clip")
    if platform == "instagram":
        return bool(low) and low[0] in ("p", "reel", "reels")
    if platform == "x":
        return len(low) >= 3 and low[1] == "status"
    if platform == "reddit":
        return "comments" in low
    return False


def _canonical_channel(platform: str, url: str) -> dict | None:
    """Canonical channel URL for a link we already know is a channel page."""
    try:
        p = urlparse(url)
    except ValueError:
        return None
    parts = [x for x in p.path.split("/") if x]
    if not parts:
        return None
    first = parts[0]
    if platform == "youtube":
        if first.startswith("@") and len(first) > 1:
            handle = first[1:]
            return {"platform": platform, "handle": handle,
                    "url": f"https://www.youtube.com/@{handle}"}
        if first.lower() == "channel" and len(parts) > 1:
            return {"platform": platform, "handle": parts[1],
                    "url": f"https://www.youtube.com/channel/{parts[1]}"}
        if first.lower() in ("user", "c") and len(parts) > 1:
            return {"platform": platform, "handle": parts[1],
                    "url": f"https://www.youtube.com/{first.lower()}/{parts[1]}"}
        return None
    if platform == "tiktok":
        handle = first.lstrip("@")
        if handle and first.lower() not in _RESERVED_FIRST_SEGMENTS:
            return {"platform": platform, "handle": handle,
                    "url": f"https://www.tiktok.com/@{handle}"}
        return None
    if platform == "reddit":
        if first.lower() in ("user", "u") and len(parts) > 1:
            return {"platform": platform, "handle": parts[1],
                    "url": f"https://www.reddit.com/user/{parts[1]}"}
        return None
    # twitch / kick / instagram / x: the profile is just /<name>
    name = first.lstrip("@")
    host = {"twitch": "twitch.tv", "kick": "kick.com",
            "instagram": "instagram.com", "x": "x.com"}.get(platform, "")
    if host and name and name.lower() not in _RESERVED_FIRST_SEGMENTS:
        return {"platform": platform, "handle": name, "url": f"https://{host}/{name}"}
    return None


def normalize_channel_url(raw: str, platform_hint: str = "") -> dict:
    """Turn whatever a creator typed into a canonical channel link.

    Returns {"ok", "platform", "url", "handle"} or {"ok": False, "error", ...}.
    A pasted VIDEO link returns error="video_link" so the caller can try to
    resolve the owning channel instead of storing the video as the channel.
    """
    text = (raw or "").strip().strip("<>[]")
    if not text:
        return _link_error("Nothing to link — send your channel, e.g. "
                           "`.creator link @YourHandle youtube`.")
    tokens = text.split()
    hint = canonical_platform(platform_hint)
    # ".creator link @name youtube" / ".creator link youtube @name"
    if tokens:
        first_p = canonical_platform(tokens[0].rstrip(":,"))
        last_p = canonical_platform(tokens[-1].rstrip(":,"))
        if len(tokens) > 1 and last_p and not tokens[-1].startswith("@"):
            hint = hint or last_p
            tokens = tokens[:-1]
        elif len(tokens) > 1 and first_p:
            hint = hint or first_p
            tokens = tokens[1:]
    candidate = " ".join(tokens).strip().strip("<>[]")
    if not candidate:
        return _link_error("Nothing to link — send your channel, e.g. "
                           "`.creator link @YourHandle youtube`.")

    looks_like_url = "://" in candidate or any(
        d in candidate.lower() for doms in VIDEO_HOSTS.values() for d in doms)
    if looks_like_url:
        url = candidate if "://" in candidate else f"https://{candidate.lstrip('/')}"
        url = url.split()[0].rstrip(".,;:!?)>]")
        platform = platform_for(url) or hint
        if not platform:
            return _link_error("That doesn't look like a supported channel link. "
                               "Try your channel page link, e.g. "
                               "`https://youtube.com/@YourHandle` or "
                               "`https://tiktok.com/@you`.")
        if platform not in LINKABLE_PLATFORMS:
            return _link_error(f"{platform_label(platform)} doesn't have channel pages "
                               "to link — link the channel where you post instead "
                               "(YouTube, TikTok, Twitch, Kick, Instagram, X or Reddit).")
        if _is_video_url(platform, url):
            return _link_error("video", platform=platform, url=url, is_video=True)
        canon = _canonical_channel(platform, url)
        if canon is None:
            return _link_error("That looks like a page on the site, not a channel. "
                               "Open your channel/profile page, copy that link, and try again "
                               "— or use `@handle` + platform, e.g. "
                               "`.creator link @YourHandle youtube`.")
        return {"ok": True, "error": "", **canon}

    # Bare handle: "@name", "name youtube" already handled, "youtube.com/@x"
    # without scheme is caught above by the domain check.
    handle = candidate.lstrip("@").strip().strip("/")
    if not hint:
        return _link_error("Which platform is that handle on? Add it at the end, e.g. "
                           "`.creator link @YourHandle youtube` or "
                           "`.creator link @you tiktok` (also: twitch, kick, "
                           "instagram, x, reddit).")
    if hint not in LINKABLE_PLATFORMS:
        return _link_error(f"You can't link a {platform_label(hint)} channel — link where "
                           "you post videos (YouTube, TikTok, Twitch, Kick, Instagram, X, Reddit).")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", handle or ""):
        return _link_error("That handle doesn't look right. Paste your channel page link, "
                           "or just the `@handle` — e.g. `.creator link @YourHandle youtube`.")
    if hint in ("youtube", "tiktok"):
        url = (f"https://www.youtube.com/@{handle}" if hint == "youtube"
               else f"https://www.tiktok.com/@{handle}")
    elif hint == "reddit":
        url = f"https://www.reddit.com/user/{handle}"
    else:
        host = {"twitch": "twitch.tv", "kick": "kick.com",
                "instagram": "instagram.com", "x": "x.com"}[hint]
        url = f"https://{host}/{handle}"
    return {"ok": True, "error": "", "platform": hint, "url": url, "handle": handle}


async def resolve_channel_input(raw: str, platform_hint: str = "", session=None) -> dict:
    """normalize_channel_url + rescue pasted video links via oEmbed author_url."""
    norm = normalize_channel_url(raw, platform_hint)
    if norm.get("ok") or not norm.get("is_video"):
        return norm
    url = norm.get("url") or ""
    platform = norm.get("platform") or ""
    endpoint = OEMBED.get(platform)
    if not endpoint:
        return norm
    own = session is None
    if own:
        session = aiohttp.ClientSession()
    try:
        data = await _get_json(session, f"{endpoint}?format=json&url={quote(url, safe='')}")
    finally:
        if own:
            await session.close()
    author_url = str((data or {}).get("author_url") or "") if isinstance(data, dict) else ""
    if author_url:
        resolved = normalize_channel_url(author_url, platform)
        if resolved.get("ok"):
            resolved["resolved_from_video"] = True
            return resolved
    return norm


def linked_channels(creator_doc: dict | None) -> dict:
    """{platform: {"url", "handle"}} — merges the new per-platform map with
    the legacy single `channel` field so old profiles keep working."""
    doc = creator_doc or {}
    out = {}
    raw_map = doc.get("channels")
    if isinstance(raw_map, dict):
        for plat, entry in raw_map.items():
            if isinstance(entry, dict) and entry.get("url"):
                out[str(plat)] = {"url": str(entry["url"]),
                                  "handle": str(entry.get("handle") or channel_handle(str(entry["url"])))}
            elif isinstance(entry, str) and entry:
                out[str(plat)] = {"url": entry, "handle": channel_handle(entry)}
    legacy = str(doc.get("channel") or "")
    if legacy:
        plat = canonical_platform(str(doc.get("platform") or "")) or platform_for(legacy) or ""
        if plat and plat not in out:
            handle = str(doc.get("channel_name") or "") or channel_handle(legacy)
            out[plat] = {"url": legacy, "handle": handle}
    return out


def link_channel(creator_doc: dict, normalized: dict) -> dict:
    """Store a normalized link (per-platform map + legacy fields). Returns entry."""
    channels = linked_channels(creator_doc)
    plat = normalized["platform"]
    entry = {"url": normalized["url"], "handle": normalized.get("handle", ""),
             "linked_at": iso_now()}
    channels[plat] = entry
    creator_doc["channels"] = channels
    creator_doc["channel"] = normalized["url"]
    creator_doc["platform"] = plat
    creator_doc["channel_name"] = normalized.get("handle", "")
    creator_doc["linked_at"] = iso_now()
    creator_doc["source"] = "discord"
    return entry


def unlink_channel(creator_doc: dict, platform: str = "") -> bool:
    """Remove one platform's link (or all when platform is blank)."""
    channels = linked_channels(creator_doc)
    if not channels:
        return False
    plat = canonical_platform(platform)
    if plat:
        if plat not in channels:
            return False
        channels.pop(plat, None)
    else:
        channels = {}
    creator_doc["channels"] = channels
    if channels:
        last = next(reversed(channels))
        entry = channels[last]
        creator_doc["channel"] = entry["url"]
        creator_doc["channel_name"] = entry.get("handle", "")
        creator_doc["platform"] = last
    else:
        creator_doc["channel"] = ""
        creator_doc["channel_name"] = ""
        creator_doc["platform"] = ""
    return True


def channel_match(video: dict, creator: dict | None) -> bool | None:
    """Compare the video's channel with the creator's linked profile(s).

    The entry for the video's own platform decides first (exact @handle when
    the site gave us an author_url); display-name matching is the fallback,
    which also covers legacy profiles that only have `channel_name`.
    """
    creator = creator or {}
    channels = linked_channels(creator)
    linked_name = str(creator.get("channel_name") or "")
    author = str(video.get("author") or "")
    author_url = str(video.get("author_url") or "")
    platform = str(video.get("platform") or "")

    ordered_urls = []
    if platform in channels:
        ordered_urls.append(channels[platform]["url"])
    legacy_url = str(creator.get("channel") or "")
    if legacy_url and legacy_url not in ordered_urls:
        ordered_urls.append(legacy_url)
    for entry in channels.values():
        if entry["url"] not in ordered_urls:
            ordered_urls.append(entry["url"])

    if author_url:
        for url in ordered_urls:
            if platform_for(url) == platform:
                a, b = channel_handle(author_url), channel_handle(url)
                if a and b:
                    return a == b
    if author:
        for url in ordered_urls:
            if platform_for(url) == platform and _names_match(author, channel_handle(url)):
                return True
        if linked_name and _names_match(author, linked_name):
            return True
        # Legacy behaviour: a same-platform link whose name/handle clearly
        # differs is a mismatch; a link on another platform alone is not
        # proof either way unless a name was stored.
        if platform in channels or linked_name:
            return False
        return None
    return None


async def inspect_video(url: str, creator: dict | None, settings: dict,
                        session=None) -> dict:
    """Return what we could verify. verdict is 'approve' or 'review'."""
    own_session = session is None
    platform = platform_for(url)
    result = {
        "platform": platform or "other",
        "url": normalize_url(url),
        "original_url": url,
        "title": "",
        "author": "",
        "thumbnail": "",
        "duration_s": None,
        "views": None,
        "public": None,
        "channel_match": None,
        "verified": False,
        "reasons": [],
        "warnings": [],
        "verdict": "review",
    }
    if platform is None:
        result["reasons"].append("Not a supported video platform — staff check needed.")
        return result
    if platform == "medal" or platform == "kick" or platform == "instagram":
        result["warnings"].append(f"{platform} has no public metadata check — staff check needed.")
        result["reasons"].append("Platform cannot be auto-verified.")
        return result
    if session is None:
        session = aiohttp.ClientSession()
    try:
        endpoint = OEMBED.get(platform)
        if endpoint:
            data = await _get_json(session, f"{endpoint}?format=json&url={quote(url, safe='')}")
            if isinstance(data, dict) and (data.get("title") or data.get("author_name")):
                result["verified"] = True
                result["title"] = str(data.get("title") or "")[:200]
                result["author"] = str(data.get("author_name") or "")[:120]
                result["author_url"] = str(data.get("author_url") or "")[:400]
                result["thumbnail"] = str(data.get("thumbnail_url") or "")
            else:
                result["reasons"].append("Video link did not resolve — it may be private, deleted, or a bad link.")
        else:
            result["reasons"].append("No public metadata for this platform.")

        if platform == "youtube":
            await _youtube_enrich(session, result, url)

        if result["verified"]:
            if platform == "youtube" and result.get("channel_title_raw"):
                result["author"] = str(result["channel_title_raw"])
            result["channel_match"] = channel_match(result, creator)
            if result["channel_match"] is None and settings.get("require_linked_channel", True):
                result["reasons"].append(
                    "Creator has not linked their channel yet — link it in one line, e.g. "
                    "`.creator link @YourHandle youtube` (see `.creator tutorial`).")

        if result["duration_s"] is not None:
            limit = int(settings.get("min_seconds", 10))
            if result["duration_s"] < limit:
                result["reasons"].append(
                    f"Video is only {result['duration_s']}s — under the {limit}s minimum, staff check needed.")
        if result["public"] is False:
            result["reasons"].append("Video is not public — staff check needed.")
        if result["channel_match"] is False:
            result["reasons"].append("Video channel does not match the creator's linked channel.")

        if result["verified"] and not result["reasons"]:
            result["verdict"] = "approve"
    finally:
        if own_session:
            await session.close()
    return result


async def _youtube_enrich(session, result: dict, url: str) -> None:
    key = os.getenv("YOUTUBE_API_KEY", "").strip()
    vid = youtube_id(url)
    if not key or not vid:
        return
    api = ("https://www.googleapis.com/youtube/v3/videos?part=snippet,contentDetails,"
           f"statistics,status&id={vid}&key={key}")
    data = await _get_json(session, api)
    items = (data or {}).get("items") or []
    if not items:
        result["reasons"].append("YouTube API could not find the video.")
        return
    item = items[0]
    snippet = item.get("snippet") or {}
    details = item.get("contentDetails") or {}
    stats = item.get("statistics") or {}
    status = item.get("status") or {}
    result["title"] = str(snippet.get("title") or result["title"])[:200]
    result["author"] = str(snippet.get("channelTitle") or result["author"])[:120]
    result["channel_title_raw"] = str(snippet.get("channelTitle") or "")
    result["duration_s"] = parse_iso_duration(details.get("duration"))
    try:
        result["views"] = int(stats.get("viewCount") or 0)
    except (TypeError, ValueError):
        result["views"] = None
    privacy = str(status.get("privacyStatus") or "").lower()
    if privacy:
        result["public"] = privacy == "public"
    result["verified"] = True


# ---------- credits / tiers ----------

def tier_for(approved_count: int) -> dict:
    tier = TIERS[0]
    for t in TIERS:
        if approved_count >= t["videos"]:
            tier = t
    return tier


def next_tier(approved_count: int) -> dict | None:
    for t in TIERS:
        if approved_count < t["videos"]:
            return t
    return None


def month_key(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or now_ts(), tz=timezone.utc).strftime("%Y-%m")


def approved_count(g: dict, user_id, month: str | None = None) -> int:
    n = 0
    for s in g["submissions"].values():
        if str(s.get("user_id")) != str(user_id) or s.get("status") != "approved":
            continue
        if month and month_key(float(s.get("decided_at") or 0)) != month:
            continue
        n += 1
    return n


def credits(g: dict, user_id) -> int:
    try:
        return int(g["credits"].get(str(user_id), 0))
    except (TypeError, ValueError):
        return 0


def add_credits(g: dict, user_id, amount: int, reason: str, by=None) -> int:
    uid = str(user_id)
    g["credits"][uid] = max(0, credits(g, uid) + int(amount))
    g["ledger"].insert(0, {
        "t": iso_now(), "user": uid, "amount": int(amount),
        "reason": reason[:200], "by": str(by or ""),
    })
    del g["ledger"][500:]
    return g["credits"][uid]


# ---------- monthly gold allowance ----------

def allowance_gold(g: dict) -> int:
    try:
        return max(0, int(g["settings"].get("allowance_gold", MONTHLY_GOLD)))
    except (TypeError, ValueError):
        return MONTHLY_GOLD


def allowance_recipients(guild, g: dict) -> list[int]:
    """Current CC-role holders; fall back to known creators if the cache is empty."""
    role = creator_role(guild, g)
    if role is not None:
        members = [m for m in (getattr(role, "members", []) or [])
                   if not getattr(m, "bot", False)]
        if members:
            return sorted({int(m.id) for m in members})
    ids: set[int] = set()
    for uid in g.get("creators", {}):
        if str(uid).isdigit():
            ids.add(int(uid))
    for uid in g.get("credits", {}):
        if str(uid).isdigit():
            ids.add(int(uid))
    for sub in g.get("submissions", {}).values():
        uid = str(sub.get("user_id") or "")
        if uid.isdigit():
            ids.add(int(uid))
    if guild is not None:
        # Don't carry a debt for someone who has left the server.
        ids = {uid for uid in ids if guild.get_member(uid) is not None}
    return sorted(ids)


def queue_allowances(guild, g: dict, month: str | None = None) -> list[dict]:
    """Create this month's allowance records once. Safe to call repeatedly."""
    month = month or month_key()
    if not g["settings"].get("allowance_enabled", True):
        return []
    gold = allowance_gold(g)
    new: list[dict] = []
    for uid in allowance_recipients(guild, g):
        rec = g["allowances"].get(str(uid)) or {}
        if rec.get("month") == month and rec.get("status") in ("pending", "paid"):
            continue
        if rec and rec.get("month") != month and rec.get("status") == "pending":
            # Keep an unpaid older month visible in history instead of erasing it.
            history = g.setdefault("allowance_history", [])
            history.insert(0, dict(rec))
            del history[200:]
        rec = {
            "user_id": str(uid), "month": month, "gold": gold,
            "status": "pending", "created_at": iso_now(),
        }
        g["allowances"][str(uid)] = rec
        new.append(rec)
    if new:
        save()
    return new


def allowance_month(g: dict, month: str | None = None) -> list[dict]:
    month = month or month_key()
    return [r for r in g["allowances"].values() if r.get("month") == month]


def mark_allowance_paid(g: dict, user_id, by=None, month: str | None = None) -> bool:
    month = month or month_key()
    rec = g["allowances"].get(str(user_id)) or {}
    if rec.get("month") != month or rec.get("status") == "paid":
        return False
    rec["status"] = "paid"
    rec["paid_at"] = iso_now()
    rec["paid_by"] = str(by or "")
    save()
    return True


def mark_all_allowances_paid(g: dict, by=None, month: str | None = None) -> int:
    month = month or month_key()
    changed = 0
    for rec in allowance_month(g, month):
        if rec.get("status") == "paid":
            continue
        rec["status"] = "paid"
        rec["paid_at"] = iso_now()
        rec["paid_by"] = str(by or "")
        changed += 1
    if changed:
        save()
    return changed


def _missions_for(g: dict, user_id, decided_ts: float, commit: bool) -> tuple[int, list[str]]:
    """Preview (commit=False) or apply (commit=True) this video's weekly missions."""
    wk = week_key(decided_ts)
    uid = str(user_id)
    if commit:
        wk_map = g["missions"].setdefault(wk, {})
        state = wk_map.setdefault(uid, {"count": 0, "awarded": []})
    else:
        state = (g["missions"].get(wk) or {}).get(uid, {"count": 0, "awarded": []})
    upcoming = int(state.get("count") or 0) + 1
    awarded = list(state.get("awarded") or [])
    newly = [m for m in MISSIONS if upcoming >= m["videos"] and m["videos"] not in awarded]
    if commit:
        state["count"] = upcoming
        state["awarded"] = awarded + [m["videos"] for m in newly]
        # Keep only the last 12 weeks of mission state.
        for old in sorted(g["missions"])[:-12]:
            if old != wk:
                g["missions"].pop(old, None)
    return sum(m["bonus"] for m in newly), [m["label"] for m in newly]


def mission_bonus(g: dict, user_id, decided_ts: float) -> tuple[int, list[str]]:
    return _missions_for(g, user_id, decided_ts, commit=True)


def credits_for(g: dict, user_id, duration_s: int | None, decided_ts=None,
                commit: bool = False) -> dict:
    settings = g["settings"]
    base = int(settings.get("base_credits", BASE_CREDITS))
    bonus = 0
    notes = [f"Base {base}"]
    if duration_s and duration_s >= LONG_VIDEO_SECONDS:
        bonus += LONG_VIDEO_BONUS
        notes.append(f"+{LONG_VIDEO_BONUS} long video")
    tier = tier_for(approved_count(g, user_id))
    subtotal = int((base + bonus) * float(tier["multiplier"]) + 0.5)
    if tier["multiplier"] > 1:
        notes.append(f"x{tier['multiplier']} {tier['name']}")
    mb, labels = _missions_for(g, user_id, decided_ts or now_ts(), commit=commit)
    for label in labels:
        notes.append(f"+{next(m['bonus'] for m in MISSIONS if m['label'] == label)} mission: {label}")
    total = subtotal + mb
    return {"total": total, "base": subtotal, "mission": mb, "tier": tier, "notes": notes}


# ---------- eligibility ----------

def duplicate_of(g: dict, url: str, user_id=None) -> str | None:
    target = normalize_url(url)
    for sid, s in g["submissions"].items():
        if s.get("status") == "rejected":
            continue
        if s.get("url") == target:
            return sid
    return None


# ---------- formatting ----------

def fmt_int(n) -> str:
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "0"


def platform_label(p: str | None) -> str:
    return {"youtube": "YouTube", "tiktok": "TikTok", "twitch": "Twitch",
            "streamable": "Streamable", "x": "X", "medal": "Medal",
            "instagram": "Instagram", "kick": "Kick", "reddit": "Reddit"}.get(
                (p or "").lower(), (p or "Other").title())


def progress_embed(guild, g: dict, member: discord.Member) -> discord.Embed:
    """Creator progress, laid out in clear sections instead of one dense block.

    Every value that used to be shown is still present — nothing is removed.
    """
    total = approved_count(g, member.id)
    month = approved_count(g, member.id, month_key())
    tier = tier_for(total)
    nxt = next_tier(total)
    uid = member.id
    creator = g["creators"].get(str(uid), {})
    divider = getattr(bm.ui, "DIVIDER", "━━━━━━━━━━━━━━")

    em = bm.ui.embed(
        f"🎬 Creator progress — {member.display_name}",
        f"Your creator journey at a glance.\n{divider}",
        "info",
        footer="Wigglesworth • creator rewards")

    # ---- Section 1: tier, credits, videos, next tier -----------------------
    em.add_field(name="Tier", value=f"**{tier['name']}** — {tier['perk']}", inline=False)
    em.add_field(name="Credits", value=f"**{fmt_int(credits(g, uid))}** credits",
                 inline=True)
    em.add_field(name="Videos", value=f"**{total}** all-time\n**{month}** this month",
                 inline=True)
    if nxt:
        remaining = max(0, nxt["videos"] - total)
        em.add_field(
            name="Next tier",
            value=f"**{nxt['name']}** at {nxt['videos']} videos — **{remaining}** to go",
            inline=False)

    window_now = double_window(g)
    if window_now:
        ends = int(window_now["ends_at"])
        em.add_field(
            name="🎉 Double credits event",
            value=f"**ACTIVE** — every approved video pays **double credits** "
                  f"until <t:{ends}:R> (<t:{ends}:F>)",
            inline=False)

    # ---- Section 2: linked channel(s) -------------------------------------
    channels = linked_channels(creator)
    if channels:
        clines = [f"✅ **{platform_label(p)}** — {e['url']}" for p, e in channels.items()]
        clines.append("Change one: `.creator link @handle youtube` · "
                      "Remove: `.creator unlink youtube` (or `.creator unlink` for all)")
        linked_value = "\n".join(clines)
    else:
        linked_value = (
            "❌ **Not linked yet** — videos can't auto-approve until you do.\n"
            "Link once per platform, e.g. `.creator link @YourHandle youtube` "
            "(a channel page link works too, `https://` optional).\n"
            "Full walkthrough: `.creator tutorial`")
    em.add_field(name="Linked channel", value=linked_value[:1024], inline=False)

    # ---- Section 3: monthly gold (its own section) ------------------------
    month_now = month_key()
    allowance = g.get("allowances", {}).get(str(uid)) or {}
    gold_lines = []
    if allowance.get("month") == month_now:
        state = "paid ✅" if allowance.get("status") == "paid" else "queued for the owner ⏳"
        gold_lines.append(f"**Allowance:** {fmt_int(allowance.get('gold'))} Gold — {state}")
    else:
        gold_lines.append(f"**Monthly allowance:** {fmt_int(allowance_gold(g))} Gold each month")
    gold_lines.append(f"**Gold available:** {fmt_int(pending_gold(g, uid))}")
    gold_lines.append(f"**Deducted:** {fmt_int(deducted_gold(g, uid))}")
    em.add_field(name="Monthly gold", value="\n".join(gold_lines)[:1024], inline=False)

    # ---- Section 4: weekly missions ---------------------------------------
    wk = week_key()
    state = g["missions"].get(wk, {}).get(str(uid), {})
    mlines = []
    for m in MISSIONS:
        done = "✅" if m["videos"] in state.get("awarded", []) else f"{min(state.get('count', 0), m['videos'])}/{m['videos']}"
        mlines.append(f"{done} — {m['label']} (+{m['bonus']} credits)")
    em.add_field(name="This week's missions", value="\n".join(mlines)[:1024], inline=False)
    return em


def tutorial_embed(member=None) -> discord.Embed:
    """Step-by-step creator guide. Staff can pin this with `.creator tutorialpanel`."""
    steps = (
        "**Step 1 — Link your channel (once per platform)**\n"
        "Easiest: `.creator link @YourHandle youtube` — swap the platform word for "
        "TikTok/Twitch/Kick/Instagram/X/Reddit, e.g. `.creator link @you tiktok`.\n"
        "Pasting your channel page link works too (`youtube.com/@you` is fine, "
        "`https://` optional). Linked a wrong one? `.creator unlink youtube`, then link again.\n\n"
        "**Step 2 — Post your video**\n"
        "Paste the video link in the submissions channel, **or** press "
        "**Submit video** in the creator command channel (or run "
        "`.creator submit <video link>` there). Keep it public — private/deleted "
        "links can't be checked and go to staff review.\n\n"
        "**Step 3 — Get paid in credits**\n"
        "Approved videos land instantly (✅) or after a staff look (🕵️). Then:\n"
        "• `.creator progress` — credits, tier, gold, this week's missions\n"
        "• `.creator shop` — rewards · `.creator buy <1-7>` to spend "
        "(`.creator buy gift @user` gifts a drop)\n"
        "• `.creator withdrawgold` — turn gold into in-game gold\n"
        "• `.creator leaderboard` — top creators this month\n\n"
        "**Something went wrong?**\n"
        "• *\"not linked\"* → do Step 1 for that platform.\n"
        "• *\"channel does not match\"* → link the exact channel that posted the video "
        "(`@handle` must match), then post it again.\n"
        "• *\"did not resolve\"* → the link is private/deleted or copied wrong — make it "
        "public, copy a fresh link, post again.\n"
        "• *\"already submitted\"* → that video already counted once.\n"
        "• *Medal/Kick/Instagram* always get a manual staff check.\n"
        "Still stuck? Open a ticket (`.ticket`) and ask staff."
    )
    if bm is not None and getattr(bm, "ui", None) is not None:
        em = bm.ui.embed("🎬 Creator tutorial — link, post, earn",
                         "Three steps and you're earning credits. You only link once per platform.",
                         "info", footer="Wigglesworth • creator rewards")
    else:  # bare import (tests/tools) — same content, plain embed shell
        em = discord.Embed(title="🎬 Creator tutorial — link, post, earn",
                           description="Three steps and you're earning credits. "
                                       "You only link once per platform.",
                           color=discord.Color.blurple())
    cut = steps.rfind("\n", 0, 1024)
    cut = cut if cut > 200 else 1024
    em.add_field(name="How it works", value=steps[:cut], inline=False)
    if len(steps) > cut:
        em.add_field(name="If something fails", value=steps[cut:cut + 1024], inline=False)
    return em


def panel_embed(guild=None, g: dict | None = None) -> discord.Embed:
    """Creator command channel panel — buttons cover the common jobs, no typing needed."""
    body = (
        "Everything creator-related happens in this channel, so chat stays clean.\n\n"
        "📖 **How it works** — the 3-step tutorial (link → post → earn)\n"
        "🔗 **Link channel** — paste your `@handle youtube` or channel link\n"
        "🎬 **Submit video** — paste a public video link and get credits\n"
        "📊 **My progress** — your credits, tier, gold and this week's missions\n"
        "🛍️ **Shop** — spend credits on rewards\n\n"
        "Prefer typing? `.creator progress`, `.creator link @handle youtube` and "
        "`.creator submit <link>` all work here too."
    )
    if bm is not None and getattr(bm, "ui", None) is not None:
        return bm.ui.embed("🎬 Creator commands", body, "info",
                           footer="Wigglesworth • creator rewards")
    return discord.Embed(title="🎬 Creator commands", description=body,
                         color=discord.Color.blurple())


def command_channel_id(g: dict | None) -> int:
    try:
        return int((g or {}).get("settings", {}).get("command_channel") or 0)
    except (TypeError, ValueError):
        return 0


def _author_is_staff(author) -> bool:
    try:
        return bool(author is not None and is_staff(author))
    except Exception:  # noqa: BLE001 - partial test doubles etc.
        return False


def needs_command_channel(ctx, g: dict | None) -> bool:
    """True when a non-staff creator used a creator command outside the command channel."""
    cid = command_channel_id(g)
    if not cid:
        return False
    if _author_is_staff(getattr(ctx, "author", None)):
        return False
    channel = getattr(ctx, "channel", None)
    if channel is not None and (getattr(channel, "id", None) == cid
                                or getattr(channel, "parent_id", None) == cid):
        return False
    return True


async def _creator_redirect(ctx, g: dict) -> None:
    cid = command_channel_id(g)
    text = (f"Creator commands live in <#{cid}> — please use them there so chat "
            "stays clean. The buttons there (link, submit, progress, shop) work too.")
    message = getattr(ctx, "message", None)
    if message is not None and hasattr(message, "reply"):
        await _reply_temp(message, text, seconds=25)
        try:
            await message.delete(delay=25)
        except TypeError:
            try:
                await message.delete()
            except (discord.Forbidden, discord.HTTPException):
                pass
        except (discord.Forbidden, discord.HTTPException):
            pass
    else:
        await ctx.reply(text, mention_author=False)


def _link_help_text(checks: dict, creator_doc: dict | None = None) -> str | None:
    """Actionable fix-it text for link-related review reasons (else None)."""
    reasons = " ".join(checks.get("reasons") or []).lower()
    author_url = str(checks.get("author_url") or "")
    match = checks.get("channel_match")
    if match is False:
        author = str(checks.get("author") or "that video")
        fix = (f"`.creator link <channel url>`" if not author_url
               else f"`.creator link {author_url}`")
        return (f"That video is from **{author}**, which doesn't match your linked channel. "
                f"Link the channel that posted it: {fix} — then post it again. "
                "Wrong link saved? `.creator unlink youtube` first. See `.creator tutorial`.")
    if match is None and ("not linked" in reasons or "has not linked" in reasons):
        if author_url:
            return (f"You haven't linked a channel yet. Link the one that posted this video: "
                    f"`.creator link {author_url}` (paste it as-is) — then post it again.")
        return ("You haven't linked a channel yet. Quickest fix: "
                "`.creator link @YourHandle youtube` (swap in your platform, e.g. `tiktok`). "
                "Full steps: `.creator tutorial`.")
    if "did not resolve" in reasons:
        return ("That link couldn't be opened — make sure the video is **public**, copy a fresh "
                "link from the video page, and post it again.")
    return None


def submission_embed(guild, sub: dict, review: bool = True) -> discord.Embed:
    status = str(sub.get("status") or "pending").replace("_", " ").title()
    color = "success" if sub.get("status") == "approved" else (
        "error" if sub.get("status") == "rejected" else "warning")
    em = bm.ui.embed(
        f"🎬 {sub.get('title') or 'Creator submission'}",
        f"[{platform_label(sub.get('platform'))} video]({sub.get('url')})",
        color,
        footer=f"Wigglesworth • creator rewards • {sub.get('id')}")
    em.add_field(name="Creator", value=f"<@{sub['user_id']}>", inline=True)
    em.add_field(name="Status", value=f"**{status}**", inline=True)
    em.add_field(name="Video ID", value=f"`{sub.get('id')}`", inline=True)
    if sub.get("author"):
        em.add_field(name="Found channel", value=str(sub["author"])[:100], inline=True)
    checks = sub.get("checks") or {}
    detail = []
    if checks.get("duration_s"):
        detail.append(f"Duration {checks['duration_s'] // 60}m {checks['duration_s'] % 60:02d}s")
    if checks.get("views") is not None:
        detail.append(f"{fmt_int(checks['views'])} views")
    if checks.get("channel_match") is True:
        detail.append("channel matches ✅")
    elif checks.get("channel_match") is False:
        detail.append("channel mismatch ⚠️")
    if checks.get("public") is True:
        detail.append("public ✅")
    elif checks.get("public") is False:
        detail.append("not public ⚠️")
    reasons = sub.get("reasons") or []
    if reasons:
        em.add_field(name="Needs a human look", value="\n".join(f"• {r}" for r in reasons)[:1024], inline=False)
    if detail:
        em.add_field(name="Automatic checks", value=" · ".join(detail)[:1024], inline=False)
    if sub.get("staff_note"):
        em.add_field(name="Staff note", value=str(sub["staff_note"])[:1024], inline=False)
    if sub.get("credits"):
        em.add_field(name="Credits awarded", value=fmt_int(sub["credits"]), inline=True)
    if sub.get("decided_by"):
        em.add_field(name="Reviewed by", value=f"<@{sub['decided_by']}>", inline=True)
    if sub.get("original_url") and sub.get("original_url") != sub.get("url"):
        em.add_field(name="Original link", value=sub["original_url"][:200], inline=False)
    return em


def showcase_content(sub: dict) -> str:
    """Plain message (no embed) so Discord shows the video player preview."""
    title = str(sub.get("title") or "Creator video").strip()[:200]
    url = str(sub.get("url") or sub.get("original_url") or "")
    credits = fmt_int(sub.get("credits"))
    return (f"✅ **{title}**\n"
            f"{url}\n"
            f"<@{sub['user_id']}> · **+{credits} credits** · `.creator progress`")


def approved_embed(guild, sub: dict) -> discord.Embed:
    em = submission_embed(guild, sub, review=False)
    em.title = f"✅ Approved — {sub.get('title') or 'Creator video'}"
    lines = [
        f"Creator: <@{sub['user_id']}>",
        f"Credits awarded: **{fmt_int(sub.get('credits'))}**",
        f"Reviewed by: <@{sub.get('decided_by')}>",
        f"Date: {str(sub.get('decided_at_iso') or '')[:10]}",
    ]
    em.description = f"{em.description}\n\n" + "\n".join(lines)
    return em


# ---------- staff ----------

def is_staff(member: discord.Member) -> bool:
    if bm is not None and member.id in getattr(bm, "OWNER_IDS", set()):
        return True
    p = member.guild_permissions
    return bool(p.administrator or p.manage_guild or p.manage_messages)


def can_fulfill(member: discord.Member, guild=None, g: dict | None = None) -> bool:
    """Staff, bot owners, or the configured reward owner may deliver rewards."""
    if member is None:
        return False
    if is_staff(member):
        return True
    return int(getattr(member, "id", 0) or 0) in owner_ids(guild, g)


def staff_only():
    async def predicate(ctx):
        if ctx.guild is None:
            return False
        if is_staff(ctx.author):
            return True
        raise discord.CheckFailure("staff only")
    return predicate


def creator_role(guild: discord.Guild, g: dict) -> discord.Role | None:
    rid = int(g["settings"].get("role_id") or 0)
    if rid:
        role = guild.get_role(rid)
        if role:
            return role
    for name in ("Content Creator", "Content Creators", "Creator", "CC"):
        role = discord.utils.find(lambda r: r.name.lower() == name.lower(), guild.roles)
        if role:
            return role
    return None


def has_creator_role(member: discord.Member, g: dict) -> bool:
    role = creator_role(member.guild, g)
    if role is None:
        return True  # not configured yet: don't lock people out
    return role in member.roles


async def _channel(guild: discord.Guild, key: str) -> discord.TextChannel | None:
    g = gdata(guild.id)
    cid = int(g["settings"].get(key) or 0)
    ch = guild.get_channel(cid) if cid else None
    return ch if isinstance(ch, discord.TextChannel) else None


async def _submission_channel(guild, sub: dict):
    """Where the original post lives: a channel normally, a thread in forums."""
    cid = int(sub.get("submission_channel_id") or 0)
    if cid:
        ch = guild.get_channel(cid) or guild.get_thread(cid)
        if ch is None:
            # Forum posts archive after a while and drop out of the cache.
            fetch = getattr(guild, "fetch_channel", None)
            if fetch:
                try:
                    ch = await fetch(cid)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    ch = None
        if ch is not None:
            return ch
    return await _channel(guild, "submissions_channel")


async def _send(channel, embed=None, view=None, content=None):
    try:
        return await channel.send(content=content, embed=embed, view=view,
                                  allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"[creator] send failed: {type(exc).__name__}: {exc}")
        return None


def owner_ids(guild=None, g: dict | None = None) -> list[int]:
    """Reward owner: per-guild setting, then env, then bot owners, then server owner."""
    ids: set[int] = set()

    def _add(raw):
        for part in str(raw or "").replace(";", ",").split(","):
            part = part.strip()
            if part.isdigit():
                ids.add(int(part))

    if g is not None:
        _add(g["settings"].get("owner_id"))
    if not ids:
        _add(os.getenv("CREATOR_OWNER_ID", ""))
    if not ids:
        for raw in getattr(bm, "OWNER_IDS", set()) or ():
            _add(raw)
    if not ids and guild is not None and getattr(guild, "owner_id", None):
        ids.add(int(guild.owner_id))
    return sorted(ids)


async def _notify_owner(guild, content: str = "", embed=None, view=None,
                        channel_key: str = "review_channel"):
    """Ping the owner(s) where staff will see it; DM them if no channel is set."""
    g = gdata(guild.id)
    ids = owner_ids(guild, g)
    mentions = " ".join(f"<@{uid}>" for uid in ids)
    text = " ".join(part for part in (mentions, content) if part).strip()
    allowed = (discord.AllowedMentions(users=[discord.Object(id=uid) for uid in ids])
               if ids else discord.AllowedMentions.none())
    channel = await _channel(guild, channel_key) if channel_key else None
    if channel is not None:
        try:
            return await channel.send(content=text or None, embed=embed, view=view,
                                      allowed_mentions=allowed)
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"[creator] owner ping failed in #{getattr(channel, 'name', '?')}: "
                  f"{type(exc).__name__}: {exc}")
    for uid in ids:
        member = guild.get_member(uid) if guild is not None else None
        if member is None:
            continue
        try:
            sent = await member.send(content=content or "Creator reward needs you.",
                                     embed=embed, view=view)
            return sent
        except (discord.Forbidden, discord.HTTPException):
            continue
    return None


async def notify_allowances(guild, g: dict, records: list[dict]):
    """One owner message per batch of newly queued monthly allowances."""
    if not records:
        return None
    month = records[0].get("month") or month_key()
    month_label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    total = sum(int(r.get("gold") or 0) for r in records)
    lines = [f"<@{r['user_id']}> — **{fmt_int(r.get('gold'))} Gold**" for r in records[:20]]
    if len(records) > 20:
        lines.append(f"…and {len(records) - 20} more")
    em = bm.ui.embed(
        f"Monthly creator allowance — {month_label}",
        f"**{len(records)}** creator(s) · **{fmt_int(total)} Gold** total\n\n"
        + "\n".join(lines),
        "gold", footer="Wigglesworth • creator rewards • .creator allowance")
    content = ("Monthly creator gold is ready to deliver. "
               "Mark it with `.creator allowance paid @user` or `.creator allowance paid all`.")
    return await _notify_owner(guild, content, embed=em)


async def _allowance_tick(bot) -> None:
    for guild in bot.guilds:
        g = gdata(guild.id)
        new = queue_allowances(guild, g)
        if new:
            await notify_allowances(guild, g, new)


async def _allowance_loop() -> None:
    # Let the site sync and role cache settle before the first ping.
    await asyncio.sleep(90)
    while True:
        try:
            if _bot is not None and _bot.is_ready():
                await _allowance_tick(_bot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never let the monthly task die
            print(f"[creator] allowance check failed: {type(exc).__name__}: {exc}")
        await asyncio.sleep(6 * 60 * 60)


# ---------- gold withdrawals ----------

def withdrawals_for(g: dict, user_id, month: str | None = None) -> list[dict]:
    """A creator's withdrawal requests, newest first."""
    month = month or month_key()
    rows = [w for w in g.get("withdrawals", {}).values()
            if str(w.get("user_id")) == str(user_id) and w.get("month") == month]
    return sorted(rows, key=lambda w: w.get("requested_at") or "", reverse=True)


def latest_pending_withdrawal(g: dict, user_id) -> dict | None:
    for w in withdrawals_for(g, user_id):
        if w.get("status") == "pending":
            return w
    return None


def pending_gold(g: dict, user_id) -> int:
    """Gold still available this month after pending and accepted withdrawals."""
    uid = str(user_id)
    rec = g.get("allowances", {}).get(uid) or {}
    if rec.get("month") != month_key() or rec.get("status") == "paid":
        return 0
    total = max(0, int(rec.get("gold") or 0))
    reserved = sum(
        int(w.get("deducted_amount") or w.get("amount") or 0)
        if w.get("status") == "fulfilled" else int(w.get("amount") or 0)
        for w in g.get("withdrawals", {}).values()
        if str(w.get("user_id")) == uid
        and w.get("month") == month_key()
        and w.get("status") in ("pending", "fulfilled")
    )
    return max(0, total - reserved)


def deducted_gold(g: dict, user_id) -> int:
    """Gold already deducted in Discord for the amount received in-game."""
    uid = str(user_id)
    return sum(int(w.get("deducted_amount") or 0)
               for w in g.get("withdrawals", {}).values()
               if str(w.get("user_id")) == uid
               and w.get("month") == month_key()
               and w.get("status") == "fulfilled")


def find_withdrawal(g: dict, wid: str) -> dict | None:
    return g.get("withdrawals", {}).get((wid or "").strip().upper())


def find_withdrawal_for_message(g: dict, message) -> dict | None:
    mid = str(getattr(message, "id", "") or "")
    wid = (g.get("by_withdraw_message") or {}).get(mid)
    w = g.get("withdrawals", {}).get(wid or "")
    if w:
        return w
    if mid:
        for cand in g.get("withdrawals", {}).values():
            if str(cand.get("message_id") or "") == mid:
                return cand
    for e in (getattr(message, "embeds", None) or []):
        for text in (getattr(e, "description", "") or "",
                     getattr(getattr(e, "footer", None), "text", "") or ""):
            found = re.search(r"\bGW-[0-9A-F]{6}\b", str(text))
            if found:
                return g.get("withdrawals", {}).get(found.group(0))
    return None


def _withdraw_embed(w: dict, title: str, color: str = "gold") -> discord.Embed:
    return bm.ui.embed(
        title,
        f"Creator: <@{w.get('user_id')}>\nAmount: **{fmt_int(w.get('amount'))} Gold**\n"
        f"Request: `{w.get('id')}`\nStatus: **{w.get('status')}**\n\n"
        "Deliver the gold in-game, then press **Accept**. "
        "**Deny** returns it to the creator's balance. "
        "**Modify** changes the amount.",
        color, footer="Wigglesworth • creator rewards • .creator withdraw")


def _creator_withdraw_embed(w: dict) -> discord.Embed:
    return bm.ui.embed(
        "🪙 Your gold withdrawal request",
        f"Amount: **{fmt_int(w.get('amount'))} Gold**\n"
        f"Request: `{w.get('id')}`\nStatus: **{w.get('status')}**\n\n"
        "You can **Change amount** or **Cancel request** until the owner accepts. "
        "Once accepted, the amount is locked and deducted from your balance.",
        "gold", footer="Wigglesworth • creator rewards • .creator withdrawgold")


async def request_gold_withdrawal(guild, g: dict, member, amount) -> dict:
    """Reserve part of this month's gold and ping the owner for approval."""
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Amount must be a number."}
    if amount <= 0:
        return {"ok": False, "error": "Amount must be greater than 0."}
    uid = str(getattr(member, "id", "") or "")
    if not uid or not uid.isdigit():
        return {"ok": False, "error": "Could not identify the creator."}
    if not has_creator_role(member, g) and not can_fulfill(member, guild, g):
        return {"ok": False, "error": "Only Content Creators can withdraw gold."}
    available = pending_gold(g, uid)
    if available <= 0:
        return {"ok": False, "error":
                "No pending gold this month. Ask staff to queue allowances first."}
    if amount > available:
        return {"ok": False, "error":
                f"You only have **{fmt_int(available)} Gold** available to withdraw."}

    wid = new_id("GW-")
    w = {"id": wid, "user_id": uid, "amount": amount, "status": "pending",
         "month": month_key(), "requested_at": iso_now(),
         "owner_notified": False}
    g["withdrawals"][wid] = w
    save()

    mention = getattr(member, "mention", f"<@{uid}>")
    msg = await _notify_owner(
        guild,
        f"{mention} requested a gold withdrawal — {fmt_int(amount)} Gold. "
        f"Use `.creator withdraw accept {wid}` if buttons do not work.",
        embed=_withdraw_embed(w, "🪙 Gold withdrawal request"),
        view=GoldWithdrawalView())
    if msg is not None:
        w["message_id"] = msg.id
        w["owner_notified"] = True
        g.setdefault("by_withdraw_message", {})[str(msg.id)] = wid
    save()
    return {"ok": True, "wid": wid, "amount": amount,
            "owner_notified": bool(w["owner_notified"])}


async def _dm_creator(guild, uid, text: str) -> None:
    if guild is None:
        return
    member = guild.get_member(int(uid)) if str(uid).isdigit() else None
    if member is None:
        return
    try:
        await member.send(text)
    except (discord.Forbidden, discord.HTTPException, AttributeError):
        pass


async def fulfill_gold_withdrawal(guild, g: dict, w: dict | None, by=None) -> dict:
    if not w:
        return {"ok": False, "error": "Withdrawal not found."}
    if w.get("status") != "pending":
        return {"ok": False, "error": f"Already {w.get('status')}."}
    amount = int(w.get("amount") or 0)
    w["status"] = "fulfilled"
    w["deducted_amount"] = amount
    w["handled_by"] = str(getattr(by, "id", by) or "")
    w["handled_at"] = iso_now()
    rec = g.get("allowances", {}).get(str(w.get("user_id"))) or {}
    if rec:
        rec["deducted"] = deducted_gold(g, w.get("user_id"))
        rec["remaining"] = pending_gold(g, w.get("user_id"))
    save()
    remaining = pending_gold(g, w.get("user_id"))
    if remaining == 0:
        mark_allowance_paid(g, w.get("user_id"), by=w["handled_by"])
    await _dm_creator(guild, w.get("user_id"),
                      f"Your withdrawal was accepted. **{fmt_int(amount)} Gold** has been "
                      f"deducted from your Discord balance for the amount delivered in-game. "
                      f"Remaining this month: **{fmt_int(remaining)} Gold**. "
                      f"(Request `{w.get('id')}`)")
    return {"ok": True, "withdrawal": w}


async def cancel_gold_withdrawal(guild, g: dict, w: dict | None, by=None) -> dict:
    if not w:
        return {"ok": False, "error": "Withdrawal not found."}
    if w.get("status") != "pending":
        return {"ok": False, "error": f"Already {w.get('status')}."}
    w["status"] = "cancelled"
    w["handled_by"] = str(getattr(by, "id", by) or "")
    w["handled_at"] = iso_now()
    save()
    await _dm_creator(guild, w.get("user_id"),
                      f"Your gold withdrawal `{w.get('id')}` was cancelled. "
                      f"The gold is available to request again.")
    return {"ok": True, "withdrawal": w}


async def modify_gold_withdrawal(guild, g: dict, w: dict | None, amount, by=None) -> dict:
    if not w:
        return {"ok": False, "error": "Withdrawal not found."}
    if w.get("status") != "pending":
        return {"ok": False, "error": f"Already {w.get('status')}."}
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Amount must be a number."}
    if amount <= 0:
        return {"ok": False, "error": "Amount must be greater than 0."}
    other = sum(
        int(x.get("amount") or 0)
        for x in g.get("withdrawals", {}).values()
        if x is not w and str(x.get("user_id")) == str(w.get("user_id"))
        and x.get("month") == w.get("month")
        and x.get("status") in ("pending", "fulfilled")
    )
    rec = g.get("allowances", {}).get(str(w.get("user_id"))) or {}
    cap = max(0, int(rec.get("gold") or 0) - other)
    if amount > cap:
        return {"ok": False, "error": f"Maximum for this creator is **{fmt_int(cap)} Gold**."}
    w["amount"] = amount
    w["modified_by"] = str(getattr(by, "id", by) or "")
    w["modified_at"] = iso_now()
    save()
    await _dm_creator(guild, w.get("user_id"),
                      f"Your gold withdrawal `{w.get('id')}` was updated to "
                      f"**{fmt_int(amount)} Gold**.")
    return {"ok": True, "withdrawal": w}


class GoldWithdrawalView(discord.ui.View):
    """Owner controls on the withdrawal card posted to #creator-review."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _guard(self, interaction) -> tuple[dict | None, bool]:
        g = gdata(interaction.guild_id)
        if not can_fulfill(interaction.user, interaction.guild, g):
            await interaction.response.send_message(
                "Only staff or the reward owner can do that.", ephemeral=True)
            return g, False
        w = find_withdrawal_for_message(g, interaction.message)
        if not w:
            await interaction.response.send_message(
                "Withdrawal not found. Use `.creator withdraw list`.", ephemeral=True)
            return g, False
        if w.get("status") != "pending":
            await interaction.response.send_message(
                f"Already **{w.get('status')}**.", ephemeral=True)
            return g, False
        return g, True

    async def _close_card(self, interaction) -> None:
        try:
            await interaction.message.edit(view=None)
        except (discord.Forbidden, discord.HTTPException):
            pass

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success,
                       custom_id="creator:withdraw:accept")
    async def accept_btn(self, interaction: discord.Interaction, _):
        g, ok = await self._guard(interaction)
        if not ok:
            return
        await interaction.response.defer(ephemeral=True)
        w = find_withdrawal_for_message(g, interaction.message)
        res = await fulfill_gold_withdrawal(interaction.guild, g, w, interaction.user)
        if not res.get("ok"):
            await interaction.followup.send(res["error"], ephemeral=True)
            return
        await self._close_card(interaction)
        await interaction.followup.send(f"Accepted `{w['id']}` ✅", ephemeral=True)

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger,
                       custom_id="creator:withdraw:cancel")
    async def cancel_btn(self, interaction: discord.Interaction, _):
        g, ok = await self._guard(interaction)
        if not ok:
            return
        await interaction.response.defer(ephemeral=True)
        w = find_withdrawal_for_message(g, interaction.message)
        res = await cancel_gold_withdrawal(interaction.guild, g, w, interaction.user)
        if not res.get("ok"):
            await interaction.followup.send(res["error"], ephemeral=True)
            return
        await self._close_card(interaction)
        await interaction.followup.send(f"Cancelled `{w['id']}`", ephemeral=True)

    @discord.ui.button(label="Modify", style=discord.ButtonStyle.secondary,
                       custom_id="creator:withdraw:modify")
    async def modify_btn(self, interaction: discord.Interaction, _):
        g, ok = await self._guard(interaction)
        if not ok:
            return
        w = find_withdrawal_for_message(g, interaction.message)
        await interaction.response.send_modal(WithdrawAmountModal(w["id"]))


class WithdrawAmountModal(discord.ui.Modal, title="Gold withdrawal"):
    """Type the amount in-game, either as a new request or an edit."""

    amount = discord.ui.TextInput(label="Amount of Gold", placeholder="e.g. 250",
                                  min_length=1, max_length=7, required=True)

    def __init__(self, wid: str | None = None) -> None:
        super().__init__()
        self.wid = wid

    async def on_submit(self, interaction: discord.Interaction) -> None:
        g = gdata(interaction.guild_id)
        digits = re.sub(r"\D", "", str(self.amount.value))
        if not digits:
            await interaction.response.send_message("Enter a number of Gold.", ephemeral=True)
            return
        value = int(digits)

        if self.wid is None:
            res = await request_gold_withdrawal(interaction.guild, g,
                                                interaction.user, value)
            if not res.get("ok"):
                await interaction.response.send_message(res["error"], ephemeral=True)
                return
            w = find_withdrawal(g, res["wid"])
            if getattr(interaction.message, "id", None):
                g.setdefault("by_withdraw_message", {})[str(interaction.message.id)] = w["id"]
                w["creator_message_id"] = interaction.message.id
                save()
            await interaction.response.send_message(
                f"Requested **{fmt_int(value)} Gold** — `{w['id']}`. "
                "Change or cancel below until the owner accepts.", ephemeral=True)
            try:
                await interaction.message.edit(embed=_creator_withdraw_embed(w),
                                               view=CreatorWithdrawalView())
            except (discord.Forbidden, discord.HTTPException, AttributeError):
                pass
            return

        w = find_withdrawal(g, self.wid)
        if not w or w.get("status") != "pending":
            await interaction.response.send_message(
                "That request is no longer pending — the amount is locked.", ephemeral=True)
            return
        res = await modify_gold_withdrawal(interaction.guild, g, w, value,
                                           interaction.user)
        if not res.get("ok"):
            await interaction.response.send_message(res["error"], ephemeral=True)
            return
        await interaction.response.send_message(
            f"Updated `{w['id']}` to **{fmt_int(w['amount'])} Gold**.", ephemeral=True)
        try:
            is_owner = can_fulfill(interaction.user, interaction.guild, g)
            embed = (_withdraw_embed(w, "🪙 Gold withdrawal request") if is_owner
                     else _creator_withdraw_embed(w))
            await interaction.message.edit(embed=embed)
        except (discord.Forbidden, discord.HTTPException, AttributeError):
            pass


class WithdrawStartView(discord.ui.View):
    """One button opens the amount box — no command syntax needed."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Withdraw gold", style=discord.ButtonStyle.primary,
                       emoji="🪙", custom_id="creator:withdraw:start")
    async def start_btn(self, interaction: discord.Interaction, _):
        await interaction.response.send_modal(WithdrawAmountModal())


class CreatorWithdrawalView(discord.ui.View):
    """Creator controls on their own request card until the owner accepts."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _guard(self, interaction) -> tuple[dict | None, dict | None]:
        g = gdata(interaction.guild_id)
        w = find_withdrawal_for_message(g, interaction.message)
        if not w or str(w.get("user_id")) != str(interaction.user.id):
            await interaction.response.send_message(
                "That isn't your withdrawal request.", ephemeral=True)
            return g, None
        if w.get("status") != "pending":
            await interaction.response.send_message(
                f"Already **{w['status']}** — the amount is now locked.", ephemeral=True)
            return g, None
        return g, w

    @discord.ui.button(label="Change amount", style=discord.ButtonStyle.primary,
                       custom_id="creator:withdraw:change")
    async def change_btn(self, interaction: discord.Interaction, _):
        g, w = await self._guard(interaction)
        if w is None:
            return
        await interaction.response.send_modal(WithdrawAmountModal(w["id"]))

    @discord.ui.button(label="Cancel request", style=discord.ButtonStyle.danger,
                       custom_id="creator:withdraw:withdraw")
    async def cancel_btn(self, interaction: discord.Interaction, _):
        g, w = await self._guard(interaction)
        if w is None:
            return
        res = await cancel_gold_withdrawal(interaction.guild, g, w, interaction.user)
        if not res.get("ok"):
            await interaction.response.send_message(res["error"], ephemeral=True)
            return
        await interaction.response.send_message(
            f"Cancelled `{w['id']}`. Your gold is available to request again.", ephemeral=True)
        try:
            await interaction.message.edit(view=None)
        except (discord.Forbidden, discord.HTTPException):
            pass


class WithdrawConfirmView(discord.ui.View):
    """Two-step confirm so a stray number can't submit a gold request."""

    def __init__(self) -> None:
        super().__init__(timeout=300)

    def _pending(self, interaction) -> dict | None:
        g = gdata(interaction.guild_id)
        return (g.get("pending_withdrawals") or {}).get(str(interaction.user.id))

    @discord.ui.button(label="Confirm withdrawal", style=discord.ButtonStyle.success,
                       custom_id="creator:withdraw:confirm")
    async def confirm_btn(self, interaction: discord.Interaction, _):
        uid = str(interaction.user.id)
        g = gdata(interaction.guild_id)
        pending = (g.get("pending_withdrawals") or {}).get(uid)
        if not pending or now_ts() - float(pending.get("at") or 0) > 300:
            g.get("pending_withdrawals", {}).pop(uid, None)
            await interaction.response.send_message(
                "That confirmation expired. Run `.creator withdrawgold <amount>` again.",
                ephemeral=True)
            return
        g["pending_withdrawals"].pop(uid, None)
        save()
        res = await request_gold_withdrawal(interaction.guild, g, interaction.user,
                                            pending.get("amount"))
        if res.get("ok"):
            w = find_withdrawal(g, res["wid"])
            if w is not None and getattr(interaction.message, "id", None):
                g.setdefault("by_withdraw_message", {})[str(interaction.message.id)] = res["wid"]
                w["creator_message_id"] = interaction.message.id
                save()
            try:
                await interaction.message.edit(embed=_creator_withdraw_embed(w),
                                               view=CreatorWithdrawalView())
            except (discord.Forbidden, discord.HTTPException, AttributeError):
                pass
        await interaction.response.send_message(
            (f"Submitted `{res['wid']}` for **{fmt_int(res['amount'])} Gold**. "
             "Use the buttons above to change the amount or cancel before the owner accepts."
             if res.get("ok") else res.get("error") or "Could not submit that request."),
            ephemeral=True)
        if not res.get("ok"):
            try:
                await interaction.message.edit(view=None)
            except (discord.Forbidden, discord.HTTPException):
                pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary,
                       custom_id="creator:withdraw:deny")
    async def cancel_btn(self, interaction: discord.Interaction, _):
        uid = str(interaction.user.id)
        g = gdata(interaction.guild_id)
        g.get("pending_withdrawals", {}).pop(uid, None)
        save()
        await interaction.response.send_message("Withdrawal cancelled.", ephemeral=True)
        try:
            await interaction.message.edit(view=None)
        except (discord.Forbidden, discord.HTTPException):
            pass


# ---------- review views ----------

def find_redemption(g: dict, rid: str) -> dict | None:
    return g.get("redemptions", {}).get((rid or "").strip().upper())


def _beneficiary_id(red: dict | None) -> str:
    """Who actually receives the reward (the buyer, unless it was gifted)."""
    if not red:
        return ""
    return str(red.get("recipient_id") or red.get("beneficiary_id")
               or red.get("user_id") or "")


def active_double_credit(g: dict, user_id) -> dict | None:
    """The buyer's currently-active 2× voucher entry, if any."""
    entry = (g.get("double_credit") or {}).get(str(user_id))
    if entry and not entry.get("used_at"):
        return entry
    return None


_DURATION_UNITS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}


def parse_duration(text: str) -> int | None:
    """Parse a staff double-window length like `12m`, `12h`, `1d`, `1w`.

    A bare number means minutes. Returns seconds, or None when unusable
    (zero, negative, unknown unit, or over a year).
    """
    raw = (text or "").strip().lower()
    if not raw:
        return None
    m = re.fullmatch(r"(\d+)\s*([a-z]+)?", raw)
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    if unit is None:
        mult = 60  # bare number = minutes
    elif unit in _DURATION_UNITS:
        mult = _DURATION_UNITS[unit]
    else:
        return None
    secs = n * mult
    return secs if 0 < secs <= 366 * 86400 else None


def double_window(g: dict, now: float | None = None) -> dict | None:
    """The live server-wide double-credits window, if one is running.

    Expired windows clear themselves lazily on read.
    """
    w = g.get("double_window") or {}
    try:
        ends = float(w.get("ends_at") or 0)
    except (TypeError, ValueError):
        return None
    if not ends:
        return None
    current = now_ts() if now is None else now
    if ends > current:
        return {**w, "ends_at": ends, "remaining_s": ends - current}
    g.pop("double_window", None)
    return None


def set_double_window(g: dict, seconds: int, by=None, now: float | None = None) -> dict:
    """Start (or restart) the server-wide double-credits window."""
    current = now_ts() if now is None else now
    w = {"started_at": current, "ends_at": current + int(seconds),
         "duration_s": int(seconds),
         "by": str(getattr(by, "id", by) or ""),
         "by_name": str(getattr(by, "display_name", None)
                        or getattr(by, "name", None) or "")}
    g["double_window"] = w
    return w


def clear_double_window(g: dict) -> None:
    g.pop("double_window", None)


async def fulfill_redemption(guild, g: dict, red: dict | None, by=None) -> dict:
    if not red:
        return {"ok": False, "error": "Redemption not found."}
    if red.get("status") != "requested":
        return {"ok": False, "error": f"Already {red.get('status')}."}
    # A 2× voucher can't stack: refuse to activate a second one while the
    # first is still waiting for its next approved video.
    if red.get("item") == "doublecredit" and active_double_credit(g, red.get("user_id")):
        return {"ok": False,
                "error": "That creator already has an active 2× Credits Voucher. "
                         "Deliver this one after their next approved video uses it."}
    red["status"] = "fulfilled"
    red["fulfilled_by"] = str(getattr(by, "id", by) or "")
    red["fulfilled_at"] = iso_now()
    if red.get("item") == "doublecredit":
        g.setdefault("double_credit", {})[str(red.get("user_id"))] = {
            "order_id": red.get("id"), "activated_at": now_ts(),
            "activated_at_iso": iso_now(), "used_at": None,
        }
    save()
    user = None
    dm_id = _beneficiary_id(red)
    if guild is not None and dm_id:
        try:
            user = guild.get_member(int(dm_id))
        except (TypeError, ValueError):
            user = None
    if user is not None:
        if red.get("item") == "gift":
            text = (f"🎁 Your gifted Mystery Cosmetic Drop was delivered! "
                    f"You got **{red.get('cosmetic') or red.get('wheel_prize')}**. "
                    f"Check in-game. (Request `{red.get('id')}`)")
        elif red.get("item") == "gold":
            text = (f"🪙 Your reward **Extra Gold** was delivered: "
                    f"**{fmt_int(red.get('gold_amount') or 100)} Gold**. "
                    f"Check in-game. (Request `{red.get('id')}`)")
        elif red.get("item") == "doublecredit":
            text = ("✨ Your **2× Credits Voucher** is active! Your next "
                    "approved video earns double credits. "
                    f"(Request `{red.get('id')}`)")
        elif red.get("item") == "reroll":
            text = (f"🎲 Your Reroll Token was applied: "
                    f"**{red.get('old_cosmetic')}** → **{red.get('cosmetic')}**. "
                    f"Staff deliver it in-game by <t:{int(red.get('delivery_due_at') or 0)}:R>. "
                    f"(Request `{red.get('id')}`)")
        else:
            text = (f"Your reward **{red.get('name')}** was delivered. "
                    f"Check in-game. (Request `{red.get('id')}`)")
        try:
            await user.send(text)
        except (discord.Forbidden, discord.HTTPException):
            pass
    # Public delivery announcement — everyone sees what they got, not just
    # the private DM above.
    await announce_delivery_publicly(guild, red)
    return {"ok": True, "redemption": red}


async def refund_redemption(guild, g: dict, red: dict | None, by=None) -> dict:
    if not red:
        return {"ok": False, "error": "Redemption not found."}
    if red.get("status") != "requested":
        return {"ok": False, "error": f"Already {red.get('status')}."}
    # Refunding a reroll (before the drop itself is delivered) puts the
    # original cosmetic and its original deadline back on the drop order.
    if red.get("item") == "reroll" and red.get("target_order_id"):
        target = (g.get("redemptions") or {}).get(red["target_order_id"])
        if (target and target.get("status") == "requested"
                and target.get("rerolled_by_order") == red.get("id")):
            if target.get("prev_cosmetic"):
                target["cosmetic"] = target["prev_cosmetic"]
                target["wheel_prize"] = target["prev_cosmetic"]
            if target.get("prev_due_at"):
                target["cosmetic_due_at"] = target["prev_due_at"]
                target["delivery_due_at"] = target["prev_due_at"]
            target["rerolled"] = False
            target["rerolled_by_order"] = None
    red["status"] = "refunded"
    red["refunded_by"] = str(getattr(by, "id", by) or "")
    red["refunded_at"] = iso_now()
    balance = add_credits(g, red.get("user_id"), int(red.get("price") or 0),
                          f"refund {red.get('name')} ({red.get('id')})", by=by)
    save()
    return {"ok": True, "balance": balance, "redemption": red}


class ReviewView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _decide(self, interaction: discord.Interaction, approve: bool):
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        if not is_staff(interaction.user):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        g = gdata(interaction.guild_id)
        sid = (g.get("by_review_message") or {}).get(str(interaction.message.id))
        if not sid and interaction.message.embeds:
            footer = interaction.message.embeds[0].footer.text or ""
            m = re.search(r"(VC-[A-Z0-9]{6})", footer)
            sid = m.group(1) if m else None
        sub = g["submissions"].get(sid or "")
        if not sub:
            await interaction.response.send_message("Submission not found — it may be old.", ephemeral=True)
            return
        if sub.get("status") not in ("needs_review", "pending"):
            await interaction.response.send_message(
                f"Already **{sub.get('status')}**.", ephemeral=True)
            return
        if sid in _DECIDING:
            await interaction.response.send_message("Someone is already handling this one.", ephemeral=True)
            return
        _DECIDING.add(sid)
        try:
            await interaction.response.defer()
            if approve:
                res = await approve_submission(interaction.guild, sub, interaction.user, source="button")
                if not res.get("ok"):
                    await interaction.followup.send(
                        f"Could not approve `{sid}`: {res.get('error') or 'unknown error'}. "
                        "No credits were awarded — the video stays in review.",
                        ephemeral=True)
                    return
            else:
                await reject_submission(interaction.guild, sub, interaction.user,
                                        "Rejected in staff review.", source="button")
            try:
                await interaction.message.edit(view=None)
            except (discord.Forbidden, discord.HTTPException):
                pass
            await interaction.followup.send(
                ("Approved ✅" if approve else "Rejected") + f" — `{sub['id']}`", ephemeral=True)
        finally:
            _DECIDING.discard(sid)

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success, custom_id="creator:approve")
    async def approve_btn(self, interaction: discord.Interaction, _):
        await self._decide(interaction, True)

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.danger, custom_id="creator:reject")
    async def reject_btn(self, interaction: discord.Interaction, _):
        await self._decide(interaction, False)


def find_redemption_for_message(g: dict, message) -> dict | None:
    """Locate the order a delivery card belongs to, even after a bot restart.

    Older cards only had a ``by_redeem_message`` entry; newer ones also store
    ``message_id`` on the redemption and print the request id in the embed.
    Try all three so the Fulfilled / Refund buttons never dead-end.
    """
    mid = str(getattr(message, "id", "") or "")
    rid = (g.get("by_redeem_message") or {}).get(mid)
    red = g.get("redemptions", {}).get(rid or "")
    if red:
        return red
    if mid:
        for cand in g.get("redemptions", {}).values():
            if str(cand.get("message_id") or "") == mid:
                return cand
    text = " ".join(str(getattr(e, "description", "") or "")
                    for e in (getattr(message, "embeds", None) or []))
    found = re.search(r"\bRD-[0-9A-F]{6}\b", text)
    if found:
        return g.get("redemptions", {}).get(found.group(0))
    # Footer carries the request id on some older cards.
    for e in (getattr(message, "embeds", None) or []):
        footer = getattr(getattr(e, "footer", None), "text", "") or ""
        found = re.search(r"\bRD-[0-9A-F]{6}\b", str(footer))
        if found:
            return g.get("redemptions", {}).get(found.group(0))
    return None


class RedeemView(discord.ui.View):
    """Staff view for fulfilling/refunding a shop purchase delivery card."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _finish(self, interaction: discord.Interaction, fulfill: bool):
        g = gdata(interaction.guild_id)
        if not can_fulfill(interaction.user, interaction.guild, g):
            await interaction.response.send_message(
                "Only staff or the reward owner can do that.", ephemeral=True)
            return
        red = find_redemption_for_message(g, interaction.message)
        if not red:
            await interaction.response.send_message(
                "Order not found. Use `.creator orders` then "
                "`.creator deliver <id>` / `.creator refund <id>`.", ephemeral=True)
            return
        if red.get("status") != "requested":
            await interaction.response.send_message(
                f"Already **{red.get('status')}**.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        res = (await fulfill_redemption(interaction.guild, g, red, interaction.user)
               if fulfill else
               await refund_redemption(interaction.guild, g, red, interaction.user))
        if not res.get("ok"):
            await interaction.followup.send(res.get("error") or "Could not update the order.",
                                            ephemeral=True)
            return
        try:
            await interaction.message.edit(view=None)
        except (discord.Forbidden, discord.HTTPException):
            pass
        await interaction.followup.send(
            f"{'Fulfilled ✅' if fulfill else 'Refunded'} `{red['id']}`", ephemeral=True)

    @discord.ui.button(label="Fulfilled", style=discord.ButtonStyle.success, custom_id="creator:redeem:done")
    async def done_btn(self, interaction: discord.Interaction, _):
        await self._finish(interaction, True)

    @discord.ui.button(label="Refund", style=discord.ButtonStyle.secondary, custom_id="creator:redeem:refund")
    async def refund_btn(self, interaction: discord.Interaction, _):
        await self._finish(interaction, False)


#
class ShopBuyView(discord.ui.View):
    """Persistent buy buttons for the creator shop, visible to everyone."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Buy: In-game cash bundle — 250 credits",
        style=discord.ButtonStyle.primary,
        custom_id="creator:shop:buy:cash",
    )
    async def cash_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._buy_item(interaction, "cash")

    @discord.ui.button(
        label="Buy: Mystery Cosmetic Drop — 400 credits",
        style=discord.ButtonStyle.primary,
        custom_id="creator:shop:buy:wheel",
    )
    async def wheel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._buy_item(interaction, "wheel")

    @discord.ui.button(
        label="Buy: Double XP weekend — 1500 credits",
        style=discord.ButtonStyle.primary,
        custom_id="creator:shop:buy:doublexp",
    )
    async def doublexp_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._buy_item(interaction, "doublexp")

    @discord.ui.button(
        label="Buy: Extra Gold — 300 credits",
        style=discord.ButtonStyle.primary,
        custom_id="creator:shop:buy:gold",
    )
    async def gold_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._buy_item(interaction, "gold")

    @discord.ui.button(
        label="Buy: Gift a Drop — 450 credits",
        style=discord.ButtonStyle.primary,
        custom_id="creator:shop:buy:gift",
    )
    async def gift_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreatorGiftModal())

    @discord.ui.button(
        label="Buy: Reroll Token — 150 credits",
        style=discord.ButtonStyle.primary,
        custom_id="creator:shop:buy:reroll",
    )
    async def reroll_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._buy_item(interaction, "reroll")

    @discord.ui.button(
        label="Buy: 2× Credits Voucher — 600 credits",
        style=discord.ButtonStyle.primary,
        custom_id="creator:shop:buy:doublecredit",
    )
    async def doublecredit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._buy_item(interaction, "doublecredit")

    async def _buy_item(self, interaction: discord.Interaction, key: str,
                        recipient=None) -> None:
        member = interaction.user
        if member is None or not hasattr(member, "id") or getattr(member, "bot", False):
            await interaction.response.send_message(
                "This can only be used by server members.", ephemeral=True)
            return
        res = await redeem(interaction.guild, member, key, recipient=recipient,
                           channel_id=getattr(getattr(interaction, "channel", None),
                                              "id", None))
        if not res.get("ok"):
            await interaction.response.send_message(
                res.get("error") or "Could not buy that reward.", ephemeral=True)
            return
        g = gdata(interaction.guild_id)
        red = (g.get("redemptions") or {}).get(res["id"]) or {}
        text = public_purchase_text(member, red, res.get("balance"))
        # PUBLIC announcement in this channel via a normal channel message.
        # A button response can stay invisible to everyone else when the
        # shop panel message itself was ephemeral, so never rely on the
        # interaction response alone for the reveal.
        channel = getattr(interaction, "channel", None)
        posted_here = False
        if channel is not None:
            try:
                await channel.send(
                    text,
                    allowed_mentions=discord.AllowedMentions(users=True))
                posted_here = True
            except (discord.Forbidden, discord.HTTPException, AttributeError):
                posted_here = False
        # Also post where everyone can see it (showcase/submissions channel).
        await announce_purchase_publicly(
            interaction.guild, red, res.get("balance"),
            exclude_channel_id=(getattr(channel, "id", None)
                                if posted_here else None))
        if posted_here:
            await interaction.response.send_message(
                f"✅ Bought **{red.get('name')}** — request `{res['id']}`. "
                "Announced publicly in this channel.",
                ephemeral=True)
        else:
            await interaction.response.send_message(text, mention_author=False)


class CreatorGiftModal(discord.ui.Modal, title="Gift a Mystery Drop"):
    """Ask who the gifted drop is for, then run the normal gift purchase."""

    recipient_input = discord.ui.TextInput(
        label="Who is it for? (mention or user ID)",
        placeholder="@Username  ·  or paste their user ID",
        min_length=2, max_length=100, required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True)
            return
        raw = str(self.recipient_input.value or "").strip()
        m = re.search(r"<@!?(\d+)>", raw) or re.search(r"\b\d{17,20}\b", raw)
        recipient = None
        if m:
            try:
                recipient = interaction.guild.get_member(int(m.group(1)))
            except (TypeError, ValueError, AttributeError):
                recipient = None
        if recipient is None:
            await interaction.response.send_message(
                "I couldn't find that member here. Mention them (like @Username) "
                "or paste their user ID, then try again.", ephemeral=True)
            return
        await ShopBuyView()._buy_item(interaction, "gift", recipient=recipient)


class CreatorLinkModal(discord.ui.Modal, title="Link your channel"):
    """Panel shortcut for `.creator link` — handle + platform, or a channel link."""

    channel_input = discord.ui.TextInput(
        label="Channel handle or link",
        placeholder="@YourHandle youtube  ·  or paste youtube.com/@you",
        min_length=2, max_length=200, required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True)
            return
        g = gdata(interaction.guild_id)
        resolved = await resolve_channel_input(str(self.channel_input.value))
        if not resolved.get("ok"):
            if resolved.get("is_video"):
                await interaction.response.send_message(
                    "That looks like a **video** link, not a channel. Tap your channel "
                    "name on the video, copy the channel page link — or just type your "
                    "handle, e.g. `@YourHandle youtube`.", ephemeral=True)
            else:
                await interaction.response.send_message(
                    f"I couldn't use that. {resolved.get('error')}\n"
                    "Try `@YourHandle youtube`, `@you tiktok`, or `youtube.com/@you`.",
                    ephemeral=True)
            return
        creator = g["creators"].setdefault(str(interaction.user.id), {})
        entry = link_channel(creator, resolved)
        save()
        plat_label = platform_label(resolved["platform"])
        handle_txt = f" (`@{entry['handle']}`)" if entry.get("handle") else ""
        via = (" Found the channel from that video link for you."
               if resolved.get("resolved_from_video") else "")
        await interaction.response.send_message(
            f"✅ Linked your **{plat_label}** channel{handle_txt}: {entry['url']}{via}\n"
            "Now press **Submit video**, or post in the submissions channel.",
            ephemeral=True)


class CreatorSubmitModal(discord.ui.Modal, title="Submit a video"):
    """Panel shortcut for `.creator submit <link>`."""

    video_input = discord.ui.TextInput(
        label="Video link",
        placeholder="Paste a public YouTube / TikTok / Twitch link",
        min_length=4, max_length=500, required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True)
            return
        url = extract_url(str(self.video_input.value))
        if not url:
            await interaction.response.send_message(
                "That doesn't look like a video link. Copy it from the video page.",
                ephemeral=True)
            return
        g = gdata(interaction.guild_id)
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "This can only be used by server members.", ephemeral=True)
            return
        if not has_creator_role(member, g):
            await interaction.response.send_message(
                "Only Content Creators can submit videos.", ephemeral=True)
            return
        res = await process_submission(interaction.guild, member, url, None, g)
        if not res.get("ok"):
            await interaction.response.send_message(
                f"Not submitted: {res.get('error')}", ephemeral=True)
        elif res.get("auto"):
            await interaction.response.send_message(
                f"Approved automatically ✅ `{res['id']}` — "
                f"+{fmt_int(res.get('credits'))} credits.", ephemeral=True)
        else:
            help_text = _link_help_text(res.get("checks") or {},
                                        g["creators"].get(str(member.id), {}))
            msg = f"Sent to staff review 🕵️ `{res['id']}`"
            reasons = res.get("reasons") or []
            if reasons:
                msg += "\nWhy: " + " ".join(f"• {r}" for r in reasons)
            if help_text:
                msg += f"\n**Fix:** {help_text}"
            await interaction.response.send_message(msg, ephemeral=True)


class CreatorPanelView(discord.ui.View):
    """Persistent buttons for the creator command channel — no commands to type."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="How it works", style=discord.ButtonStyle.secondary,
                       emoji="📖", custom_id="creator:panel:tutorial")
    async def tutorial_btn(self, interaction: discord.Interaction, _):
        await interaction.response.send_message(
            embed=tutorial_embed(interaction.user), ephemeral=True)

    @discord.ui.button(label="Link channel", style=discord.ButtonStyle.primary,
                       emoji="🔗", custom_id="creator:panel:link")
    async def link_btn(self, interaction: discord.Interaction, _):
        await interaction.response.send_modal(CreatorLinkModal())

    @discord.ui.button(label="Submit video", style=discord.ButtonStyle.primary,
                       emoji="🎬", custom_id="creator:panel:submit")
    async def submit_btn(self, interaction: discord.Interaction, _):
        await interaction.response.send_modal(CreatorSubmitModal())

    @discord.ui.button(label="My progress", style=discord.ButtonStyle.secondary,
                       emoji="📊", custom_id="creator:panel:progress")
    async def progress_btn(self, interaction: discord.Interaction, _):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "This can only be used by server members.", ephemeral=True)
            return
        g = gdata(interaction.guild_id)
        await interaction.response.send_message(
            embed=progress_embed(interaction.guild, g, interaction.user),
            ephemeral=True)

    @discord.ui.button(label="Shop", style=discord.ButtonStyle.secondary,
                       emoji="🛍️", custom_id="creator:panel:shop")
    async def shop_btn(self, interaction: discord.Interaction, _):
        g = gdata(interaction.guild_id) if interaction.guild_id else None
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        await interaction.response.send_message(
            embed=shop_embed(g, member), view=ShopBuyView(), ephemeral=True)


# ---------- decisions ----------

async def approve_submission(guild, sub: dict, staff: discord.abc.User, source="command",
                             note: str = "") -> dict:
    g = gdata(guild.id)
    if sub.get("status") in ("approved", "rejected"):
        return {"ok": False, "error": f"Already {sub['status']}."}
    # Snapshot first: credits are only announced (showcase/✅/receipt) AFTER they
    # are safely saved. If the save fails, roll back so the bot never says
    # "approved" for credits that do not actually stick — and send the video
    # back to staff review instead of losing it.
    snapshot = {
        "sub": copy.deepcopy(sub),
        "credits": copy.deepcopy(g.get("credits", {})),
        "ledger": copy.deepcopy(g.get("ledger", [])),
        "missions": copy.deepcopy(g.get("missions", {})),
        "double_credit": copy.deepcopy(g.get("double_credit", {})),
        "double_window": copy.deepcopy(g.get("double_window", {})),
    }
    amount = credits_for(g, sub["user_id"], (sub.get("checks") or {}).get("duration_s"),
                         commit=True)
    # A running server-wide double-credits window doubles every approval made
    # while it is live. Unlike the voucher it is not consumed; it just ends.
    window = double_window(g)
    if window:
        before_window = amount["total"]
        amount["total"] = before_window * 2
        amount.setdefault("notes", []).append("Server double-credit event (x2)")
        sub["double_window_bonus"] = before_window
        sub["double_window_ends_at"] = window["ends_at"]
    # An active 2× Credits Voucher doubles this approval exactly once. It is
    # consumed here (and only here — never by a preview) and restored by the
    # snapshot rollback if the save below fails.
    voucher = active_double_credit(g, sub["user_id"])
    if voucher:
        before_voucher = amount["total"]
        amount["total"] = amount["total"] * 2
        amount.setdefault("notes", []).append("2× Credits Voucher (doubled)")
        sub["double_credit_bonus"] = before_voucher
        sub["double_credit_order_id"] = voucher.get("order_id")
        (g.get("double_credit") or {}).pop(str(sub["user_id"]), None)
    sub["status"] = "approved"
    sub["decided_by"] = str(staff.id)
    sub["decided_at"] = now_ts()
    sub["decided_at_iso"] = iso_now()
    sub["source"] = source
    if note:
        sub["staff_note"] = note[:1000]
    sub["credits"] = amount["total"]
    add_credits(g, sub["user_id"], amount["total"],
                f"approved video {sub['id']} {sub.get('title', '')}", by=staff.id)
    if amount["mission"]:
        sub["mission_bonus"] = amount["mission"]
        sub["mission_notes"] = amount["notes"]
    if voucher or window:
        sub["credit_notes"] = amount["notes"]
    if not save():
        g["credits"] = snapshot["credits"]
        g["ledger"] = snapshot["ledger"]
        g["missions"] = snapshot["missions"]
        g["double_credit"] = snapshot["double_credit"]
        g["double_window"] = snapshot["double_window"]
        sub.clear()
        sub.update(snapshot["sub"])
        sub["status"] = "needs_review"
        sub["reasons"] = ["Approved, but the credits could not be saved — staff check needed."]
        save()  # best effort: persist the needs_review state
        print(f"[creator] approve save failed for {sub.get('id')} — rolled back, sent to review")
        return {"ok": False,
                "error": "Credits could not be saved, so nothing was awarded. "
                         "The video was sent back to staff review.",
                "credits": 0}
    approved_ch = await _channel(guild, "approved_channel")
    if approved_ch:
        msg = await _send(approved_ch, content=showcase_content(sub))
        if msg:
            sub["approved_message_id"] = msg.id
    # Update the original submission message with a receipt.
    sub_ch = await _submission_channel(guild, sub)
    if sub_ch and sub.get("submission_message_id"):
        try:
            original = await sub_ch.fetch_message(int(sub["submission_message_id"]))
            await original.add_reaction("✅")
            await original.reply(
                f"Approved ✅ **+{fmt_int(amount['total'])} Creator Credits** — "
                f"check `.creator progress`.", mention_author=False)
        except (discord.Forbidden, discord.HTTPException):
            pass
    save()
    return {"ok": True, "credits": amount["total"], "notes": amount["notes"]}


async def reject_submission(guild, sub: dict, staff: discord.abc.User, reason: str,
                            source="command") -> dict:
    g = gdata(guild.id)
    if sub.get("status") in ("approved", "rejected"):
        return {"ok": False, "error": f"Already {sub['status']}."}
    sub["status"] = "rejected"
    sub["decided_by"] = str(staff.id)
    sub["decided_at"] = now_ts()
    sub["decided_at_iso"] = iso_now()
    sub["staff_note"] = (reason or "Rejected.")[:1000]
    sub["source"] = source
    sub_ch = await _submission_channel(guild, sub)
    if sub_ch and sub.get("submission_message_id"):
        try:
            original = await sub_ch.fetch_message(int(sub["submission_message_id"]))
            await original.add_reaction("❌")
            await original.reply(
                f"Not counted — {sub['staff_note']}", mention_author=False)
        except (discord.Forbidden, discord.HTTPException):
            pass
    save()
    return {"ok": True}


# ---------- message pipeline ----------

async def handle_message(message: discord.Message) -> bool:
    """Handle a creator submission. Returns True when the message was consumed."""
    if message.guild is None or message.author.bot:
        return False
    g = gdata(message.guild.id)
    sub_ch = int(g["settings"].get("submissions_channel") or 0)
    if not sub_ch:
        return False
    channel = message.channel
    # Forum channels deliver each post as a thread whose parent is the forum.
    in_forum_post = getattr(channel, "parent_id", None) == sub_ch
    if channel.id != sub_ch and not in_forum_post:
        return False
    content = (message.content or "").strip()
    if content.startswith(PREFIX):
        return False
    if not content:
        return False
    url = extract_url(content)
    if not url:
        return False
    if not has_creator_role(message.author, g):
        await _reply_temp(message, "Only Content Creators can submit here. "
                                  "Apply for the creator role on the applications site first.")
        return True
    await process_submission(message.guild, message.author, url, message, g)
    return True


async def _reply_temp(message: discord.Message, text: str, seconds: int = 12) -> None:
    try:
        sent = await message.reply(text, mention_author=False,
                                   allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        return

    async def _cleanup():
        await asyncio.sleep(seconds)
        try:
            await sent.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass
    asyncio.create_task(_cleanup())


async def process_submission(guild, author: discord.Member, url: str,
                             message: discord.Message | None = None,
                             g: dict | None = None) -> dict:
    g = g or gdata(guild.id)
    platform = platform_for(url)
    if not platform:
        if message:
            await _reply_temp(message, "That link is not a supported video platform. "
                                      "Post a YouTube, TikTok, Twitch, Streamable, X, or Reddit video.")
        return {"ok": False, "error": "unsupported platform"}

    dup = duplicate_of(g, url)
    if dup:
        if message:
            await _reply_temp(message, f"That video was already submitted (`{dup}`).")
        return {"ok": False, "error": "duplicate", "id": dup}

    sid = new_id()
    creator = g["creators"].get(str(author.id), {})
    sub = {
        "id": sid,
        "user_id": str(author.id),
        "url": normalize_url(url),
        "original_url": url,
        "platform": platform,
        "status": "checking",
        "created_at": now_ts(),
        "created_at_iso": iso_now(),
        "submission_message_id": getattr(message, "id", None),
        "submission_channel_id": getattr(message.channel, "id", None),
        "checks": {},
        "reasons": [],
    }
    g["submissions"][sid] = sub
    save()

    if message:
        try:
            await message.add_reaction("⏳")
        except (discord.Forbidden, discord.HTTPException):
            pass

    try:
        checks = await inspect_video(url, creator, g["settings"])
    except Exception as exc:  # noqa: BLE001 - never lose a submission to a check bug
        print(f"[creator] check failed: {type(exc).__name__}: {exc}")
        checks = {"platform": platform, "url": normalize_url(url), "original_url": url,
                  "verified": False, "reasons": ["Automatic check failed — staff look needed."],
                  "warnings": [], "verdict": "review"}
    sub["checks"] = checks
    sub["reasons"] = checks.get("reasons") or []
    sub["title"] = checks.get("title") or ""
    sub["author"] = checks.get("author") or checks.get("channel_title_raw") or ""
    sub["thumbnail"] = checks.get("thumbnail") or ""
    if message:
        try:
            await message.remove_reaction("⏳", guild.me)
        except (discord.Forbidden, discord.HTTPException):
            pass

    auto = bool(g["settings"].get("auto_approve", True)) and checks.get("verdict") == "approve"
    if auto:
        result = await approve_submission(guild, sub, guild.me, source="auto")
        sub = g["submissions"][sid]
        if result.get("ok"):
            if message:
                try:
                    await message.add_reaction("✅")
                except (discord.Forbidden, discord.HTTPException):
                    pass
            return {"ok": True, "auto": True, "id": sid, "credits": result.get("credits", 0)}
        if sub.get("status") == "approved":
            # A racing duplicate approval already credited this video.
            if message:
                try:
                    await message.add_reaction("✅")
                except (discord.Forbidden, discord.HTTPException):
                    pass
            return {"ok": True, "auto": True, "id": sid,
                    "credits": sub.get("credits", 0)}
        print(f"[creator] auto-approve did not stick for {sid}: {result.get('error')}")
        # Fall through to staff review below — no ✅, no credits lost silently.

    sub["status"] = "needs_review"
    review_ch = await _channel(guild, "review_channel")
    if review_ch:
        msg = await _send(review_ch, submission_embed(guild, sub), ReviewView())
        if msg:
            sub["review_message_id"] = msg.id
            g.setdefault("by_review_message", {})[str(msg.id)] = sid
    elif message:
        await _reply_temp(message, "Saved for staff review, but no review channel is set yet. "
                                  "Staff: `.creator reviewchannel #channel`.")
    if message:
        try:
            await message.add_reaction("🕵️")
        except (discord.Forbidden, discord.HTTPException):
            pass
        help_text = _link_help_text(checks, creator)
        if help_text:
            await _reply_temp(message, help_text, seconds=60)
    save()
    return {"ok": True, "auto": False, "id": sid,
            "reasons": list(sub.get("reasons") or []), "checks": checks}


# ---------- shop / redeeming ----------

def shop_embed(g: dict | None = None, member=None) -> discord.Embed:
    lines = []
    if g is not None and member is not None:
        lines.append(f"**Your balance:** {fmt_int(credits(g, member.id))} credits\n")
    for i, item in enumerate(REWARD_CATALOG, 1):
        lines.append(f"`{i}` **{item['name']}** — {fmt_int(item['price'])} credits\n"
                     f"*{item['desc']}*")
    em = bm.ui.embed("🛍️ Creator shop", "\n\n".join(lines), "info",
                     footer="Wigglesworth • creator rewards • .creator shop")
    em.add_field(name="How to buy",
                 value="`.creator buy 1` (or `.creator buy cash`). Credits are taken "
                       "immediately and the owner is pinged to deliver in-game. "
                       "Gift a drop with `.creator buy gift @user`.",
                 inline=False)
    em.add_field(name="Mystery Cosmetic Drop",
                 value="400 credits · a random cosmetic is picked instantly and "
                       "shown to you · delivered in-game within 12 hours. "
                       "Every cosmetic in the pool has an equal chance.",
                 inline=False)
    em.add_field(name="Gift, reroll & boosts",
                 value="**Gift a Drop** (450) sends a mystery cosmetic to another "
                       "creator · **Reroll Token** (150) swaps your pending drop's "
                       "cosmetic once · **Extra Gold** (300) = 100 Gold · "
                       "**2× Credits Voucher** (600) doubles your next approved video. "
                       "Staff handle all of these within 12 hours.",
                 inline=False)
    em.add_field(name="Double XP weekends",
                 value="Buy any time; staff schedules and announces the next weekend.",
                 inline=False)
    return em


def roll_wheel(rng=None) -> dict:
    """Pick a real cosmetic from the pool at equal chance (option 1A).

    Kept under the old name for compatibility with older code/tests. The tick
    is cosmetic-only now: there is no physical wheel for the buyer to spin.
    """
    rng = rng or random
    return {"tier": "", "label": rng.choice(COSMETIC_POOL)}


def _due_ts(red: dict) -> int:
    if not red:
        return 0
    try:
        return int(red.get("delivery_due_at") or red.get("cosmetic_due_at") or 0)
    except (TypeError, ValueError):
        return 0


def delivery_due_text(red: dict, now: float | None = None) -> str:
    """12-hour delivery deadline line for any staff-delivered reward."""
    if not red or red.get("item") not in DELIVERY_ITEMS:
        return ""
    due = _due_ts(red)
    if not due:
        return ""
    current = now_ts() if now is None else now
    if red.get("status") == "requested" and current > due:
        return f"Due <t:{due}:R> — **OVERDUE, deliver now**"
    verb = "activate" if red.get("item") == "doublecredit" else "deliver in-game"
    return f"Staff {verb} by <t:{due}:R>"


def cosmetic_due_text(red: dict, now: float | None = None) -> str:
    """Delivery deadline line for a mystery cosmetic order (option 3A).

    Kept for compatibility: applies to drops (wheel) and gifted drops.
    """
    if not red or red.get("item") not in ("wheel", "gift"):
        return ""
    return delivery_due_text(red, now=now)


def _cosmetic_extra(red: dict) -> str:
    """Staff/order-card line naming the exact cosmetic won, if rolled."""
    name = red.get("cosmetic") or red.get("wheel_prize") or ""
    if red.get("item") not in ("wheel", "gift"):
        return ""
    due = cosmetic_due_text(red)
    if name and red.get("wheel_tier") in ("", None):
        # New-style order: an exact cosmetic name was rolled at purchase.
        return f"\nCosmetic won: **{name}**" + (f" · {due}" if due else "")
    if red.get("wheel_tier"):
        # Legacy orders (before named cosmetics existed).
        return f"\nCosmetic won: a {name} cosmetic." + (f" · {due}" if due else "")
    return f"\nCosmetic won: **{name}**" + (f" · {due}" if due else "") if name else ""


def _staff_extra(red: dict) -> str:
    """Delivery instructions for the staff card, per reward type."""
    item = red.get("item")
    if item in ("wheel", "gift"):
        extra = _cosmetic_extra(red)
        if item == "gift" and red.get("recipient_id"):
            extra += f"\nGift for: <@{red['recipient_id']}> (paid by <@{red.get('user_id')}>)"
        due_ts = _due_ts(red)
        if red.get("rerolled"):
            extra += "\n🎲 Rerolled once — no more rerolls on this drop."
        elif due_ts:
            extra += (f"\n🎲 Reroll window open until <t:{due_ts}:R> "
                      "(Reroll Token, 150 credits)")
        return extra
    due = delivery_due_text(red)
    suffix = f" · {due}" if due else ""
    if item == "gold":
        return (f"\nDeliver **{fmt_int(red.get('gold_amount') or 100)} Gold** "
                f"in-game to <@{red.get('user_id')}>{suffix}")
    if item == "doublecredit":
        return ("\nActivate this **2× Credits Voucher**: the buyer's next "
                f"approved video earns double credits.{suffix}")
    if item == "reroll":
        due_ts = _due_ts(red)
        return (f"\nReroll for drop `{red.get('target_order_id')}`: "
                f"**{red.get('old_cosmetic')}** → **{red.get('cosmetic')}**"
                + (f" · staff deliver the drop by <t:{due_ts}:R>" if due_ts else "")
                + "\nPress **Delivered** to acknowledge — the drop itself is "
                  "delivered on its own order.")
    return ""


def public_purchase_text(buyer, red: dict, balance=None) -> str:
    """Exciting public announcement shared by the shop buttons and `.creator buy`."""
    item_id = red.get("item")
    name = red.get("name") or "reward"
    rid = red.get("id") or ""
    due = _due_ts(red)
    due_txt = f"within 12 hours — by <t:{due}:R>" if due else "within 12 hours"
    balance_txt = (f" Balance left: {fmt_int(balance)} credits."
                   if balance is not None else "")
    mention = getattr(buyer, "mention", None) or f"<@{red.get('user_id')}>"
    if item_id == "wheel":
        reroll_txt = ""
        if due:
            reroll_txt = (f" 🎲 Changed your mind? A **Reroll Token (150 credits)** "
                          f"swaps it — you have **12 hours** to reroll "
                          f"(until <t:{due}:R>)!")
        return (f"🎉 {mention} just got a **Mystery Cosmetic Drop**! "
                f"🎁 You got **{red.get('cosmetic') or red.get('wheel_prize')}**! "
                f"⏰ Staff deliver it in-game {due_txt}.{reroll_txt} "
                f"(Request `{rid}`){balance_txt}")
    if item_id == "gift":
        reroll_txt = ""
        if due:
            reroll_txt = (f" 🎲 They can swap it with a **Reroll Token (150 credits)** "
                          f"— they have **12 hours** to reroll (until <t:{due}:R>)!")
        return (f"🎉 {mention} just **gifted a Mystery Cosmetic Drop** to "
                f"<@{red.get('recipient_id')}>! "
                f"🎁 They got **{red.get('cosmetic') or red.get('wheel_prize')}**! "
                f"⏰ Staff deliver it in-game {due_txt}.{reroll_txt} "
                f"(Request `{rid}`){balance_txt}")
    if item_id == "reroll":
        return (f"🎉 {mention} used a **Reroll Token**! "
                f"🎲 **{red.get('old_cosmetic')}** → **{red.get('cosmetic')}**! "
                f"⏰ Staff deliver it in-game {due_txt}. "
                f"🎲 That's your one reroll used — **{red.get('cosmetic')}** "
                f"is the final pick! "
                f"(Request `{rid}`){balance_txt}")
    if item_id == "gold":
        return (f"🎉 {mention} just bought **{name}**! "
                f"🪙 That's **{fmt_int(red.get('gold_amount') or 100)} Gold**! "
                f"⏰ Staff deliver it in-game {due_txt}. "
                f"(Request `{rid}`){balance_txt}")
    if item_id == "doublecredit":
        return (f"🎉 {mention} just bought a **2× Credits Voucher**! "
                f"✨ Staff activate it {due_txt} — then your next approved "
                f"video earns **double credits**! (Request `{rid}`){balance_txt}")
    return (f"Bought **{name}** for {fmt_int(red.get('price') or 0)} credits — "
            f"request `{rid}`.{balance_txt} Staff will follow up to deliver it.")


async def _public_announce_channel(guild):
    """Channel guaranteed to be creator-visible: showcase, else submissions."""
    for key in ("approved_channel", "submissions_channel"):
        try:
            ch = await _channel(guild, key)
        except Exception:  # noqa: BLE001 - announcement is best-effort
            continue
        if ch is not None:
            return ch
    return None


def _channel_id_or_none(channel_id) -> int | None:
    """Normalize a channel object or raw id to an int id (or None)."""
    if channel_id is None:
        return None
    try:
        return int(getattr(channel_id, "id", channel_id))
    except (TypeError, ValueError):
        return None


async def _announce_target_channel(guild, red: dict):
    """Where a purchase/delivery announcement belongs.

    Mystery-box items (wheel/gift/reroll) announce ONLY in the channel the
    purchase was made in (the creator commands channel) — recorded as
    ``purchase_channel_id`` at buy time — so reveals never land in
    wiggle-vids or the showcase channel. If that channel is gone, post
    nowhere rather than falling back to wiggle-vids. Orders from before
    this was recorded (and all other rewards) use the public showcase
    channel, falling back to the submissions channel.
    """
    if red.get("item") in MYSTERY_ITEMS:
        pcid = red.get("purchase_channel_id")
        if pcid:
            try:
                return guild.get_channel(int(pcid))
            except (TypeError, ValueError, AttributeError):
                return None
    return await _public_announce_channel(guild)


async def announce_purchase_publicly(guild, red: dict, balance=None,
                                     exclude_channel_id=None) -> bool:
    """Post the purchase announcement publicly.

    Mystery-box items go only to the channel they were bought in; other
    rewards go to the approved/showcase channel (public) when one is set,
    else the submissions channel. Returns True when posted. Skips when
    that channel is the channel the purchase already replied in (no
    duplicates).
    """
    ch = await _announce_target_channel(guild, red)
    if ch is None:
        return False
    if exclude_channel_id and getattr(ch, "id", None) == exclude_channel_id:
        return False
    try:
        await ch.send(public_purchase_text(None, red, balance),
                      allowed_mentions=discord.AllowedMentions(users=True))
    except (discord.Forbidden, discord.HTTPException):
        return False
    return True


def public_delivery_text(red: dict) -> str:
    """Public 'delivered!' announcement — everyone sees what they got."""
    item_id = red.get("item")
    rid = red.get("id") or ""
    who = f"<@{_beneficiary_id(red) or red.get('user_id')}>"
    cosmetic = red.get("cosmetic") or red.get("wheel_prize") or ""
    if item_id == "gift":
        return (f"🎉 Delivered! <@{red.get('user_id')}> gifted a **Mystery "
                f"Cosmetic Drop** to {who} — they got **{cosmetic}**! 🎁 "
                f"(Request `{rid}`)")
    if item_id == "wheel":
        return (f"🎉 Delivered! {who} got **{cosmetic}** in-game! 🎁 "
                f"(Request `{rid}`)")
    if item_id == "gold":
        return (f"🎉 Delivered! {who} got "
                f"**{fmt_int(red.get('gold_amount') or 100)} Gold**! 🪙 "
                f"(Request `{rid}`)")
    if item_id == "doublecredit":
        return (f"✨ Activated! {who}'s **2× Credits Voucher** is on — "
                "their next approved video earns **double credits**! "
                f"(Request `{rid}`)")
    if item_id == "reroll":
        return (f"🎲 Delivered! {who}'s reroll is set: "
                f"**{red.get('old_cosmetic')}** → **{cosmetic}**! "
                f"(Request `{rid}`)")
    return (f"🎉 Delivered! {who} got **{red.get('name') or 'reward'}**! "
            f"(Request `{rid}`)")


async def announce_delivery_publicly(guild, red: dict,
                                     exclude_channel_id=None) -> bool:
    """Post the delivery announcement publicly (mystery items: only in
    the channel the drop was bought in — see `_announce_target_channel`)."""
    ch = await _announce_target_channel(guild, red)
    if ch is None:
        return False
    if exclude_channel_id and getattr(ch, "id", None) == exclude_channel_id:
        return False
    try:
        await ch.send(public_delivery_text(red),
                      allowed_mentions=discord.AllowedMentions(users=True))
    except (discord.Forbidden, discord.HTTPException):
        return False
    return True


def find_item(key: str) -> dict | None:
    k = (key or "").strip().lower()
    if not k:
        return None
    if k.isdigit():
        idx = int(k) - 1
        return REWARD_CATALOG[idx] if 0 <= idx < len(REWARD_CATALOG) else None
    for item in REWARD_CATALOG:
        if item["id"] == k or item["name"].lower() == k:
            return item
    for item in REWARD_CATALOG:
        if k in (item.get("aliases") or []):
            return item
    for item in REWARD_CATALOG:
        if k in item["id"] or k in item["name"].lower():
            return item
    return None


def _resolve_recipient(guild, member, recipient):
    """Resolve a gift recipient (member object, mention text, or user ID)."""
    obj = recipient if hasattr(recipient, "id") else None
    rid = getattr(recipient, "id", None)
    if rid is None and recipient is not None:
        m = re.search(r"<@!?(\d+)>", str(recipient)) or re.search(r"\b(\d{5,20})\b", str(recipient))
        if m:
            rid = int(m.group(1))
    if rid is None:
        return None, ("Gift a Drop needs someone to gift it to — use "
                      "`.creator buy gift @user`.")
    resolved = obj
    try:
        found = guild.get_member(int(rid)) if guild is not None else None
    except (TypeError, ValueError, AttributeError):
        found = None
    if found is not None:
        resolved = found
    if resolved is None:
        return None, "I couldn't find that person in this server. Mention them with @, then try again."
    if int(resolved.id) == int(member.id):
        return None, "You can't gift a drop to yourself — pick another creator."
    if getattr(resolved, "bot", False):
        return None, "You can't gift a drop to a bot."
    return resolved, ""


async def _try_update_reroll_card(guild, g: dict, target: dict, old: str, new: str) -> None:
    """Best-effort: swap the cosmetic name on the drop's staff delivery card."""
    mid = target.get("message_id")
    if not mid:
        return
    try:
        ch = await _channel(guild, "review_channel")
        if ch is None:
            return
        msg = await ch.fetch_message(int(mid))
        if not getattr(msg, "embeds", None):
            return
        old_em = msg.embeds[0]
        desc = (old_em.description or "").replace(old, new, 1) if old else (old_em.description or "")
        em = discord.Embed(title=old_em.title, description=desc, color=old_em.color)
        for f in old_em.fields:
            em.add_field(name=f.name, value=f.value, inline=f.inline)
        if old_em.footer and old_em.footer.text:
            em.set_footer(text=old_em.footer.text)
        await msg.edit(embed=em)
    except Exception:  # noqa: BLE001 - cosmetic card refresh is best-effort
        pass


async def _redeem_reroll(guild, g: dict, member, item: dict, rng=None,
                         channel_id=None) -> dict:
    targets = [r for r in g["redemptions"].values()
               if r.get("item") in ("wheel", "gift")
               and r.get("status") == "requested"
               and _beneficiary_id(r) == str(member.id)]
    if not targets:
        return {"ok": False, "error": "You have no pending Mystery Drop to reroll. "
                                       "Buy a Mystery Cosmetic Drop first."}
    target = max(targets, key=lambda r: r.get("created_at") or 0)
    if target.get("rerolled"):
        return {"ok": False, "error": "That drop was already rerolled once — "
                                       "each drop gets one reroll."}
    bal = credits(g, member.id)
    if bal < item["price"]:
        return {"ok": False, "error": f"Not enough credits ({fmt_int(bal)}/{item['price']}). "
                                      "Post another video or buy a cheaper reward."}
    old = target.get("cosmetic") or target.get("wheel_prize") or ""
    new = ""
    for _ in range(12):
        candidate = roll_wheel(rng)["label"]
        new = candidate
        if candidate != old:
            break
    rid = "RD-" + uuid.uuid4().hex[:6].upper()
    now = now_ts()
    remaining = add_credits(g, member.id, -item["price"],
                            f"buy {item['name']} ({rid})")
    prev_due = _due_ts(target)
    target.setdefault("cosmetic_history", []).append(
        {"cosmetic": old, "rerolled_at": now, "reroll_order_id": rid})
    target["prev_cosmetic"] = old
    target["prev_due_at"] = prev_due or None
    target["cosmetic"] = new
    target["wheel_prize"] = new
    target["wheel_tier"] = ""
    fresh_due = int(now + DELIVERY_SECONDS)
    target["cosmetic_due_at"] = fresh_due
    target["delivery_due_at"] = fresh_due
    target["rerolled"] = True
    target["rerolled_by_order"] = rid
    target["rerolled_at"] = now
    red = {"id": rid, "user_id": str(member.id), "item": item["id"],
           "name": item["name"], "price": item["price"], "status": "requested",
           "remaining_after": remaining, "owner_notified": False,
           "created_at": now, "created_at_iso": iso_now(),
           "beneficiary_id": str(member.id), "target_order_id": target.get("id"),
           "old_cosmetic": old, "cosmetic": new, "wheel_prize": new,
           "purchase_channel_id": _channel_id_or_none(channel_id),
           "cosmetic_due_at": fresh_due, "delivery_due_at": fresh_due}
    g["redemptions"][rid] = red
    extra = _staff_extra(red)
    em = bm.ui.embed(
        f"🎲 New purchase — {item['name']}",
        f"Buyer: {member.mention}\nItem: **{item['name']}**\n"
        f"Cost: **{fmt_int(item['price'])} credits**\n"
        f"Balance left: **{fmt_int(remaining)} credits**\n"
        f"Request: `{rid}`{extra}\n\n"
        "Press **Delivered** to acknowledge the reroll. "
        "Use **Refund** to return the credits and restore the original cosmetic.",
        "warning", footer="Wigglesworth • creator rewards • owner action")
    msg = await _notify_owner(
        guild, f"New creator purchase from {member.mention} needs delivery.",
        embed=em, view=RedeemView())
    if msg is not None:
        red["message_id"] = msg.id
        red["owner_notified"] = True
        g.setdefault("by_redeem_message", {})[str(msg.id)] = rid
    await _try_update_reroll_card(guild, g, target, old, new)
    save()
    return {"ok": True, "id": rid, "item": item, "cosmetic": new,
            "old_cosmetic": old, "target_id": target.get("id"),
            "due_at": fresh_due, "balance": remaining,
            "owner_notified": red["owner_notified"], "redemption": red}


async def redeem(guild, member: discord.Member, key: str, recipient=None,
                 rng=None, channel_id=None) -> dict:
    g = gdata(guild.id)
    item = find_item(key)
    if not item:
        return {"ok": False, "error": "Unknown reward. Use `.creator shop`."}
    recip = None
    if item["id"] == "gift":
        recip, err = _resolve_recipient(guild, member, recipient)
        if err:
            return {"ok": False, "error": err}
    if item["id"] == "reroll":
        return await _redeem_reroll(guild, g, member, item, rng=rng,
                                     channel_id=channel_id)
    # One pending order per reward per creator: credits leave the balance
    # instantly, so stacking undelivered orders would lock up a creator's
    # credits before staff can deliver. Once it's delivered, they can buy
    # it again. (The 2× voucher gets its own clearer messages just above.)
    if item["id"] == "doublecredit":
        if active_double_credit(g, member.id):
            return {"ok": False, "error": "You already have an active 2× Credits Voucher. "
                                           "It applies to your next approved video first."}
        for existing in g["redemptions"].values():
            if (str(existing.get("user_id")) == str(member.id)
                    and existing.get("item") == "doublecredit"
                    and existing.get("status") == "requested"):
                return {"ok": False,
                        "error": "You already have a 2× Credits Voucher waiting to "
                                 f"be activated (`{existing.get('id')}`). Staff activate "
                                 "it, then it doubles your next approved video."}
    bal = credits(g, member.id)
    if bal < item["price"]:
        return {"ok": False, "error": f"Not enough credits ({fmt_int(bal)}/{item['price']}). "
                                      "Post another video or buy a cheaper reward."}
    for existing in g["redemptions"].values():
        if (str(existing.get("user_id")) == str(member.id)
                and existing.get("item") == item["id"]
                and existing.get("status") == "requested"):
            return {"ok": False, "error": "You already have that reward pending. "
                                           "Staff will deliver it soon, then you can buy it again."}
    rid = "RD-" + uuid.uuid4().hex[:6].upper()
    remaining = add_credits(g, member.id, -item["price"],
                            f"buy {item['name']} ({rid})")
    created = now_ts()
    red = {"id": rid, "user_id": str(member.id), "item": item["id"],
           "name": item["name"], "price": item["price"], "status": "requested",
           "remaining_after": remaining, "owner_notified": False,
           "purchase_channel_id": _channel_id_or_none(channel_id),
           "created_at": created, "created_at_iso": iso_now()}
    if item["id"] in DELIVERY_ITEMS:
        due = int(created + DELIVERY_SECONDS)
        red["delivery_due_at"] = due
        red["beneficiary_id"] = str(recip.id) if recip is not None else str(member.id)
    if item["id"] in ("wheel", "gift"):
        prize = roll_wheel(rng)
        red["cosmetic"] = prize["label"]
        red["wheel_tier"] = prize["tier"]
        red["wheel_prize"] = prize["label"]
        red["cosmetic_due_at"] = int(created + COSMETIC_DELIVERY_SECONDS)
    if item["id"] == "gift":
        red["recipient_id"] = str(recip.id)
        red["gifted_by"] = str(member.id)
    if item["id"] == "gold":
        red["gold_amount"] = 100
    g["redemptions"][rid] = red

    extra = _staff_extra(red)
    em = bm.ui.embed(
        f"🎁 New purchase — {item['name']}",
        f"Buyer: {member.mention}\nItem: **{item['name']}**\n"
        f"Cost: **{fmt_int(item['price'])} credits**\n"
        f"Balance left: **{fmt_int(remaining)} credits**\n"
        f"Request: `{rid}`{extra}\n\n"
        "Deliver it in-game, then press **Delivered**. "
        "Use **Refund** to return the credits.",
        "warning", footer="Wigglesworth • creator rewards • owner action")
    msg = await _notify_owner(
        guild, f"New creator purchase from {member.mention} needs delivery.",
        embed=em, view=RedeemView())
    if msg is not None:
        red["message_id"] = msg.id
        red["owner_notified"] = True
        g.setdefault("by_redeem_message", {})[str(msg.id)] = rid
    save()
    return {"ok": True, "id": rid, "item": item, "wheel": red.get("wheel_tier"),
            "cosmetic": red.get("cosmetic") or red.get("wheel_prize"),
            "gold_amount": red.get("gold_amount"),
            "recipient_id": red.get("recipient_id"),
            "due_at": _due_ts(red) or None,
            "balance": remaining, "owner_notified": red["owner_notified"],
            "redemption": red}


def leaderboard_embed(guild, g: dict) -> discord.Embed:
    month = month_key()
    counts = {}
    for s in g["submissions"].values():
        if s.get("status") != "approved" or month_key(float(s.get("decided_at") or 0)) != month:
            continue
        uid = str(s.get("user_id"))
        counts[uid] = counts.get(uid, 0) + 1
    rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    if not rows:
        body = "No approved videos this month yet. Be the first."
    else:
        medals = ["🥇", "🥈", "🥉"]
        body = "\n".join(
            f"{medals[i] if i < 3 else f'{i + 1}.'} <@{uid}> — **{n}** video{'s' if n != 1 else ''}"
            for i, (uid, n) in enumerate(rows))
    return bm.ui.embed(f"🏆 Creator leaderboard — {datetime.now(timezone.utc).strftime('%B %Y')}",
                       body, "info", footer="Wigglesworth • creator rewards")


# ---------- site sync ----------
# The applications site already stores the approved creator's Discord User ID
# and channel link. Pull those once so creators do not have to link manually.
_SYNCED = False


async def sync_site(bot, force: bool = False) -> dict:
    global _SYNCED
    if _SYNCED and not force:
        return {"ok": True, "skipped": True, "linked": 0}
    if not SITE_DATA_URL:
        return {"ok": False, "error": "No site data URL configured."}
    session = aiohttp.ClientSession()
    try:
        data = await _get_json(session, SITE_DATA_URL)
        if not isinstance(data, dict):
            return {"ok": False, "error": "Could not read the applications site data."}
        apps = [a for a in (data.get("submissions") or [])
                if a.get("type") == "creator" and a.get("status") == "approved"]
        linked = 0
        for guild in bot.guilds:
            g = gdata(guild.id)
            for app in apps:
                channel = str(app.get("channel") or "").strip()
                if not channel:
                    continue
                # Accept bare handles / schemeless links saved on the site, not
                # just full https URLs; resolve a pasted video link if needed.
                resolved = await resolve_channel_input(
                    channel, str(app.get("platform") or ""), session=session)
                if not resolved.get("ok"):
                    continue
                uid = re.sub(r"\D", "", str(app.get("discordId") or ""))
                if not uid:
                    uid = await _lookup_member_id(guild, str(app.get("discord") or ""))
                if not uid:
                    continue
                doc = g["creators"].setdefault(uid, {})
                existing = linked_channels(doc).get(resolved["platform"])
                if existing and existing.get("url") == resolved["url"]:
                    continue  # already linked correctly — don't churn
                link_channel(doc, resolved)
                doc["source"] = "site"
                linked += 1
        save()
        _SYNCED = True
        return {"ok": True, "linked": linked, "approved": len(apps)}
    finally:
        await session.close()


async def _lookup_member_id(guild, username: str) -> str:
    query = (username or "").strip().lstrip("@").split("#")[0]
    if not query:
        return ""
    member = guild.get_member_named(query)
    if member:
        return str(member.id)
    try:
        found = await guild.query_members(query=query, limit=10)
    except (discord.Forbidden, discord.HTTPException):
        return ""
    want = query.lower()
    exact = [m for m in found
             if m.name.lower() == want or (m.nick or "").lower() == want
             or (m.global_name or "").lower() == want]
    return str(exact[0].id) if len(exact) == 1 else ""


# ---------- command router ----------

HELP = """**New here? Start with `.creator tutorial`** — link, post, earn in 3 steps.
Your server may have a **creator command channel** — if a command here points you elsewhere, use the buttons there (tutorial / link / submit / progress / shop, no typing needed).
**Creator commands**
`.creator progress` — your credits, tier, monthly gold, and weekly missions
`.creator link @handle youtube` — link your channel (once per platform; channel page links work too)
`.creator unlink [platform]` — remove a saved link (or all of them)
`.creator tutorial` — step-by-step guide with troubleshooting
`.creator shop` — rewards and prices (Buy buttons work too)
`.creator buy <1-7>` — spend credits on a reward (owner gets pinged); `.creator buy gift @user` gifts a drop
`.creator withdrawgold` — button + text box for the gold you want in-game
`.creator withdrawgold status|modify <amount>|cancel` — change or cancel before acceptance
`.creator leaderboard` — top creators this month
`.creator submit <video link>` — submit without posting in the channel

**Staff**
`.creator submitchannel #channel` — where creators post videos
`.creator reviewchannel #channel` — where purchases and unclear videos go
`.creator approvedchannel #channel` — where approved videos are showcased
`.creator setrole @role` — which role may submit and gets monthly gold
`.creator owner @user` — who gets pinged to deliver purchases and gold
`.creator config` — show the current setup
`.creator setmin <seconds>` — shortest video that auto-approves (default 10)
`.creator allowance` — this month's 500 Gold status
`.creator allowance queue` — queue this month now and ping the owner
`.creator allowance paid @user` — mark gold delivered (or `paid all`)
`.creator allowance amount <gold>` — change the monthly amount
`.creator allowance on|off` — toggle the monthly allowance
`.creator orders` — pending and recent shop purchases
`.creator double <12m|12h|1d|1w>` — double credits for ALL creators for that long (staff; `off` stops it, no arg shows status)
`.creator withdraw list` — gold withdrawal requests
`.creator withdraw accept <id>` — accept a gold withdrawal
`.creator withdraw cancel <id>` — cancel a gold withdrawal
`.creator withdraw modify <id> <amount>` — change a gold withdrawal
`.creator deliver <id>` — mark a purchase delivered
`.creator refund <id>` — refund a purchase and return credits
`.creator sync` — pull approved creator channels from the site
`.creator tutorialpanel [#channel]` — post the creator tutorial embed
`.creator commandchannel #channel` — dedicated creator command channel (posts the button panel there; `off` clears it)
`.creator panel [#channel]` — post the creator button panel and set that as the command channel
`.creator submissions` — latest submissions
`.creator approve <id>` — approve and award credits
`.creator reject <id> [reason]` — reject a submission
`.creator grant @user <credits>` — manual credit adjustment"""


async def cmd_creator(ctx, *, args: str = "") -> None:
    if ctx.guild is None:
        return
    parts = (args or "").strip().split()
    sub = parts[0].lower() if parts else ""
    rest = (args or "").strip()[len(sub):].strip() if sub else ""
    g = gdata(ctx.guild.id)

    if needs_command_channel(ctx, g):
        await _creator_redirect(ctx, g)
        return

    if sub in ("", "help"):
        em = bm.ui.embed("🎬 Creator rewards", HELP, "info",
                         footer="Wigglesworth • creator rewards")
        await ctx.reply(embed=em, mention_author=False)
        return

    if sub == "progress":
        if not isinstance(ctx.author, discord.Member):
            return
        await ctx.reply(embed=progress_embed(ctx.guild, g, ctx.author), mention_author=False)
        return

    if sub in ("double", "2x", "doublecredits", "boost"):
        if not is_staff(ctx.author):
            await ctx.reply("Only staff can start a double-credits event.",
                            mention_author=False)
            return
        arg = (rest.split()[0] if rest.split() else "").lower()
        usage = ("Usage: `.creator double <12m|12h|1d|1w>` to switch double "
                 "credits on for every creator, `.creator double off` to stop "
                 "it early, `.creator double` to check what's running.")
        if arg in ("", "status"):
            w = double_window(g)
            if w:
                ends = int(w["ends_at"])
                await ctx.reply(
                    f"🎉 **Double credits are ON** until <t:{ends}:F> "
                    f"(<t:{ends}:R>) — every approved video pays double. "
                    "Stop it early with `.creator double off`.",
                    mention_author=False)
            else:
                await ctx.reply(f"No double-credits event is running.\n{usage}",
                                mention_author=False)
            return
        if arg in ("off", "stop", "end"):
            if double_window(g):
                clear_double_window(g)
                save()
                await ctx.reply("🛑 Double credits turned **off** — approvals "
                                "pay normal credits again.", mention_author=False)
            else:
                await ctx.reply("No double-credits event is running.", mention_author=False)
            return
        secs = parse_duration(arg)
        if not secs:
            await ctx.reply(f"I couldn't read that length. {usage}",
                            mention_author=False)
            return
        w = set_double_window(g, secs, by=ctx.author)
        save()
        ends = int(w["ends_at"])
        text = (f"🎉 **Double credits ON for all creators!** Every approved video "
                f"pays **double credits** until <t:{ends}:F> (<t:{ends}:R>). "
                "Stop it early any time with `.creator double off`.")
        await ctx.reply(text, mention_author=False)
        announce_ch = await _public_announce_channel(ctx.guild)
        if announce_ch is not None and getattr(announce_ch, "id", None) != getattr(ctx.channel, "id", None):
            try:
                await announce_ch.send(text, allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException):
                pass
        return

    if sub in ("tutorial", "guide", "howto", "start"):
        await ctx.reply(embed=tutorial_embed(ctx.author), mention_author=False)
        return

    if sub == "tutorialpanel":
        if not is_staff(ctx.author):
            await ctx.reply("Only staff can post the tutorial panel.", mention_author=False)
            return
        target = ctx.channel
        mention_ids = re.findall(r"<#(\d+)>", rest or "")
        if mention_ids:
            found_ch = ctx.guild.get_channel(int(mention_ids[0]))
            if found_ch is not None:
                target = found_ch
        try:
            em = tutorial_embed(ctx.author)
            if hasattr(target, "send"):
                await target.send(embed=em, view=CreatorPanelView(), mention_author=False)
            else:  # pragma: no cover - exotic channels
                await ctx.reply(embed=em, mention_author=False)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await ctx.reply(f"I couldn't post the tutorial there: {exc}", mention_author=False)
            return
        await ctx.reply("Creator tutorial posted.", mention_author=False)
        return

    if sub == "unlink":
        creator = g["creators"].get(str(ctx.author.id), {})
        channels = linked_channels(creator)
        if not channels:
            await ctx.reply("You don't have a channel linked yet. "
                            "Run `.creator tutorial` and we'll fix that in 30 seconds.",
                            mention_author=False)
            return
        plat_arg = rest.split()[0] if rest.split() else ""
        plat = canonical_platform(plat_arg)
        if plat_arg and not plat:
            await ctx.reply(f"Unknown platform `{plat_arg}`. Linked platforms: "
                            + ", ".join(platform_label(p) for p in channels) + ".",
                            mention_author=False)
            return
        if plat and plat not in channels:
            await ctx.reply(f"You don't have a **{platform_label(plat)}** channel linked. "
                            "Linked: " + ", ".join(platform_label(p) for p in channels) + ".",
                            mention_author=False)
            return
        doc = g["creators"].setdefault(str(ctx.author.id), {})
        unlink_channel(doc, plat)
        save()
        remaining = linked_channels(doc)
        if plat:
            msg = f"Removed your **{platform_label(plat)}** link."
        else:
            msg = "Removed all your linked channels."
        if remaining:
            msg += (" Still linked: " + ", ".join(platform_label(p) for p in remaining) + ".")
        else:
            msg += " Link again any time with `.creator link @handle youtube`."
        await ctx.reply(msg, mention_author=False)
        return

    if sub == "link":
        creator_doc = g["creators"].get(str(ctx.author.id), {})
        if not rest:
            current = linked_channels(creator_doc)
            if current:
                lines = ["**Your linked channels:**"]
                lines += [f"✅ **{platform_label(p)}** — {e['url']}" for p, e in current.items()]
                lines.append("Change one by linking again, e.g. `.creator link @handle youtube`. "
                             "Remove one with `.creator unlink youtube` (all: `.creator unlink`).")
            else:
                lines = [
                    "**No channel linked yet.** Easiest way — handle + platform:",
                    "`.creator link @YourHandle youtube` (TikTok/Twitch/Kick/Instagram/X/Reddit work too)",
                    "Or paste your channel page link — `youtube.com/@you` is fine, `https://` optional.",
                    "Step-by-step: `.creator tutorial`",
                ]
            await ctx.reply("\n".join(lines), mention_author=False)
            return
        resolved = await resolve_channel_input(rest)
        if not resolved.get("ok"):
            if resolved.get("is_video"):
                await ctx.reply(
                    "That looks like a **video** link, not a channel — I couldn't find its channel "
                    "automatically. Open your channel page (tap your channel name on the video), "
                    "copy that link, or just use your `@handle`: "
                    "`.creator link @YourHandle youtube`. See `.creator tutorial`.",
                    mention_author=False)
            else:
                await ctx.reply(
                    f"I couldn't use that link. {resolved.get('error')}\n"
                    "Examples: `.creator link @YourHandle youtube` · "
                    "`.creator link @you tiktok` · `.creator link youtube.com/@you`",
                    mention_author=False)
            return
        creator = g["creators"].setdefault(str(ctx.author.id), {})
        entry = link_channel(creator, resolved)
        save()
        plat_label = platform_label(resolved["platform"])
        handle_txt = f" (`@{entry['handle']}`)" if entry.get("handle") else ""
        via = " Found the channel from that video link for you." if resolved.get("resolved_from_video") else ""
        await ctx.reply(
            f"✅ Linked your **{plat_label}** channel{handle_txt}: {entry['url']}{via}\n"
            "Now post a video in the submissions channel, or run `.creator submit <video link>`. "
            "Check credits any time with `.creator progress`.",
            mention_author=False)
        return

    if sub == "submit":
        url = extract_url(rest)
        if not url:
            await ctx.reply("Usage: `.creator submit <video link>`", mention_author=False)
            return
        if not has_creator_role(ctx.author, g):
            await ctx.reply("Only Content Creators can submit videos.", mention_author=False)
            return
        res = await process_submission(ctx.guild, ctx.author, url, None, g)
        if not res.get("ok"):
            await ctx.reply(f"Not submitted: {res.get('error')}", mention_author=False)
        elif res.get("auto"):
            await ctx.reply(f"Approved automatically ✅ `{res['id']}` — "
                            f"+{fmt_int(res.get('credits'))} credits.", mention_author=False)
        else:
            help_text = _link_help_text(res.get("checks") or {},
                                        g["creators"].get(str(ctx.author.id), {}))
            msg = f"Sent to staff review 🕵️ `{res['id']}`"
            reasons = res.get("reasons") or []
            if reasons:
                msg += "\nWhy: " + " ".join(f"• {r}" for r in reasons)
            if help_text:
                msg += f"\n**Fix:** {help_text}"
            await ctx.reply(msg, mention_author=False)
        return

    if sub == "shop":
        await ctx.reply(embed=shop_embed(g, ctx.author), view=ShopBuyView(), mention_author=False)
        return

    if sub == "withdrawgold":
        tail = rest.split()
        action = tail[0].lower() if tail else ""
        uid = str(ctx.author.id)
        available = pending_gold(g, uid)
        if action in ("status", "mine"):
            mine = withdrawals_for(g, uid)
            if not mine:
                await ctx.reply(
                    f"You have **{fmt_int(available)} Gold** available. "
                    "Run `.creator withdrawgold` to request some.", mention_author=False)
                return
            lines = [f"`{w['id']}` — **{fmt_int(w.get('amount'))} Gold** — {w.get('status')}"
                     for w in mine[:10]]
            lines.append(f"**Available:** {fmt_int(available)} Gold")
            await ctx.reply(embed=bm.ui.embed("🪙 Your gold withdrawals", "\n".join(lines),
                                              "gold"), mention_author=False)
            return
        if action in ("modify", "change"):
            w = latest_pending_withdrawal(g, uid)
            if w is None:
                await ctx.reply("You have no pending request to change.", mention_author=False)
                return
            try:
                amount = int(tail[1])
            except (IndexError, ValueError):
                await ctx.reply("Usage: `.creator withdrawgold modify <amount>`",
                                mention_author=False)
                return
            res = await modify_gold_withdrawal(ctx.guild, g, w, amount, ctx.author)
            await ctx.reply(res.get("error") or
                            f"Updated `{w['id']}` to **{fmt_int(w['amount'])} Gold**.",
                            mention_author=False)
            return
        if action in ("cancel", "deny"):
            w = latest_pending_withdrawal(g, uid)
            if w is None:
                await ctx.reply("You have no pending request to cancel.", mention_author=False)
                return
            res = await cancel_gold_withdrawal(ctx.guild, g, w, ctx.author)
            await ctx.reply(res.get("error") or
                            f"Cancelled `{w['id']}`. Your gold is available again.",
                            mention_author=False)
            return
        if not rest:
            if available <= 0:
                await ctx.reply(
                    "You have no gold available this month. Ask staff to queue allowances.",
                    mention_author=False)
                return
            await ctx.reply(
                f"You have **{fmt_int(available)} Gold** available. Press the button and "
                "type how much you want in-game. Nothing is deducted until the owner accepts.",
                view=WithdrawStartView(), mention_author=False)
            return
        try:
            amount = int(tail[0])
        except ValueError:
            await ctx.reply("Amount must be a number, or use the button.",
                            mention_author=False)
            return
        if amount <= 0:
            await ctx.reply("Amount must be greater than 0.", mention_author=False)
            return
        if available <= 0:
            await ctx.reply(
                "You have no gold available this month. Ask staff to queue allowances.",
                mention_author=False)
            return
        if amount > available:
            await ctx.reply(
                f"You only have **{fmt_int(available)} Gold** available to withdraw.",
                mention_author=False)
            return
        g.setdefault("pending_withdrawals", {})[uid] = {
            "amount": amount, "at": now_ts()}
        save()
        await ctx.reply(
            f"Confirm: withdraw **{fmt_int(amount)} Gold** from your pending allowance? "
            "The owner must still accept before anything is delivered or deducted.",
            view=WithdrawConfirmView(), mention_author=False)
        return

    if sub == "withdraw":
        if not can_fulfill(ctx.author, ctx.guild, g):
            await ctx.reply("Only staff or the reward owner can manage withdrawals.",
                            mention_author=False)
            return
        action = parts[1].lower() if len(parts) > 1 else "list"
        if action == "list":
            rows = sorted(g.get("withdrawals", {}).values(),
                          key=lambda w: w.get("requested_at") or "", reverse=True)[:10]
            if not rows:
                await ctx.reply("No gold withdrawal requests yet.", mention_author=False)
                return
            lines = [f"`{w.get('id')}` <@{w.get('user_id')}> — "
                     f"**{fmt_int(w.get('amount'))} Gold** — {w.get('status')}"
                     for w in rows]
            em = bm.ui.embed("🪙 Gold withdrawal requests", "\n".join(lines), "info",
                             footer="Wigglesworth • creator rewards • .creator withdraw")
            await ctx.reply(embed=em, mention_author=False)
            return
        wid = parts[2].upper() if len(parts) > 2 else ""
        w = find_withdrawal(g, wid)
        if w is None:
            await ctx.reply("Unknown request id. Use `.creator withdraw list`.",
                            mention_author=False)
            return
        if action == "accept":
            res = await fulfill_gold_withdrawal(ctx.guild, g, w, ctx.author)
        elif action == "cancel":
            res = await cancel_gold_withdrawal(ctx.guild, g, w, ctx.author)
        elif action == "modify":
            try:
                new_amount = int(parts[3])
            except (IndexError, ValueError):
                await ctx.reply("Usage: `.creator withdraw modify <id> <amount>`",
                                mention_author=False)
                return
            res = await modify_gold_withdrawal(ctx.guild, g, w, new_amount, ctx.author)
        else:
            await ctx.reply("Use `list`, `accept <id>`, `cancel <id>` or "
                            "`modify <id> <amount>`.", mention_author=False)
            return
        verb = {"accept": "Accepted", "cancel": "Cancelled",
                "modify": "Modified"}.get(action, action.title())
        await ctx.reply(res.get("error") or
                        f"{verb} `{wid}` — "
                        f"**{fmt_int(w.get('amount'))} Gold**.",
                        mention_author=False)
        return

    if sub in ("redeem", "buy"):
        if not isinstance(ctx.author, discord.Member):
            return
        if not rest:
            await ctx.reply("Usage: `.creator buy <1-7>` — see `.creator shop`. "
                            "Gift a drop with `.creator buy gift @user`.",
                            mention_author=False)
            return
        if not has_creator_role(ctx.author, g) and not is_staff(ctx.author):
            await ctx.reply("Only Content Creators can buy rewards.", mention_author=False)
            return
        key = rest.split()[0]
        recipient = None
        found = find_item(key)
        if found and found["id"] == "gift":
            mentions = [m for m in (getattr(ctx.message, "mentions", None) or [])
                        if getattr(m, "id", None) != ctx.author.id]
            if mentions:
                recipient = mentions[0]
            else:
                m = re.search(r"<@!?(\d+)>", rest) or re.search(r"\b\d{17,20}\b", rest)
                if m:
                    try:
                        recipient = ctx.guild.get_member(int(m.group(1)))
                    except (TypeError, ValueError, AttributeError):
                        recipient = None
            if recipient is None:
                await ctx.reply("Gift a Drop needs someone to gift it to — use "
                                "`.creator buy gift @user`.", mention_author=False)
                return
        res = await redeem(ctx.guild, ctx.author, key, recipient=recipient,
                           channel_id=getattr(getattr(ctx, "channel", None),
                                              "id", None))
        if res.get("ok"):
            red = res.get("redemption") or (g.get("redemptions") or {}).get(res["id"]) or {}
            ping = ("Owner has been pinged to deliver it."
                    if res.get("owner_notified") else
                    "Staff will follow up to deliver it.")
            # Also post where everyone can see it (public showcase channel).
            if red:
                await announce_purchase_publicly(
                    ctx.guild, red, res.get("balance"),
                    exclude_channel_id=getattr(ctx.channel, "id", None))
            await ctx.reply(
                f"{public_purchase_text(ctx.author, red, res.get('balance'))}\n{ping}",
                mention_author=False)
        else:
            await ctx.reply(res.get("error") or "Could not buy that reward.",
                            mention_author=False)
        return

    if sub == "leaderboard":
        await ctx.reply(embed=leaderboard_embed(ctx.guild, g), mention_author=False)
        return

    if sub in ("allowance", "allowances"):
        tail = rest.split()
        action = tail[0].lower() if tail else ""
        month = month_key()
        gold = allowance_gold(g)
        enabled = bool(g["settings"].get("allowance_enabled", True))
        staff = can_fulfill(ctx.author, ctx.guild, g)
        if action in ("", "status", "mine"):
            uid = str(ctx.author.id)
            rec = g.get("allowances", {}).get(uid) or {}
            mine = withdrawals_for(g, uid, month)
            waiting = [w for w in mine if w.get("status") == "pending"]
            delivered = [w for w in mine if w.get("status") == "fulfilled"]
            if rec.get("month") != month:
                state = "not queued yet"
            elif rec.get("status") == "paid":
                state = "paid ✅"
            else:
                state = "queued for the owner ⏳"
            lines = [
                f"**Your monthly gold:** {fmt_int(rec.get('gold') or gold)} Gold — {state}",
                f"**Available to withdraw:** {fmt_int(pending_gold(g, uid))} Gold",
                f"**Pending request:** "
                + (f"`{waiting[0]['id']}` — {fmt_int(waiting[0].get('amount'))} Gold "
                   "(change or cancel with `.creator withdrawgold modify|cancel`)"
                   if waiting else "none"),
                f"**Delivered this month:** "
                + (f"{fmt_int(sum(int(w.get('deducted_amount') or w.get('amount') or 0) for w in delivered))} Gold"
                   if delivered else "none"),
            ]
            if staff:
                records = allowance_month(g, month)
                pending = [r for r in records if r.get("status") == "pending"]
                paid = [r for r in records if r.get("status") == "paid"]
                lines += [
                    "", f"**All creators:** {fmt_int(gold)} Gold each · "
                    f"{'on ✅' if enabled else 'off ❌'} · "
                    f"{len(pending)} pending · {len(paid)} paid",
                ]
                if pending:
                    names = ", ".join(f"<@{r['user_id']}>" for r in pending[:15])
                    lines.append(f"**Waiting on owner:** {names}"
                                 + (f" +{len(pending) - 15} more" if len(pending) > 15 else ""))
            lines.append("Withdrawing is optional: `.creator withdrawgold <amount>`. "
                         "Nothing is deducted until the owner accepts.")
            em = bm.ui.embed("💰 Monthly creator gold", "\n".join(lines), "gold",
                             footer=f"Wigglesworth • creator rewards • {BUILD}")
            await ctx.reply(embed=em, mention_author=False)
            return
        if not staff:
            await ctx.reply("Staff only. Try `.creator allowance` to see your own gold.",
                            mention_author=False)
            return
        if action == "queue":
            new = queue_allowances(ctx.guild, g, month)
            if not new:
                why = "The allowance is off." if not enabled else "Everyone is already queued or paid this month."
                await ctx.reply(f"Nothing to queue. {why}", mention_author=False)
                return
            await notify_allowances(ctx.guild, g, new)
            await ctx.reply(f"Queued **{len(new)}** creator(s) for {fmt_int(gold)} Gold "
                            "each and pinged the owner.", mention_author=False)
            return
        if action == "paid":
            if len(tail) > 1 and tail[1].lower() == "all":
                changed = mark_all_allowances_paid(g, ctx.author.id, month)
                await ctx.reply(f"Marked **{changed}** allowance(s) paid for this month.",
                                mention_author=False)
                return
            targets = ctx.message.mentions if ctx.message else []
            if not targets and len(tail) > 1:
                uid = re.sub(r"\D", "", tail[1])
                member = ctx.guild.get_member(int(uid)) if uid else None
                targets = [member] if member else []
            if not targets:
                await ctx.reply("Usage: `.creator allowance paid @user` or "
                                "`.creator allowance paid all`", mention_author=False)
                return
            changed = sum(1 for user in targets
                          if mark_allowance_paid(g, user.id, ctx.author.id, month))
            await ctx.reply(f"Marked **{changed}** allowance(s) paid.", mention_author=False)
            return
        if action == "amount":
            digits = re.sub(r"\D", "", rest[len(tail[0]):])
            if not digits:
                await ctx.reply("Usage: `.creator allowance amount 500`", mention_author=False)
                return
            amount = max(0, min(int(digits), 1_000_000))
            g["settings"]["allowance_gold"] = amount
            if not save():
                await _save_failed(ctx)
                return
            await ctx.reply(f"Monthly gold is now **{fmt_int(amount)}**. "
                            "It applies to the next queued month.", mention_author=False)
            return
        if action in ("on", "off"):
            g["settings"]["allowance_enabled"] = action == "on"
            if not save():
                await _save_failed(ctx)
                return
            if action == "on":
                new = queue_allowances(ctx.guild, g, month)
                if new:
                    await notify_allowances(ctx.guild, g, new)
                    await ctx.reply(f"Monthly gold is **on** — queued {len(new)} creator(s) "
                                    "and pinged the owner.", mention_author=False)
                    return
            await ctx.reply(f"Monthly gold is **{action}**.", mention_author=False)
            return
        await ctx.reply("Usage: `.creator allowance [status|queue|paid @user|paid all|"
                        "amount 500|on|off]`", mention_author=False)
        return

    # ---- staff-only below ----
    if not is_staff(ctx.author):
        await ctx.reply("Staff only. Try `.creator progress` or `.creator shop`.", mention_author=False)
        return

    if sub in ("panel", "commandpanel"):
        target = ctx.channel
        mention_ids = re.findall(r"<#(\d+)>", rest or "")
        if mention_ids:
            found_ch = ctx.guild.get_channel(int(mention_ids[0]))
            if found_ch is not None:
                target = found_ch
        if target is None or not hasattr(target, "send"):
            await ctx.reply("Usage: `.creator panel [#channel]`", mention_author=False)
            return
        sent = await _send(target, embed=panel_embed(ctx.guild, g),
                           view=CreatorPanelView())
        if sent is None:
            await ctx.reply(f"I couldn't post the panel in <#{target.id}> — check my "
                            "View Channel / Send Messages permissions there.",
                            mention_author=False)
            return
        g["settings"]["command_channel"] = target.id
        if not save():
            await _save_failed(ctx)
            return
        await ctx.reply(f"Creator panel posted in <#{target.id}> and set as the "
                        "creator command channel. Creator commands used elsewhere "
                        "will point people there.", mention_author=False)
        return

    if sub in ("commandchannel", "cmdchannel", "commandschannel", "commands"):
        if rest.strip().lower() in ("off", "clear", "none", "disable", "0"):
            g["settings"]["command_channel"] = 0
            if not save():
                await _save_failed(ctx)
                return
            await ctx.reply("Creator command channel cleared — creator commands "
                            "work everywhere again.", mention_author=False)
            return
        m = re.search(r"<#(\d+)>", rest)
        mentions = getattr(ctx.message, "channel_mentions", None) or []
        ch = mentions[0] if mentions else None
        cid = int(m.group(1)) if m else (ch.id if ch else 0)
        if not cid and rest.strip().isdigit():
            cid = int(rest.strip())
        if not cid:
            await ctx.reply("Usage: `.creator commandchannel #channel` "
                            "(or `.creator commandchannel off` to clear it)",
                            mention_author=False)
            return
        g["settings"]["command_channel"] = cid
        if not save():
            await _save_failed(ctx)
            return
        target = ctx.guild.get_channel(cid)
        note = ""
        if target is not None and hasattr(target, "send"):
            sent = await _send(target, embed=panel_embed(ctx.guild, g),
                               view=CreatorPanelView())
            note = (" Panel posted there." if sent is not None else
                    " I couldn't post the panel there — check my permissions "
                    "(View Channel / Send Messages).")
        await ctx.reply(f"Creator command channel set to <#{cid}>.{note} Creator "
                        "commands used outside it will point people there.",
                        mention_author=False)
        return

    if sub in ("submitchannel", "reviewchannel", "approvedchannel"):
        m = re.search(r"<#(\d+)>", rest)
        ch = ctx.message.channel_mentions[0] if ctx.message.channel_mentions else None
        cid = int(m.group(1)) if m else (ch.id if ch else 0)
        if not cid:
            await ctx.reply(f"Usage: `.creator {sub} #channel`", mention_author=False)
            return
        key = {"submitchannel": "submissions_channel", "reviewchannel": "review_channel",
               "approvedchannel": "approved_channel"}[sub]
        g["settings"][key] = cid
        if not save():
            await _save_failed(ctx)
            return
        await ctx.reply(f"Set **{sub}** to <#{cid}>.", mention_author=False)
        return

    if sub in ("config", "settings", "setup"):
        s = g["settings"]

        def _ch(key):
            cid = int(s.get(key) or 0)
            return f"<#{cid}>" if cid else "❌ not set"

        subch = ctx.guild.get_channel(int(s.get("submissions_channel") or 0))
        kind = ""
        if subch is not None:
            kind = " (forum ✅)" if type(subch).__name__ == "ForumChannel" else " (text channel)"
        role = ctx.guild.get_role(int(s.get("role_id") or 0))
        lines = [
            f"**Submissions:** {_ch('submissions_channel')}{kind}",
            f"**Review:** {_ch('review_channel')}",
            f"**Showcase:** {_ch('approved_channel')}",
            f"**Command channel:** {_ch('command_channel')}",
            f"**Creator role:** {role.mention if role else '❌ not set'}",
            f"**Reward owner:** {('<@' + str(s.get('owner_id')) + '>') if s.get('owner_id') else 'OWNER_IDS / server owner'}",
            f"**Minimum length:** {s.get('min_seconds', 10)}s",
            f"**Auto-approve:** {'on' if s.get('auto_approve', True) else 'off'}",
            f"**Monthly gold:** {fmt_int(allowance_gold(g))} Gold — "
            f"{'on' if s.get('allowance_enabled', True) else 'off'}",
        ]
        st = persistence_status()
        saved = datetime.fromtimestamp(st["last_saved"]).strftime("%Y-%m-%d %H:%M") \
            if st.get("last_saved") else "never"
        lines.append(f"**Saved:** {saved} UTC · "
                     f"{'OK' if st.get('error') in ('', 'none') else st.get('error')}")
        missing = [n for n, k in (("submitchannel", "submissions_channel"),
                                  ("reviewchannel", "review_channel"),
                                  ("approvedchannel", "approved_channel"),
                                  ("setrole", "role_id")) if not s.get(k)]
        if missing:
            lines.append("**Still needed:** " + " · ".join(f"`.creator {m}`" for m in missing))
        em = bm.ui.embed("⚙️ Creator setup", "\n".join(lines), "info",
                         footer=f"Wigglesworth • creator rewards • {BUILD}")
        await ctx.reply(embed=em, mention_author=False)
        return

    if sub == "setrole":
        role = ctx.message.role_mentions[0] if ctx.message.role_mentions else None
        if role is None and rest.isdigit():
            role = ctx.guild.get_role(int(rest))
        if role is None:
            await ctx.reply("Usage: `.creator setrole @Content Creator`", mention_author=False)
            return
        g["settings"]["role_id"] = role.id
        if not save():
            await _save_failed(ctx)
            return
        await ctx.reply(f"Creator role set to **{role.name}**.", mention_author=False)
        return

    if sub == "owner":
        if rest.lower() in ("clear", "none", "0"):
            g["settings"]["owner_id"] = 0
            if not save():
                await _save_failed(ctx)
                return
            await ctx.reply("Reward owner cleared — purchases ping OWNER_IDS / the server owner.",
                            mention_author=False)
            return
        member = (ctx.message.mentions[0] if ctx.message and ctx.message.mentions
                  else None)
        if member is None and rest.isdigit():
            member = ctx.guild.get_member(int(rest))
        if member is None:
            current = owner_ids(ctx.guild, g)
            who = ", ".join(f"<@{uid}>" for uid in current) or "not set"
            await ctx.reply(f"Reward owner: {who}. Set one with `.creator owner @user`.",
                            mention_author=False)
            return
        g["settings"]["owner_id"] = member.id
        if not save():
            await _save_failed(ctx)
            return
        await ctx.reply(f"Shop purchases and monthly gold will ping {member.mention}.",
                        mention_author=False)
        return

    if sub == "setmin":
        if not rest.isdigit():
            await ctx.reply("Usage: `.creator setmin <seconds>` (default 10)", mention_author=False)
            return
        secs = max(1, min(int(rest), 3600))
        g["settings"]["min_seconds"] = secs
        g["settings"]["min_seconds_custom"] = True
        if not save():
            await _save_failed(ctx)
            return
        await ctx.reply(f"Videos must now be at least **{secs}s** to auto-approve. "
                        "Shorter ones go to staff review.", mention_author=False)
        return

    if sub in ("orders", "purchases"):
        rows = sorted(g["redemptions"].values(),
                      key=lambda r: r.get("created_at") or 0, reverse=True)[:10]
        if not rows:
            await ctx.reply("No shop purchases yet.", mention_author=False)
            return
        lines = []
        for r in rows:
            line = (f"`{r.get('id')}` <@{r.get('user_id')}> — **{r.get('name')}** — "
                    f"{r.get('status')} — {fmt_int(r.get('price'))} credits")
            if r.get("item") == "gift" and r.get("recipient_id"):
                line += f" → <@{r.get('recipient_id')}>"
            won = r.get("cosmetic") or r.get("wheel_prize") or ""
            if r.get("item") in ("wheel", "gift") and won:
                line += f" · 🎁 **{won}**"
            if r.get("item") == "reroll" and won:
                line += f" · 🎲 **{r.get('old_cosmetic')}** → **{won}**"
            if r.get("item") == "gold":
                line += f" · 🪙 **{fmt_int(r.get('gold_amount') or 100)} Gold**"
            due = delivery_due_text(r)
            if due:
                line += f" · {due}"
            lines.append(line)
        em = bm.ui.embed("🛍️ Creator orders", "\n".join(lines), "info",
                         footer="Wigglesworth • creator rewards • .creator orders")
        await ctx.reply(embed=em, mention_author=False)
        return

    if sub in ("deliver", "refund"):
        rid = rest.split()[0].upper() if rest else ""
        red = find_redemption(g, rid)
        if red is None:
            await ctx.reply("Unknown order id. Use `.creator orders`.", mention_author=False)
            return
        if sub == "deliver":
            res = await fulfill_redemption(ctx.guild, g, red, ctx.author)
        else:
            res = await refund_redemption(ctx.guild, g, red, ctx.author)
        if res.get("ok"):
            if sub == "deliver":
                await ctx.reply(f"Delivered `{rid}` ✅", mention_author=False)
            else:
                await ctx.reply(f"Refunded `{rid}` — buyer now has "
                                f"{fmt_int(res.get('balance'))} credits.", mention_author=False)
        else:
            await ctx.reply(res.get("error") or "Could not update the order.",
                            mention_author=False)
        return

    if sub == "sync":
        res = await sync_site(ctx.bot, force=True)
        if res.get("ok"):
            await ctx.reply(f"Site sync complete — linked {res.get('linked', 0)} creator channel(s) "
                            f"from {res.get('approved', 0)} approved application(s).", mention_author=False)
        else:
            await ctx.reply(f"Site sync failed: {res.get('error')}. "
                            "Creators can still use `.creator link <url>`.", mention_author=False)
        return

    if sub == "submissions":
        rows = sorted(g["submissions"].values(), key=lambda s: s.get("created_at") or 0, reverse=True)[:10]
        if not rows:
            await ctx.reply("No submissions yet.", mention_author=False)
            return
        lines = [f"`{s['id']}` <@{s['user_id']}> — **{s.get('status')}** — {str(s.get('title') or s.get('url'))[:60]}"
                 for s in rows]
        em = bm.ui.embed("🎬 Latest creator submissions", "\n".join(lines), "info",
                         footer="Wigglesworth • creator rewards")
        await ctx.reply(embed=em, mention_author=False)
        return

    if sub in ("approve", "reject"):
        sid = rest.split()[0].upper() if rest else ""
        target = g["submissions"].get(sid)
        if not target:
            await ctx.reply("Unknown submission id. Use `.creator submissions`.", mention_author=False)
            return
        if sub == "approve":
            res = await approve_submission(ctx.guild, target, ctx.author, source="command")
            if res.get("ok"):
                await ctx.reply(f"Approved `{sid}` — +{fmt_int(res.get('credits'))} credits.",
                                mention_author=False)
            else:
                await ctx.reply(res.get("error") or "Could not approve.", mention_author=False)
        else:
            reason = rest[len(sid):].strip() or "Rejected by staff."
            res = await reject_submission(ctx.guild, target, ctx.author, reason, source="command")
            if res.get("ok"):
                await ctx.reply(f"Rejected `{sid}`.", mention_author=False)
            else:
                await ctx.reply(res.get("error") or "Could not reject.", mention_author=False)
        return

    if sub == "grant":
        if not ctx.message.mentions or len(parts) < 3:
            await ctx.reply("Usage: `.creator grant @user 100`", mention_author=False)
            return
        user = ctx.message.mentions[0]
        try:
            amount = int(parts[-1])
        except ValueError:
            await ctx.reply("Credits must be a number.", mention_author=False)
            return
        bal = add_credits(g, user.id, amount, "staff adjustment", by=ctx.author.id)
        save()
        await ctx.reply(f"{user.mention} now has {fmt_int(bal)} credits.", mention_author=False)
        return

    await ctx.reply(f"Unknown subcommand. Use `.creator help`. (build {BUILD})",
                    mention_author=False)


# ---------- setup ----------

def setup(bot_module) -> None:
    global bm, _bot, PREFIX
    bm = bot_module
    _bot = bm.bot
    PREFIX = getattr(bm, "PREFIX", ".") or "."
    if getattr(_bot, "_creator_ready", False):
        return
    _bot._creator_ready = True
    load()
    _bot.add_view(ReviewView())
    _bot.add_view(RedeemView())
    _bot.add_view(ShopBuyView())
    _bot.add_view(GoldWithdrawalView())
    _bot.add_view(CreatorWithdrawalView())
    _bot.add_view(WithdrawStartView())
    _bot.add_view(CreatorPanelView())
    try:
        if not getattr(_bot, "_creator_allowance_task", None):
            _bot._creator_allowance_task = asyncio.create_task(_allowance_loop())
    except RuntimeError:
        pass
    print(f"[creator] loaded build {BUILD} (shop buttons, owner pings, monthly gold, withdrawals)")
    b = _bot

    async def _router(ctx, *, args: str = ""):
        await cmd_creator(ctx, args=args)
    _router.__name__ = "cmd_creator"
    b.command(name="creator")(_router)
