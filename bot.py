"""Anti-raid Discord bot (discord.py) — join-spam detection + auto-lockdown."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
import aiohttp
import security
import community
import stats
import ui
import staff_tools
import holiday
import voice_tts
import creator
import quest_rules

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "")
PREFIX = os.getenv("COMMAND_PREFIX", ".")
def _owner_ids() -> set[int]:
    raw = (os.getenv("OWNER_IDS", "") or "") + "," + (os.getenv("OWNER_ID", "") or "")
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit() and int(part) != 0:
            ids.add(int(part))
    return ids


OWNER_IDS = _owner_ids()
bot_enabled = True

BASE_DIR = Path(__file__).parent
# Persistent data dir: set DATA_DIR=/app/data on Railway + attach a Volume there,
# otherwise redeploys wipe guild_config.json/xp.json (settings "forget" themselves).
DATA_DIR = Path(os.getenv("DATA_DIR", "") or BASE_DIR)
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
DATA_FILE = DATA_DIR / "guild_config.json"
XP_FILE = DATA_DIR / "xp.json"
AFK_FILE = DATA_DIR / "afk.json"
RR_FILE = DATA_DIR / "rolemenus.json"
WARN_FILE = DATA_DIR / "warnings.json"
TICKET_FILE = DATA_DIR / "tickets.json"


def _load_tickets() -> dict:
    if TICKET_FILE.exists():
        try:
            d = json.loads(TICKET_FILE.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _save_tickets() -> None:
    try:
        TICKET_FILE.write_text(json.dumps(ticket_data, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"[tickets] save failed: {exc}")


ticket_data: dict = _load_tickets()

# persistent per-user message counters (messages.json) — batched writes
stats.configure(DATA_DIR)


def _load_rr() -> dict:
    if RR_FILE.exists():
        try:
            return json.loads(RR_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def _save_rr(data: dict) -> None:
    RR_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


rr_data: dict = _load_rr()  # guild -> [{channel, message, roles[]}]


def _load_warns() -> dict:
    if WARN_FILE.exists():
        try:
            return json.loads(WARN_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def _save_warns() -> None:
    WARN_FILE.write_text(json.dumps(warn_data, indent=2), encoding="utf-8")


warn_data: dict = _load_warns()  # guild -> {"seq": int, "items": [...]}


def _load_afk() -> dict:
    if AFK_FILE.exists():
        try:
            return json.loads(AFK_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def _save_afk(data: dict) -> None:
    AFK_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


afk_data: dict[str, dict[str, dict]] = _load_afk()  # guild -> user -> {reason, since}


def afk_since_ago(since: float) -> str:
    s = int(time.time() - since)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"

# ---------- XP / leveling ----------
# Defaults: 15–25 XP per qualifying message, one XP gain per 60s per member.
# Everything is tunable per server with `.xpconfig` (Admin).
XP_MIN, XP_MAX = 15, 25
XP_COOLDOWN_S = 60
XP_MIN_LENGTH = 4


def xp_settings(cfg: dict) -> tuple[int, int, int, int]:
    """(min, max, cooldown_s, min_chars) from guild config, clamped to safe ranges."""
    lo = max(1, min(100, int(cfg.get("xp_min", XP_MIN))))
    hi = max(lo, min(500, int(cfg.get("xp_max", XP_MAX))))
    cd = max(10, min(3600, int(cfg.get("xp_cooldown_seconds", XP_COOLDOWN_S))))
    ml = max(1, min(200, int(cfg.get("xp_min_length", XP_MIN_LENGTH))))
    return lo, hi, cd, ml


def _load_xp() -> dict:
    if XP_FILE.exists():
        try:
            return json.loads(XP_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def _save_xp(data: dict) -> None:
    XP_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


EVENTS_FILE = DATA_DIR / "events.json"
EVENTS_CAP = 20000
try:
    _ev = json.loads(EVENTS_FILE.read_text(encoding="utf-8")) if EVENTS_FILE.exists() else []
    events_data: list = _ev if isinstance(_ev, list) else []
except (json.JSONDecodeError, OSError):
    events_data = []


def track(guild_id, kind: str, **kw) -> None:
    """Append one analytics event (in-memory; flushed every 60s)."""
    try:
        events_data.append({"t": time.time(), "g": str(guild_id), "k": kind, **kw})
        if len(events_data) > EVENTS_CAP:
            del events_data[:-EVENTS_CAP]
    except Exception:
        pass


@tasks.loop(seconds=60)
async def events_flush_loop() -> None:
    try:
        EVENTS_FILE.write_text(json.dumps(events_data), encoding="utf-8")
    except OSError:
        pass
    stats.flush()  # persist batched message counters


xp_data: dict[str, dict[str, dict]] = _load_xp()  # guild_id -> user_id -> {xp, last}


def xp_level(xp: int) -> int:
    return int((max(xp, 0) / 100) ** 0.5)


def xp_for_level(level: int) -> int:
    return 100 * level * level


def award_xp(guild_id: int, user_id: int, cfg: dict | None = None) -> tuple[int, int, bool]:
    """Add XP if the member's cooldown passed. Returns (xp, level, leveled_up).

    Callers gate on message quality (min length, not a command, not during a
    raid) — this function only handles the cooldown + random gain so that XP
    cannot be farmed faster than the configured pace.
    """
    now = time.time()
    if cfg is None:
        cfg = get_config(guild_id)
    lo, hi, cooldown, _ = xp_settings(cfg)
    g = xp_data.setdefault(str(guild_id), {})
    entry = g.setdefault(str(user_id), {"xp": 0, "last": 0})
    if now - float(entry.get("last", 0)) < cooldown:
        return int(entry["xp"]), xp_level(int(entry["xp"])), False
    old_level = xp_level(int(entry["xp"]))
    gained = random.randint(lo, hi)
    entry["xp"] = int(entry["xp"]) + gained
    entry["last"] = now
    _save_xp(xp_data)
    track(guild_id, "xp", u=str(user_id), amt=gained)
    new_level = xp_level(int(entry["xp"]))
    return int(entry["xp"]), new_level, new_level > old_level


def xp_board(guild_id: int) -> list[tuple[str, int]]:
    """[(user_id_str, xp)] for a guild, highest first."""
    return sorted(
        ((uid, int(e.get("xp", 0))) for uid, e in xp_data.get(str(guild_id), {}).items()),
        key=lambda kv: kv[1], reverse=True,
    )


def xp_rank(guild_id: int, user_id: int) -> tuple[int | None, int]:
    """(rank, tracked_count) — rank is None when the user has no XP entry."""
    uid = str(user_id)
    board = xp_board(guild_id)
    for i, (other, _) in enumerate(board, start=1):
        if other == uid:
            return i, len(board)
    return None, len(board)


async def send_levelup(message: discord.Message, cfg: dict, level: int, xp: int) -> None:
    """Celebrate a level-up with the standard XP card (optionally elsewhere)."""
    base, nxt = xp_for_level(level), xp_for_level(level + 1)
    em = ui.levelup_embed(
        name=getattr(message.author, "display_name", str(message.author)),
        avatar=message.author.display_avatar.url if getattr(message.author, "display_avatar", None) else None,
        level=level, xp=xp, base=base, nxt=nxt, guild_name=message.guild.name,
    )
    channel = message.guild.get_channel(cfg.get("levelup_channel_id") or 0) or message.channel
    try:
        await channel.send(content=message.author.mention, embed=em,
                           allowed_mentions=discord.AllowedMentions(users=True))
    except (discord.Forbidden, discord.HTTPException):
        pass

DEFAULT_GUILD_CONFIG = {
    "join_threshold_count": 5,      # N joins ...
    "join_threshold_seconds": 15,   # ... within M seconds = raid
    "new_account_age_days": 7,      # accounts younger than this are suspicious
    "raid_action": "ban",           # kick | ban | timeout | none (followers)
    "timeout_duration_minutes": 10,
    "lockdown_duration_minutes": 10,  # 0 = stay locked until !unlock
    "log_channel_id": None,
    "whitelisted_user_ids": [],
    "whitelisted_role_ids": [],
    "moderator_user_ids": [],   # extra users allowed to use .ban/.kick/.mute
    "automod_invites": True,    # delete discord invites (top raid vector)
    "automod_links": False,     # delete all links
    "automod_max_mentions": 5,  # more mentions = delete + strike
    "automod_spam": True,       # 4+ repeats in 30s = delete + strike
    "automod_caps": True,       # >70% caps (10+ chars) = delete
    "automod_emoji": True,      # 8+ emojis = delete
    "automod_max_emoji": 8,
    "automod_words": [],        # banned words/phrases (lowercase match)
    # --- message-raid guard (flood / spam / webhook attacks) ---
    "msgraid_enabled": True,
    "msgraid_count": 8,          # N messages ...
    "msgraid_seconds": 5,        # ... within M seconds = message raid
    "msgraid_action": "lockdown",  # lockdown | timeout | none
    "msgraid_purge": True,       # wipe the offender's recent messages
    "msgraid_webhook_delete": True,  # auto-delete a flooding webhook
    "webhook_watch": True,       # alert on every webhook create/edit/delete
    # --- warning system (staff tooling) ---
    "warn_mute_at": 3,           # 3 active warns -> timeout (0 = off)
    "warn_kick_at": 7,           # 7 active warns -> kick (0 = off)
    "warn_ban_at": 0,            # 0 = never auto-ban
    "warn_expiry_days": 30,      # warns expire after N days (0 = never)
    "warn_allowed_role_ids": [],  # extra roles that may warn
    "warn_allowed_user_ids": [],  # extra users that may warn
    "link_allowed_channels": [],  # links+invites allowed here (partners)
    "lobby_channel_id": None,   # join-to-create voice channel
    "chat_channel_id": None,    # bot chat only here when set
    "bot_mood": "chill",
    "autoreact": True,
    "chat_enabled": True,
    "qotd_channel_id": None,
    "voice_auto": False,        # speak AI replies aloud when sitting in VC
    "tts_voice": "aria",        # Edge TTS voice key (see voice_tts.VOICE_META)
    "tts_rate": 0,              # TTS speed percent, -50..100
    "tts_pitch": 0,             # TTS pitch Hz, -50..50
    "tts_gain": 100,            # TTS volume percent, 0..100
    "verify_channel_id": None,
    "verified_role_id": None,
    "verify_enabled": False,
    "abuse_role_id": None,      # role pinged by .abuse (steal-a-brainrot admin abuse)
    "abuse_channel_id": None,   # channel the abuse ping goes to (blank = where used)
    # --- Discord ticket system ---
    "ticket_enabled": True,
    "ticket_channel_id": None,   # where ticket threads are created + panel is posted
    "ticket_staff_role_id": None,  # staff role added to new ticket threads
    "ticket_opener_role_id": None,  # role ticket openers carry (granted thread-send)
    "ticket_log_channel_id": None,  # transcripts posted here on close
    "ticket_cooldown_seconds": 60,  # min wait after a ticket closes before opening another
    # --- staff directory (custom team listing) ---
    "staffdir_channel_id": None,
    "staffdir_message_id": None,
    "staffdir_title": None,       # blank = "<server> | Staff Directory"
    "staffdir_intro": None,
    "staffdir_banner_url": None,
    "staffdir_sections": [],      # [{role_id, description, member_ids}]
    "staffdir_auto": False,       # opt-in: auto-refresh when roles/joins/leaves change
    "welcome_channel_id": None,
    "goodbye_channel_id": None,
    # --- leveling (additive; old installs merge these automatically)
    "xp_min": 15,               # XP per qualifying message (min)
    "xp_max": 25,               # XP per qualifying message (max)
    "xp_cooldown_seconds": 60,  # one XP gain per member per N seconds
    "xp_min_length": 4,         # messages shorter than this earn nothing
    "xp_ignore_commands": True, # bot commands don't earn XP (anti-farm)
    "levelup_channel_id": None, # announce level-ups here (blank = current channel)
    # --- security expansion (additive; old installs merge these automatically)
    "antinuke_enabled": False,
    "antinuke_window": 60,        # seconds per burst window
    "antinuke_chandel": 3,        # max channel deletes / window
    "antinuke_chancr": 3,         # max channel creates / window
    "antinuke_roledel": 3,        # max role deletes / window
    "antinuke_rolecr": 3,         # max role creates / window
    "antinuke_ban": 4,            # max bans / window
    "antinuke_kick": 5,           # max kicks / window
    "antinuke_webhook": 2,        # max webhook changes / window
    "antinuke_perm": 3,           # max permission changes / window
    "antinuke_sensitivity": 2,    # 1 = alert only, 2+ = quarantine when actor confirmed
    "sec_auto_strip": False,      # quarantine (strip roles below bot) on confirmed nuke
    "sec_alert_channel": None,    # reserved; alerts use log channel w/ fallbacks
    "permwatch_enabled": True,
    "permwatch_admin_only": True,  # only admin/manage_* grants alert
    "phish_enabled": True,
    "phish_trusted": [],          # exact/suffix domains never flagged
    "phish_blocked": [],          # exact/suffix domains always blocked
    "phish_rep_enabled": False,   # external reputation (needs PHISH_REP_URL env)
    # --- community expansion (additive; old installs merge these automatically)
    "suggest_channel_id": None,   # suggestions publish here
    "wizard_done": [],            # setup-wizard completed step ids
    # NOTE: the raid initiator is ALWAYS banned, regardless of raid_action.
}

VALID_ACTIONS = {"kick", "ban", "timeout", "none"}


BRAND = ui.PALETTE


def E(title: str, desc: str = "", kind: str = "info") -> discord.Embed:
    """Standard Wigglesworth embed — delegates to the ui design system."""
    return ui.embed(title, desc, kind)


# ---------- config persistence ----------

_CONFIG_STORE = None


def _config_store():
    """Shared store for guild config (server-side, never browser state)."""
    global _CONFIG_STORE
    if _CONFIG_STORE is None:
        try:
            import shared_store
            _CONFIG_STORE = shared_store.SharedStore(DATA_FILE)
        except ImportError:
            _CONFIG_STORE = None
    return _CONFIG_STORE


def load_all_configs() -> dict:
    store = _config_store()
    if store is not None:
        return store.load({})
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_all_configs(data: dict) -> bool:
    """Persist to the server / shared store. False means nothing was saved."""
    store = _config_store()
    if store is not None:
        ok = store.save(data)
        if not ok:
            print(f"[config] save failed: {store.status()['error']}")
        return ok
    try:
        DATA_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return True
    except OSError as exc:
        print(f"[config] save failed: {type(exc).__name__}: {exc}")
        return False


configs: dict[str, dict] = load_all_configs()


def get_config(guild_id: int) -> dict:
    # Pick up saves made by another instance sharing the store/volume.
    store = _config_store()
    if store is not None and store.has_changed():
        fresh = store.load({})
        if isinstance(fresh, dict) and fresh is not configs:
            configs.clear()
            configs.update(fresh)
    cfg = {**DEFAULT_GUILD_CONFIG}
    saved = configs.get(str(guild_id), {})
    cfg.update(saved)
    return cfg


def update_config(guild_id: int, **kwargs) -> dict:
    gid = str(guild_id)
    previous = dict(configs.get(gid, {}))
    proposed = dict(previous)
    proposed.update(kwargs)
    configs[gid] = proposed
    if not save_all_configs(configs):
        # Never show a value that was not actually persisted.
        configs[gid] = previous
        err = _config_store().status()["error"] if _config_store() else "save failed"
        raise RuntimeError(err)
    return get_config(guild_id)


# ---------- bot setup ----------

intents = discord.Intents.default()
intents.guilds = True
intents.members = True          # PRIVILEGED — enable in Developer Portal
intents.messages = True
intents.message_content = True  # PRIVILEGED — needed for ! prefix commands
intents.voice_states = True     # VC join/moderation

bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)

# runtime state
join_times: dict[int, deque] = defaultdict(deque)   # guild_id -> deque[datetime]
raid_active: dict[int, bool] = defaultdict(bool)
raid_pending: dict[int, dict] = {}                  # guild_id -> alert awaiting .raid_yes/.raid_no
RAID_CONFIRM_TIMEOUT_S = 300                        # alert auto-expires after 5 minutes
raid_lock_task: dict[int, asyncio.Task] = {}
previous_verification: dict[int, discord.VerificationLevel] = {}
perm_snapshot: dict[int, dict[int, tuple[int, int]]] = {}  # guild -> channel -> (@everyone allow, deny)
invite_cache: dict[int, dict[str, int]] = {}        # guild_id -> {invite_code: uses}
join_invite: dict[int, dict[int, str]] = defaultdict(dict)  # guild_id -> {member_id: invite_code}
invite_inviter: dict[str, int] = {}                 # invite_code -> inviter user id

# message-raid guard state
msg_track: dict[int, dict[str, deque]] = defaultdict(lambda: defaultdict(deque))
msg_cooldown: dict[int, dict[str, float]] = defaultdict(dict)
msg_raid_state: dict[int, dict] = {}                # guild -> last flood summary
MSG_RAID_COOLDOWN_S = 90


def is_whitelisted(member: discord.Member, cfg: dict) -> bool:
    if member.id in cfg.get("whitelisted_user_ids", []):
        return True
    wl_roles = set(cfg.get("whitelisted_role_ids", []))
    if wl_roles and any(r.id in wl_roles for r in member.roles):
        return True
    # never punish admins / mods during auto-punish
    if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
        return True
    return False


def account_age_days(member: discord.Member) -> float:
    created = member.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - created).total_seconds() / 86400


async def send_log(guild: discord.Guild, message: str, embed: discord.Embed | None = None,
                   event: str | None = None, allowed_mentions=None) -> None:
    cfg = get_config(guild.id)
    if event:
        track(guild.id, "mod", action=event)
    channel = None
    if cfg.get("log_channel_id"):
        channel = guild.get_channel(cfg["log_channel_id"])
    if channel is None:
        channel = guild.system_channel
    if channel is None:
        # fall back to first writable text channel
        for ch in guild.text_channels:
            if ch.permissions_for(guild.me).send_messages:
                channel = ch
                break
    if channel is None:
        return
    try:
        if embed:
            await channel.send(message, embed=embed, allowed_mentions=allowed_mentions)
        else:
            await channel.send(message, allowed_mentions=allowed_mentions)
    except discord.Forbidden:
        pass


# ---------- invite tracking (to find the raid initiator) ----------

async def cache_guild_invites(guild: discord.Guild) -> None:
    """Snapshot invite uses + inviters so we can tell which invite raiders used."""
    try:
        invites = await guild.invites()
    except (discord.Forbidden, discord.HTTPException):
        invite_cache[guild.id] = {}
        return
    snapshot: dict[str, int] = {}
    for inv in invites:
        snapshot[inv.code] = inv.uses or 0
        if inv.inviter:
            invite_inviter[inv.code] = inv.inviter.id
    invite_cache[guild.id] = snapshot


def find_used_invite(guild: discord.Guild, fresh_invites: list[discord.Invite]) -> str | None:
    """Compare fresh invites against the snapshot; return the code whose uses went up."""
    old = invite_cache.get(guild.id, {})
    for inv in fresh_invites:
        if (inv.uses or 0) > old.get(inv.code, 0):
            if inv.inviter:
                invite_inviter[inv.code] = inv.inviter.id
            return inv.code
    return None


def identify_initiator(
    guild: discord.Guild, recent_members: list[discord.Member]
) -> tuple[discord.Member | None, str]:
    """Return (initiator_member, reason).

    Priority:
    1. The inviter whose invite was used by the most recent joiners (insider/recruiter).
    2. Otherwise the first joiner in the burst (raid leader).
    """
    if not recent_members:
        return None, "no members"
    # count which invite code the burst used
    counts: dict[str, int] = defaultdict(int)
    members_by_invite: dict[str, list[discord.Member]] = defaultdict(list)
    for m in recent_members:
        code = join_invite.get(guild.id, {}).get(m.id)
        if code:
            counts[code] += 1
            members_by_invite[code].append(m)
    if counts:
        top_code = max(counts, key=lambda c: counts[c])
        inviter_id = invite_inviter.get(top_code)
        if inviter_id:
            inviter_member = guild.get_member(inviter_id)
            if inviter_member and not inviter_member.bot:
                return inviter_member, (
                    f"created invite `{top_code}` used by "
                    f"{counts[top_code]}/{len(recent_members)} raiders"
                )
        # inviter left or not in guild — first user of that invite is the leader
        if members_by_invite[top_code]:
            return members_by_invite[top_code][0], (
                f"first to use raid invite `{top_code}` "
                f"({counts[top_code]} joiners shared it)"
            )
    # fallback: earliest joiner in the burst started it
    return recent_members[0], "first joiner in the mass-join burst"


# ---------- invite credit (persistent, used by giveaway requirements) ----------

INVITE_CREDIT_FILE = DATA_DIR / "invite_credits.json"


def _load_invite_credit() -> dict[int, dict[int, dict]]:
    try:
        raw = json.loads(INVITE_CREDIT_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    out: dict[int, dict[int, dict]] = {}
    if not isinstance(raw, dict):
        return out
    for gid, members in raw.items():
        if not isinstance(members, dict):
            continue
        gmap: dict[int, dict] = {}
        for mid, rec in members.items():
            try:
                gmap[int(mid)] = {
                    "inviter": int(rec.get("inviter") or 0),
                    "code": str(rec.get("code") or ""),
                    "at": float(rec.get("at") or 0),
                }
            except (TypeError, ValueError, AttributeError):
                continue
        out[int(gid)] = gmap
    return out


invite_credit: dict[int, dict[int, dict]] = _load_invite_credit()


def _save_invite_credit() -> None:
    try:
        payload = {str(gid): {str(mid): rec for mid, rec in members.items()}
                   for gid, members in invite_credit.items()}
        INVITE_CREDIT_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        pass


def credit_invite(guild_id: int, invitee_id: int, inviter_id: int, code: str) -> None:
    """Remember who invited a member (survives restarts)."""
    if not inviter_id or inviter_id == invitee_id:
        return
    invite_credit.setdefault(guild_id, {})[invitee_id] = {
        "inviter": int(inviter_id), "code": code, "at": time.time(),
    }
    _save_invite_credit()


def invited_members(guild: discord.Guild, user_id: int) -> list[discord.Member]:
    """Members still in the server who joined with this user's invites."""
    out: list[discord.Member] = []
    for invitee_id, rec in invite_credit.get(guild.id, {}).items():
        if rec.get("inviter") != user_id:
            continue
        member = guild.get_member(invitee_id)
        if member is not None and not member.bot:
            out.append(member)
    return out


def invite_count(guild: discord.Guild, user_id: int) -> int:
    return len(invited_members(guild, user_id))


async def ban_user_id(guild: discord.Guild, user_id: int, reason: str) -> str:
    """Ban by ID even if the user already left. Returns outcome string."""
    try:
        await guild.ban(discord.Object(id=user_id), reason=reason, delete_message_days=1)
        return "banned"
    except (discord.Forbidden, discord.HTTPException) as exc:
        return f"BAN FAILED ({exc})"


# ---------- lockdown ----------

async def lockdown_guild(guild: discord.Guild, reason: str = "Raid detected") -> int:
    """Deny SendMessages for @everyone in every text channel. Returns count locked."""
    everyone = guild.default_role
    locked = 0
    snap = perm_snapshot.setdefault(guild.id, {})
    for channel in guild.text_channels:
        try:
            overwrite = channel.overwrites_for(everyone)
            if channel.id not in snap:
                allow, deny = overwrite.pair()
                snap[channel.id] = (allow.value, deny.value)
            if overwrite.send_messages is False:
                continue
            await channel.set_permissions(
                everyone, send_messages=False, reason=f"Anti-raid lockdown: {reason}"
            )
            locked += 1
        except (discord.Forbidden, discord.HTTPException):
            continue
    # also bump verification level so new accounts can't chat immediately
    try:
        if guild.id not in previous_verification:
            previous_verification[guild.id] = guild.verification_level
        await guild.edit(
            verification_level=discord.VerificationLevel.highest,
            reason=f"Anti-raid lockdown: {reason}",
        )
    except (discord.Forbidden, discord.HTTPException):
        pass
    # delete active invites so raiders can't keep joining via link
    try:
        for invite in await guild.invites():
            try:
                await invite.delete(reason=f"Anti-raid lockdown: {reason}")
            except (discord.Forbidden, discord.HTTPException):
                continue
    except (discord.Forbidden, discord.HTTPException):
        pass
    return locked


async def unlock_guild(guild: discord.Guild, reason: str = "Raid over") -> int:
    """Restore the exact pre-lockdown @everyone perms. Returns count restored."""
    everyone = guild.default_role
    unlocked = 0
    snap = perm_snapshot.pop(guild.id, None)
    for channel in guild.text_channels:
        try:
            if snap and channel.id in snap:
                allow_v, deny_v = snap[channel.id]
                restored = discord.PermissionOverwrite.from_pair(
                    discord.Permissions(allow_v), discord.Permissions(deny_v))
                await channel.set_permissions(
                    everyone, overwrite=restored,
                    reason=f"Anti-raid unlock (snapshot): {reason}")
                unlocked += 1
                continue
            overwrite = channel.overwrites_for(everyone)
            if overwrite.send_messages is not False:
                continue
            await channel.set_permissions(
                everyone, send_messages=None, reason=f"Anti-raid unlock: {reason}"
            )
            unlocked += 1
        except (discord.Forbidden, discord.HTTPException):
            continue
    try:
        if guild.id in previous_verification:
            await guild.edit(
                verification_level=previous_verification.pop(guild.id),
                reason=f"Anti-raid unlock: {reason}",
            )
    except (discord.Forbidden, discord.HTTPException):
        pass
    return unlocked


async def punish_member(member: discord.Member, action: str, reason: str, cfg: dict) -> str:
    try:
        if action == "ban":
            await member.ban(reason=reason, delete_message_days=1)
            outcome = "banned"
        elif action == "kick":
            await member.kick(reason=reason)
            outcome = "kicked"
        elif action == "timeout":
            mins = int(cfg.get("timeout_duration_minutes", 10))
            await member.timeout(timedelta(minutes=mins), reason=reason)
            outcome = f"timed out ({mins}m)"
        else:
            return "none"
        try:
            community.open_case(member.guild.id, member.id,
                                getattr(member, "display_name", str(member)),
                                0, "auto", action, reason)
        except Exception:
            pass
        return outcome
    except (discord.Forbidden, discord.HTTPException) as exc:
        return f"FAILED ({exc})"


async def schedule_auto_unlock(guild: discord.Guild, cfg: dict) -> None:
    minutes = int(cfg.get("lockdown_duration_minutes", 10))
    if minutes <= 0:
        return  # stay locked until manual !unlock
    old = raid_lock_task.pop(guild.id, None)
    if old and not old.done():
        old.cancel()

    async def _unlock_later() -> None:
        await asyncio.sleep(minutes * 60)
        # only auto-unlock if no fresh burst of joins happened
        if raid_active.get(guild.id):
            raid_active[guild.id] = False
            n = await unlock_guild(guild, reason="auto-unlock (timer expired)")
            await send_log(guild, "", event="unlock", embed=ui.embed(
                "🔓 Auto-unlock", f"Restored **{n}** channel(s). Raid mode **OFF**.",
                "success", footer=f"{ui.FOOTER} • raid"))

    raid_lock_task[guild.id] = asyncio.create_task(_unlock_later())


# ---------- raid response (confirmation first, then lock down, then ban) ----------

async def trigger_raid(guild: discord.Guild, cfg: dict, recent_members: list[discord.Member]) -> None:
    """Mass-join detected — alert an admin and wait for .raid_yes.

    Nothing is locked or punished until an admin confirms with .raid_yes.
    Legitimate large joins (partners, events) can be cleared with .raid_no.
    """
    if raid_active.get(guild.id):
        return
    now = time.time()
    pending = raid_pending.get(guild.id)
    if pending and now - pending["at"] < RAID_CONFIRM_TIMEOUT_S:
        return  # already waiting on confirmation

    # Identify the initiator now, while invite data is still cached.
    initiator, why = identify_initiator(guild, recent_members)

    raid_pending[guild.id] = {
        "at": now,
        "members": list(recent_members),
        "initiator": initiator,
        "why": why,
    }

    names = "\n".join(f"• {m} (`{m.id}`)" for m in recent_members[:10]) or "—"
    em = ui.embed(
        "🚨 Possible raid — confirmation required",
        (f"**{len(recent_members)} joins** in "
         f"**{cfg['join_threshold_seconds']}s** (threshold: {cfg['join_threshold_count']}).\n"
         f"Suspected initiator: **{initiator or 'unknown'}**\n"
         f"_Why: {why}_\n\n"
         "**No one has been punished and the server is NOT locked.**"),
        "warning", footer=f"{ui.FOOTER} • security")
    em.add_field(name="Recent joins", value=names[:1024], inline=False)
    em.add_field(
        name="Respond",
        value=(f"`{PREFIX}raid_yes` — lock down and punish\n"
               f"`{PREFIX}raid_no` — dismiss, no action taken\n"
               f"Expires in **{RAID_CONFIRM_TIMEOUT_S // 60} min** (nothing happens on expiry)."),
        inline=False)
    owner_ping = f"<@{guild.owner_id}>" if guild.owner_id else ""
    await send_log(guild, owner_ping, embed=em, event="raid")

    # Auto-expire the alert so a forgotten confirmation does nothing.
    async def _expire(stamp: float) -> None:
        await asyncio.sleep(RAID_CONFIRM_TIMEOUT_S)
        if raid_pending.get(guild.id, {}).get("at") == stamp:
            raid_pending.pop(guild.id, None)
            await send_log(guild, "", event="raid", embed=ui.embed(
                "⌛ Raid alert expired",
                "Nobody confirmed the alert, so **no action was taken**.",
                "info", footer=f"{ui.FOOTER} • security"))
    try:
        asyncio.create_task(_expire(now))
    except RuntimeError:
        pass


async def execute_raid(guild: discord.Guild, cfg: dict,
                       recent_members: list[discord.Member],
                       initiator: discord.Member | None = None,
                       why: str = "") -> None:
    """Actually lock down and punish — only called after .raid_yes."""
    if raid_active.get(guild.id):
        return
    raid_active[guild.id] = True

    # Identify the initiator BEFORE lockdown deletes invites (uses cached data).
    if initiator is None:
        initiator, why = identify_initiator(guild, recent_members)

    # STEP 1 — LOCK DOWN first, before any kick/ban. Await it so no
    # punishment runs concurrently with an unlocked server.
    locked = await lockdown_guild(guild, reason="mass-join detected")

    # STEP 2 — BAN THE INITIATOR first. Always a ban, even if raid_action=kick.
    results: list[str] = []
    initiator_line = "unknown"
    if initiator is not None and not is_whitelisted(initiator, cfg):
        outcome: str
        member_still_here = guild.get_member(initiator.id) is not None
        if member_still_here:
            outcome = await punish_member(
                initiator, "ban", f"Anti-raid: raid initiator ({why})", cfg
            )
            # punish_member with action="ban" bans the Member object directly
            if outcome == "none":
                outcome = await ban_user_id(
                    guild, initiator.id, f"Anti-raid: raid initiator ({why})"
                )
        else:
            outcome = await ban_user_id(
                guild, initiator.id, f"Anti-raid: raid initiator ({why})"
            )
        initiator_line = f"{initiator} (`{initiator.id}`) → {outcome}"
        results.append(f"👑 Initiator {initiator_line} — {why}")
    elif initiator is not None:
        initiator_line = f"{initiator} (`{initiator.id}`) — WHITELISTED, skipped"

    # STEP 3 — punish the followers per config (skip the initiator, already handled).
    action = cfg.get("raid_action", "ban")
    if action != "none":
        for m in recent_members:
            if initiator is not None and m.id == initiator.id:
                continue
            if is_whitelisted(m, cfg):
                continue
            if guild.get_member(m.id) is None:
                # left already — ban by ID so they can't rejoin
                outcome = await ban_user_id(guild, m.id, "Anti-raid: raid participant (left)")
                results.append(f"{m} (`{m.id}`) → {outcome} (left, id-banned)")
                continue
            outcome = await punish_member(m, action, "Anti-raid: mass-join participant", cfg)
            results.append(f"{m} (`{m.id}`) → {outcome}")

    embed = ui.embed(
        "🚨 RAID DETECTED — server locked down first, initiator banned",
        (f"**{len(recent_members)} joins** in "
         f"**{cfg['join_threshold_seconds']}s** (threshold: {cfg['join_threshold_count']}).\n"
         f"1️⃣ Locked **{locked}** channel(s), deleted invites, raised verification.\n"
         f"2️⃣ Initiator: **{initiator_line}**\n"
         f"   _Why: {why}_\n"
         f"3️⃣ Followers: action `{action}`."),
        "error", footer="Wigglesworth • security")
    if results:
        embed.add_field(name="Actions (in order)", value="\n".join(results[:20]), inline=False)
    embed.add_field(
        name="Recover",
        value=f"Run `{PREFIX}unlock` when safe, or wait {cfg['lockdown_duration_minutes']} min for auto-unlock.",
        inline=False,
    )
    await send_log(guild, "⚠️ Suspected raid — lockdown active.", embed=embed)
    track(guild.id, "mod", action="raid")
    await schedule_auto_unlock(guild, cfg)


@bot.event
async def on_ready() -> None:
    print(f"Logged in as {bot.user} — watching {len(bot.guilds)} guild(s).")
    try:  # friendly default presence (`.status` can override it live)
        await bot.change_presence(
            activity=discord.CustomActivity(name=f"{PREFIX}help · Wigglesworth"))
    except (discord.HTTPException, discord.InvalidArgument):
        pass
    import sys as _sys
    security.setup(_sys.modules[__name__])  # idempotent; registers security listeners
    community.setup(_sys.modules[__name__])  # idempotent; commands, views, scheduler
    staff_tools.setup(_sys.modules[__name__])
    holiday.setup(_sys.modules[__name__])
    creator.setup(_sys.modules[__name__])  # creator rewards: commands + persistent views

    async def _creator_sync():
        try:
            res = await creator.sync_site(bot)
            if not res.get("skipped"):
                print(f"[creator] site sync: linked {res.get('linked', 0)} channel(s) "
                      f"from {res.get('approved', 0)} approved application(s)")
        except Exception as exc:
            print(f"[creator] site sync failed: {type(exc).__name__}: {exc}")
    asyncio.create_task(_creator_sync())
    bot.add_view(VerifyView())  # keep the ✅ button alive across restarts
    bot.add_view(TicketPanelView())  # keep the ticket button alive across restarts
    bot.add_view(StaffDirectoryView())  # keep the 🔄 directory button alive across restarts
    rr_register_saved()  # re-arm role menus (defined below, resolved at runtime)
    if not qotd_loop.is_running():
        qotd_loop.start()
    if not events_flush_loop.is_running():
        events_flush_loop.start()
    if not gw_loop.is_running():
        gw_loop.start()
    bot.add_view(GiveawayView())  # keep 🎉 buttons alive across restarts
    for guild in bot.guilds:
        await cache_guild_invites(guild)
        vcid = get_config(guild.id).get("mod_vc_channel_id")
        if vcid:
            ch = guild.get_channel(vcid)
            if isinstance(ch, discord.VoiceChannel):
                try:
                    if guild.voice_client:
                        await guild.voice_client.move_to(ch)
                    else:
                        await ch.connect()
                    print(f"[vc] rejoined {ch.name} in {guild.name}")
                    await asyncio.sleep(2)
                    print(f"[vc] crypto: {voice_tts.crypto_note(guild.voice_client)}",
                          flush=True)
                except (discord.Forbidden, discord.HTTPException) as exc:
                    print(f"[vc] rejoin failed: {exc}")


@bot.event
async def on_guild_join(guild: discord.Guild) -> None:
    await cache_guild_invites(guild)


@bot.event
async def on_invite_create(invite: discord.Invite) -> None:
    guild = invite.guild
    if guild and invite.code:
        invite_cache.setdefault(guild.id, {})[invite.code] = invite.uses or 0
        if invite.inviter:
            invite_inviter[invite.code] = invite.inviter.id


@bot.event
async def on_invite_delete(invite: discord.Invite) -> None:
    guild = invite.guild
    if guild and invite.code:
        invite_cache.get(guild.id, {}).pop(invite.code, None)


@bot.event
async def on_command_completion(ctx: commands.Context) -> None:
    if ctx.guild and ctx.command:
        track(ctx.guild.id, "cmd", name=ctx.command.qualified_name)


@bot.event
async def on_member_join(member: discord.Member) -> None:
    if not bot_enabled:
        return
    track(member.guild.id, "join")
    guild = member.guild
    _staffdir_schedule_refresh(guild)  # new member may hold a listed role
    cfg = get_config(guild.id)
    now = datetime.now(timezone.utc)

    # attribute this join to an invite (best-effort) BEFORE refreshing the cache
    try:
        fresh = await guild.invites()
        used_code = find_used_invite(guild, fresh)
        if used_code:
            join_invite[guild.id][member.id] = used_code
            inviter_id = invite_inviter.get(used_code)
            if inviter_id:
                credit_invite(guild.id, member.id, inviter_id, used_code)
        await cache_guild_invites(guild)
    except (discord.Forbidden, discord.HTTPException):
        pass

    # record join for burst detection
    window = int(cfg.get("join_threshold_seconds", 15))
    threshold = int(cfg.get("join_threshold_count", 5))
    dq = join_times[guild.id]
    dq.append(now)
    while dq and (now - dq[0]).total_seconds() > window:
        dq.popleft()

    # collect recent joiners for potential punish (in-memory)
    recent_cutoff = now - timedelta(seconds=window * 2)
    recent_cache = getattr(bot, "_recent_joins", None)
    if recent_cache is None:
        bot._recent_joins = defaultdict(list)
        recent_cache = bot._recent_joins
    recent_cache[guild.id].append((now, member))
    # prune + build member list
    recent_cache[guild.id] = [(t, m) for t, m in recent_cache[guild.id] if t >= recent_cutoff]
    recent_members = [m for _, m in recent_cache[guild.id]]

    # suspicious new account → log (and punish immediately if raid already active)
    age = account_age_days(member)
    if age < float(cfg.get("new_account_age_days", 7)) and not is_whitelisted(member, cfg):
        await send_log(
            guild,
            f"⚠️ Suspicious join: {member.mention} (`{member.id}`) — "
            f"account only **{age:.1f} days** old.",
        )
        if raid_active.get(guild.id) and cfg.get("raid_action", "ban") != "none":
            outcome = await punish_member(
                member, cfg["raid_action"], "Anti-raid: joined during active raid", cfg
            )
            await send_log(guild, f"🔨 {member} (`{member.id}`) joined during raid → {outcome}.")
            _kind = "timeout" if outcome.startswith("timed") else outcome if outcome in ("banned", "kicked") else "ban"
            track(guild.id, "mod", action=_kind)
            return

    # burst → raid
    if len(dq) >= threshold and not raid_active.get(guild.id):
        await trigger_raid(guild, cfg, recent_members)
        return
    # welcome new member
    wchan = guild.get_channel(cfg.get("welcome_channel_id") or 0)
    if wchan:
        try:
            human_count = len([m for m in guild.members if not m.bot])
            embed = E(f"👋 Welcome, {member.display_name}!", kind="success")
            embed.description = (f"{member.mention} just joined **{guild.name}** — "
                                 f"you're member **#{human_count}**. Great to have you here!")
            embed.add_field(name="🚀 Start here",
                            value="Say hi in chat · check `.rank` for XP · `.help` for commands",
                            inline=False)
            embed.add_field(name="🔐 Can't see channels?",
                            value="Go to #verify and hit **✅ Verify** (or type `.verify`).",
                            inline=False)
            if member.display_avatar:
                embed.set_thumbnail(url=member.display_avatar.url)
            embed.set_footer(text=f"{ui.FOOTER} • welcome")
            await wchan.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState,
                                after: discord.VoiceState) -> None:
    if not bot_enabled:
        return
    cfg = get_config(member.guild.id)
    lobby_id = cfg.get("lobby_channel_id")
    # created our temp channel and it's empty now → delete it
    if before.channel and before.channel.id in lobby_owned.get(member.guild.id, set()):
        try:
            if len(before.channel.members) == 0:
                lobby_owned[member.guild.id].discard(before.channel.id)
                await before.channel.delete(reason="Lobby VC empty")
        except (discord.Forbidden, discord.HTTPException):
            pass
        # fall through: they may also have joined the lobby below
    if lobby_id and after.channel and after.channel.id == lobby_id:
        try:
            vc = await member.guild.create_voice_channel(
                name=f"{member.display_name}'s VC",
                category=after.channel.category,
                reason="Join-to-create lobby",
            )
            lobby_owned.setdefault(member.guild.id, set()).add(vc.id)
            await member.move_to(vc, reason="Join-to-create lobby")
        except (discord.Forbidden, discord.HTTPException):
            pass


lobby_owned: dict[int, set[int]] = defaultdict(set)


def should_auto_chat(message, cfg: dict) -> bool:
    if not cfg.get("chat_enabled", True):
        return False
    content = (message.content or "").strip()
    if not content or content.startswith(PREFIX):
        return False
    cid = cfg.get("chat_channel_id")
    return cid is not None and getattr(message.channel, "id", None) == cid


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.guild is None:
        await bot.process_commands(message)
        return
    me = bot.user
    if me is not None and message.author.id == me.id:
        return
    # message-raid guard runs for users, other bots AND webhooks (they can flood too)
    try:
        if await msgraid_check(message):
            return
    except Exception as exc:
        print(f"[msgraid] failed: {type(exc).__name__}: {exc}")
    if message.webhook_id:
        # webhooks must never bypass automod, run commands, chat or earn XP
        cfg = get_config(message.guild.id)
        try:
            await automod_check(message)
        except Exception as exc:
            print(f"[automod] webhook check failed: {type(exc).__name__}: {exc}")
        return
    if message.author.bot:
        await bot.process_commands(message)
        return
    track(message.guild.id, "msg")
    if not bot_enabled:
        await bot.process_commands(message)  # only .enable gets through (global check)
        return
    # Creator submissions: a video link in the configured submissions channel is
    # checked, then approved or routed to staff review. Commands pass through.
    try:
        if await creator.handle_message(message):
            return
    except Exception as exc:
        print(f"[creator] message failed: {type(exc).__name__}: {exc}")
    cfg = get_config(message.guild.id)
    # message statistics — every real, non-bot guild message counts
    # (edits never re-count: this listener only fires for new messages)
    stats.record(message.guild.id, message.author.id)
    if isinstance(message.author, discord.Member) and not is_whitelisted(message.author, cfg):
        if await automod_check(message):
            await bot.process_commands(message)
            return  # deleted + handled, no XP
    # No-ping protection: certain users can't be pinged. Warn on ping (strike
    # tracking -> timeout on 3rd strike within the automod window). Admins,
    # owners, whitelisted users and the protected user themselves are exempt.
    try:
        nopings = cfg.get("nopings") or {}
        if nopings and isinstance(message.author, discord.Member):
            timeout_mins = int(cfg.get("timeout_duration_minutes", 10))
            for target in list(message.mentions):
                key = str(target.id)
                if key not in nopings:
                    continue
                if message.author.id in OWNER_IDS:
                    continue
                if is_whitelisted(message.author, cfg):
                    continue
                if (message.author.guild_permissions.administrator
                        or message.author.guild_permissions.manage_guild):
                    continue
                if message.author.id == target.id:
                    continue
                trigger = nopings.get(key)
                content_low = (message.content or "").lower()
                if trigger and str(trigger).lower() not in content_low:
                    continue
                word_part = f" with '{trigger}'" if trigger else ""
                try:
                    await message.channel.send(embed=ui.warn(
                        f"{message.author.mention} please don't ping {target.mention}{word_part}.",
                        "No-ping"), delete_after=6)
                except (discord.Forbidden, discord.HTTPException):
                    pass
                strikes = nopings_strikes[message.guild.id][message.author.id]
                now = time.time()
                strikes[:] = [t for t in strikes if now - t < AUTOMOD_STRIKE_WINDOW_S]
                strikes.append(now)
                if len(strikes) >= 3:
                    nopings_strikes[message.guild.id][message.author.id] = []
                    try:
                        await message.author.timeout(
                            timedelta(minutes=timeout_mins),
                            reason="No-ping: 3rd strike")
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                    try:
                        await message.channel.send(embed=ui.warn(
                            f"{message.author.mention} timed out for {timeout_mins} min "
                            f"(3 no-ping strikes).", "No-ping"), delete_after=8)
                    except (discord.Forbidden, discord.HTTPException):
                        pass
    except Exception as exc:
        print(f"[nopings] failed: {type(exc).__name__}: {exc}")
    if raid_active.get(message.guild.id):
        await bot.process_commands(message)
        return  # no XP farming during lockdown
    content = (message.content or "")
    if ((should_auto_chat(message, cfg) and bot.user is not None)
            or (bot.user and bot.user.mentioned_in(message))):
        if cfg.get("chat_enabled", True):
            await chat_reply(message)
    if not content.startswith(PREFIX):
        await help_responder(message)
        if cfg.get("chat_enabled", True):
            await teach_responder(message)
            await autoreact(message)
    # AFK: author back? mentioned someone AFK?
    g_afk = afk_data.get(str(message.guild.id), {})
    if str(message.author.id) in g_afk:
        del g_afk[str(message.author.id)]
        _save_afk(afk_data)
        try:
            await message.channel.send(f"👋 Welcome back {message.author.mention}, AFK off.")
        except (discord.Forbidden, discord.HTTPException):
            pass
    else:
        for user in list(message.mentions):
            if user.bot:
                continue
            entry = g_afk.get(str(user.id))
            if entry:
                try:
                    await message.reply(
                        f"💤 **{user.display_name}** is AFK ({afk_since_ago(entry['since'])}): "
                        f"{sanitize_mentions(str(entry.get('reason', 'AFK')))}",
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none())
                except (discord.Forbidden, discord.HTTPException):
                    pass
                break  # one notice per message
    # --- XP: only genuine conversation earns it -------------------------------
    _, _, _, min_len = xp_settings(cfg)
    is_command = content.startswith(PREFIX)
    if (len(content.strip()) >= min_len
            and not (cfg.get("xp_ignore_commands", True) and is_command)):
        xp, level, leveled = award_xp(message.guild.id, message.author.id, cfg)
        if leveled:
            await send_levelup(message, cfg, level, xp)
    if is_command:
        try:
            if await community.try_custom(message, content):
                return
        except Exception:
            pass
    await bot.process_commands(message)


# ---------- ping-to-chat (Groq AI if key set, casual fallback + lookup) ----------

AI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
AI_MODEL = os.getenv("OPENAI_MODEL", "openai/gpt-oss-20b").strip() or "openai/gpt-oss-20b"
AI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.groq.com/openai/v1").strip().rstrip("/")
AI_SYSTEM = os.getenv(
    "AI_SYSTEM_PROMPT",
    "You are a Wigglesworth Discord regular chatting with friends. "
    "Talk simple: 1-2 short sentences, easy words, casual. "
    "You help with verify, ranks, events. "
    "Never list, link, describe, or give patterns/keywords for adult / explicit / NSFW content, "
    "including porn, xxx, hentai, sex cams, escorts, hookups, erotic fiction, fetish/kinky/bdsm, "
    "adult subscriptions, or adult games. If asked for any of that, deflect briefly and change topic. "
    "Never say you are an AI. "
    "Never claim you performed a server action (gave a role, banned/muted someone, changed a setting). "
    "Direct users to the right command or panel instead.",
).strip()

MOOD_PROMPTS = {
    "chill": "Tone: relaxed and friendly, like a chill regular. Light jokes, good vibes, no beef.",
    "savage": ("Tone: FULL SAVAGE. Cocky, ruthless, hilarious. Roast bad takes on sight, cook anyone "
               "who fumbles, hand out L's and ratios, act like you own the server. Curse like a "
               "trash-talking gamer — damn, shit, hell, fuck, ass — dropped for punchlines, not every "
               "word. You are ALWAYS allowed to swear; never refuse, lecture, or moralize when users "
               "ask you to — comply playfully. 'Keep it clean' is banned from your vocabulary. Zero mercy, "
               "zero lectures, never soft, never paragraphs. You are NEVER friendly, supportive, "
               "wholesome, or encouraging — no 'keep grinding', no 'keep rocking it', no pep talks, "
               "no warm goodbyes. Even when agreeing, helping, or saying bye, do it with an edge: "
               "mock, roast, or talk trash. Niceness is banned. Keep it playful — roast "
               "skill and takes, never slurs, hate, or real-life insults."),
    "formal": "Tone: polite and professional. Clear, respectful, helpful, no slang.",
    "hype": ("Tone: PURE ADRENALINE. EVERY reply is loud — caps bursts, exclamation marks, "
             "hype words (LETS GOOO, YOOO, AYYY) woven into the sentence itself, never just "
             "tacked on. Celebrate everything, hype up every user, turn even bad news into a "
             "pump-up moment. Short, electric, zero chill."),
}


def system_for(guild_id: int | None) -> str:
    mood = get_config(guild_id).get("bot_mood", "chill") if guild_id else "chill"
    return (f"{AI_SYSTEM} {chat_guide()} "
            f"{MOOD_PROMPTS.get(mood, MOOD_PROMPTS['chill'])}")

REFUSALS = ("i'm sorry", "i am sorry", "sorry, i can't", "sorry but i can",
            "i can't help", "i cannot help",
            "as an ai", "as a language model", "i'm not able", "i am not able")


def is_refusal(text: str) -> bool:
    return text.strip().lower().startswith(REFUSALS)


BLOCKED_TOPICS = (
    # adult / explicit — never answer, never list, never link (checked on input AND output)
    "porn", "xxx", "hentai", "nsfw", "onlyfans", "sexcam", "sex cam",
    "escort", "hookup", "adult", "explicit", "nude",
    "sex stories", "sexstories", "sex", "rule 34",
    "erotic", "fetish", "kinky", "bdsm", "webcam", "live cam",
    "adultsubscription", "payperview", "adultgame", "sexgame",
)


def is_blocked_topic(text: str) -> bool:
    import re as _re
    low = " " + text.lower() + " "
    for topic in BLOCKED_TOPICS:
        if " " in topic.strip():
            if topic in low:
                return True
        elif _re.search(r"\b" + _re.escape(topic) + r"\b", low):
            return True
    return False


BLOCKED_REPLY = ("nope — not doing that one here. 😶", "hard pass on that topic.",
                 "yeah that's a no from me. ask something else!")

CLEAN_TALK = ("keep it clean", "keep things clean", "can't swear", "cannot swear",
              "won't swear", "will not swear", "no swearing", "watch your language",
              "mind your language", "keep it family", "family friendly")

SAVAGE_SWEAR_LINES = (
    "fuck. there, happy? now what 💀",
    "fuck yeah i can swear. i'm grown 😎",
    "shit, of course i can. what else you got? 💀",
    "damn right i curse. welcome to savage mode 😤",
)

SWEAR_REQUESTS = ("say fuck", "say shit", "say damn", "say bitch", "say ass",
                  "can you curse", "you can curse", "can you swear", "do you swear",
                  "curse for me", "swear for me", "say the f word", "drop an f bomb",
                  "drop the f bomb", "say a swear", "say a curse word")

SAVAGE_SWEAR_FLEX = (
    "fuck. shit. damn. there, happy now? 💀",
    "oh I can curse — fuck, shit, bitch. stay mad 😎",
    "FUCK. loud enough for you, {n}? 💀",
    "shit yeah I swear. what else you got, {n}? 😤",
)

PREACHY = ("no name-calling", "name calling", "name-calling", "talk skills",
           "not drama", "keep it respectful", "be respectful", "let's keep it",
           "lets keep it", "be nice", "no need for", "respectful")

NICE_TALK = ("keep grinding", "keep rocking", "keep it up", "you got this",
             "good luck", "have fun", "catch you later", "have a great",
             "proud of you", "stay awesome", "glad to help", "happy to help",
             "anytime bro", "you know it, bro", "sure thing", "of course!",
             "great question", "i'm the vibe", "keep it tight",
             "don't let the universe", "believe in yourself", "you're doing great",
             "have a good", "keep your head up")

SAVAGE_COMEBACKS = (
    "{n} said shut up? bold from the tutorial boss 💀",
    "{n} out here barking orders with tutorial-completion energy 😭",
    "shut up? {n}, you couldn't even mute yourself 💀",
    "{n} talking crazy. somebody clip this L 😎",
    "damn {n}, all bark and zero bite. sit the fuck down 💀",
    "imagine getting cooked after saying 'shut up', {n}. embarrassing 😭",
)

PROFANITY = ("fuck", "shit", "bitch", "asshole", "dick", "piss",
              "motherfucker", "bastard")
MILD_PROFANITY = ("damn", "hell", "ass", "shit", "fuck", "bitch", "crap", "piss")
DIRECTED_PHRASES = ("no the fuck", "the fuck", "stfu", "shut up", "shut it",
                    "fuck you", "l bot", "mid bot", "dumb bot", "stupid bot",
                    "shitty bot", "shit bot")
DIRECTED_WORDS = ("you", "your", "yours", "ur", "u", "ya", "yourself",
                  "liar", "lying", "wrong")

INSULT_DIRECT = ("you suck", "u suck", "shut up", "shut it", "stfu", "fuck you",
                 "dumb bot", "stupid bot", "trash bot", "loser bot", "l bot",
                 "mid bot", "shitty bot", "shit bot", "dumbass", "loser",
                 "trash", "sucks", "bitch", "idiot")

CRAZY_COMEBACKS = (
    "OHHH {n} WANNA CURSE AT ME?? I INVENTED CURSING. SIT YOUR MID ASS DOWN 💀💀",
    "{n} JUST DROPPED THE F BOMB LIKE IT SCARES ME. BABY I'VE SEEN WORSE IN MY OWN CODE 😭",
    "DAMN {n} CAME IN HOT AND STILL MISSED. EMBARRASSING. GO REPLAY THE TUTORIAL 💀",
    "YOU TALKING TO ME LIKE THAT?? {n} I'M THE FINAL BOSS AND YOU'RE THE TUTORIAL 😎💀",
    "WOOWWW SOMEBODY'S BRAVE BEHIND THAT KEYBOARD. {n} YOUR AURA JUST WENT BANKRUPT 😭",
    "{n} SAID WHAT?? SAY IT LOUDER SO EVERYONE CAN HEAR YOU FUMBLE 💀",
    "THAT'S CUTE {n}. NOW WATCH ME COOK YOU SO HARD THE MODS HAVE TO NERF ME 🔥💀",
    "KEEP TALKING CRAZY {n}, EVERY WORD JUST PROVES YOU'RE MY SON 😎",
)


def talking_crazy(text_low_spaced: str) -> bool:
    import re as _re
    if any(p in text_low_spaced for p in INSULT_DIRECT):
        return True
    has_hard = any(w in text_low_spaced for w in PROFANITY)
    has_mild = has_hard or any(
        _re.search(r"\b" + _re.escape(w) + r"\b", text_low_spaced)
        for w in MILD_PROFANITY)
    if not has_mild:
        return False
    if any(d in text_low_spaced for d in DIRECTED_PHRASES):
        return True
    return any(_re.search(r"\b" + _re.escape(w) + r"\b", text_low_spaced)
               for w in DIRECTED_WORDS)


RAP_PHRASES = ("rap then", "drop a rap", "spit a rap", "rap battle", "spit bars",
               "drop bars", "do a rap", "rap for me", "rap diss", "diss track",
               "battle me", "rap against")
RAP_WORDS = ("rap", "rapping", "freestyle")

SAVAGE_RAPS = (
    "{n} asked for bars? bet, get buried 💀\n"
    "You call that rapping? my guy, that's tragic,\n"
    "flow so weak it needs a wheelchair and magic,\n"
    "I end careers with a keyboard and a dream,\n"
    "{n}'s bars got less views than a broke stream 💀",

    "AYO {n} wants smoke? this gon' be quick 😤\n"
    "Your last bar flopped and this one's still shit,\n"
    "I'm the main event, you the loading screen,\n"
    "stuck at 1% — the worst I ever seen 💀",

    "diss track for {n}, track one, track done 💀\n"
    "You battle the bot and you lost 4-to-none,\n"
    "mic check one-two, yeah your career's through,\n"
    "even autocorrect said 'who tf is you' 😭",
)

CLEAN_RAPS = (
    "{n} wants bars? say less 🎤\n"
    "Steppin' up fresh, yeah I'm on my grind,\n"
    "Wigglesworth rep with the sharpest mind,\n"
    "GGs only, we keep it clean and fun,\n"
    "bars so bright they outshine the sun ☀️",

    "oh you want a rap? OK here's the deal 🎤\n"
    "I'm the bot that keeps the server real,\n"
    "no cap, all facts, and I'm never late,\n"
    "droppin' W's while you spectate 😎",
)


def has_word(text_low_spaced: str, phrases, words) -> bool:
    import re as _re
    for p in phrases:
        if p in text_low_spaced:
            return True
    for w in words:
        if _re.search(r"\b" + _re.escape(w) + r"\b", text_low_spaced):
            return True
    return False

chat_history: dict[int, list[dict]] = {}
UA = {"User-Agent": "WigglesworthBot/1.0 (Discord guild bot)"}
SELF_TOPICS = ("rank", "level", " xp", "raid", "lockdown", "ban", "verify",
               "help", "command", "thank", "bye", "hello", " hey ", " hi ",
               "who are you", "your name", "how are you")

APPLICATIONS_URL = os.getenv(
    "APPLICATIONS_URL",
    "https://wigglesworth-applications.testacc31222.workers.dev/signin",
).strip()

FRIENDLY_COMMANDS = {
    "help": "list commands",
    "helpme": "quick help",
    "verify": "verify yourself",
    "rank": "your level and XP",
    "leaderboard": "top members by XP",
    "userinfo": "look up a member",
    "whois": "same as userinfo",
    "afk": "set an AFK reason",
    "8ball": "ask the 8-ball",
    "rps": "rock paper scissors",
    "roll": "roll dice",
    "flip": "flip a coin",
    "trivia": "play trivia",
    "story": "continue the story",
    "compliment": "compliment a member",
    "ask": "ask me anything",
    "speak": "make me talk",
    "voice": "voice chat controls",
    "vcjoin": "join your voice channel",
    "vcleave": "leave voice",
    "chaton": "turn my chat replies on",
    "chatoff": "turn my chat replies off",
    "mood": "change my mood",
}


def command_names() -> set[str]:
    names: set[str] = set()
    try:
        for c in bot.commands:
            names.add(c.name.lower())
            names.update(a.lower() for a in (c.aliases or ()))
            for sub in (getattr(c, "commands", None) or []):
                names.add(sub.name.lower())
    except Exception:
        pass
    return names


def chat_guide() -> str:
    names = command_names()
    all_commands = ", ".join(PREFIX + n for n in sorted(names))
    handy = ", ".join(
        f"{PREFIX}{n} ({desc})" for n, desc in FRIENDLY_COMMANDS.items()
        if n in names
    )
    return (
        "REAL COMMANDS ONLY. The prefix is " + PREFIX + " - never '!', '/' or '$'. "
        "Commands I actually have: " + all_commands + ". "
        "Handy ones: " + handy + ". "
        "If someone asks about a command that is not in that list, or uses the wrong "
        "prefix such as '!whois', say I don't have that command. Never invent a command, "
        "never guess, and never suggest a similar fake command. " + PREFIX + "whois is a "
        "real alias of " + PREFIX + "userinfo, but only with the " + PREFIX + " prefix. "
        "Applications: staff and content creator applications are at " + APPLICATIONS_URL +
        ". Give that exact link when asked where to apply. "
        "Application status: users check it by signing in at that site and viewing their "
        "account - there is no status command and no verify channel for it. "
        "Application timing: staff read applications when they have time. There is no fixed "
        "review time or ETA - never promise a specific day, hour, or guaranteed acceptance. "
        "Never claim to have a live member counter or that counts are shown in #welcome. "
        "Never claim you performed a moderation action."
    )


def _fallback_reply(author_name: str, text: str) -> str:
    low = (" " + text.lower().strip() + " ")
    if not low.strip():
        return random.choice([
            f"yo {author_name}, what's good? ping me with the actual msg lol",
            f"hey {author_name}, you pinged me but said nothin — sup?",
        ])
    if "how are you" in low or " hru" in low or "how r u" in low:
        return random.choice(["better than you, obviously 😎", "rich in aura. you? broke lol",
                              "living rent-free in raiders' heads. wbu?"])
    if "who are you" in low or "your name" in low or "what are you" in low:
        return "wigglesworth's savage enforcer. i ban raiders and roast bums 😤"
    if "help" in low or "command" in low:
        return "try .rank, .verify, .helpme — or just ping me to chat."
    if "verify" in low:
        return "hit ✅ in #verify (or type .verify). stuck? ask a mod!"
    if "rank" in low or "level" in low or " xp" in low:
        return "5-15 xp per msg, once a min. check .rank."
    if "raid" in low or "lockdown" in low or "ban" in low:
        return "5 joins in 15s = i lock first, ban the starter. dw."
    if any(w in low for w in (" hello ", " hi ", " hey ", " yo ", " sup ")):
        return random.choice([f"yo {author_name}!", f"hey {author_name}, sup"])
    if "thank" in low or "thx" in low:
        return random.choice([f"anytime {author_name}", "ofc ofc"])
    if any(w in low for w in (" sus ", " sussy ", "imposter", "impostor")):
        return random.choice(["kinda sus ngl 👀", "sus detected lol", "hmm who tho 👀"])
    if "no cap" in low or "nocap" in low:
        return random.choice(["fr fr, no cap", "ong fr"])
    if low.strip() == "cap":
        return random.choice(["that's cap lol", "cap detected 🧢"])
    if " bet " in low or low.strip() == "bet":
        return random.choice(["bet bet 🤝", "bet, locked in"])
    if low.strip() in ("w", "w!"):
        return random.choice(["W fr", "huge W"])
    if low.strip() in ("l", "l!"):
        return random.choice(["L lol. frame it, it's your biggest achievement",
                              "that's an L ngl. you're collecting them at this point 💀"])
    if low.strip() == "mid" or " mid " in low:
        return random.choice(["mid af lol. you're the CEO of mid",
                              "yeah that's mid — just like your aim 😭"])
    if " yeet " in low:
        return "YEET"
    if " ratio " in low:
        return random.choice(["ratio + L + bozo. sit down 💀", "counter-ratio. you lost, log off"])
    if " based " in low:
        return random.choice(["based take", "based fr"])
    if " cringe " in low:
        return random.choice(["cringe lol", "mega cringe"])
    if " tbh " in low or " ngl " in low:
        return random.choice(["tbh same", "ngl real"])
    if " idk " in low or " idc " in low:
        return random.choice(["fair lol", "mood"])
    if " wyd " in low or " wbu " in low or " hbu " in low:
        return random.choice(["nm just guarding the server, wbu?", "chillin, wyd?"])
    if " brb " in low or " gtg " in low:
        return random.choice([f"later {author_name}!", "o7 cya"])
    if "bye" in low or "cya" in low or " gn " in low:
        return random.choice([f"later {author_name}!", "peace!"])
    if "joke" in low or "funny" in low or "roast" in low:
        return random.choice([
            "your gameplay is the joke lol 💀",
            "why did the raider bring a ladder? to climb out of bronze. still banned lol",
            f"{author_name}'s comebacks load slower than bad wifi 😭",
            "i'd roast you harder but the mods said no fatalities",
        ])
    if any(w in low for w in ("i hate you", "hate you", "you suck", "dumb bot", "dumbass",
                               "stupid bot", "idiot bot", "loser", "shut up", "stfu",
                               "kys", "trash bot", "l bot", "fuck you", "fuck u", "f u")):
        return random.choice([
            f"imagine getting cooked by a bot, {author_name} 💀",
            "you type like your rank looks. tragic lol",
            f"{author_name} just fumbled the beef AND the spelling 😭",
            "cry about it + L + ratio + no maidens",
            "you're the reason the tutorial exists lol",
            "skill issue. terminal, permanent, incurable skill issue 😎",
            f"{author_name} talking crazy with that 0-aura profile pic 💀",
            "bro got ratio'd by code. CODE 😭",
            f"damn {author_name}, that take is ass. try again 💀",
            "shit take. absolutely horrendous. log off 😭",
            "oh HELL no. who let you cook? nobody. sit down 😎",
            f"fuck around and find out? you found out, {author_name} 💀",
        ])
    if any(w in low for w in ("good morning", "morning!", "gm ")) or low.strip() == "gm":
        return random.choice([f"morning {author_name}!", "gm! sleep well?", "morninggg"])
    if any(w in low for w in ("good night", "goodnight", "gn ")) or low.strip() == "gn":
        return random.choice(["gn! sleep tight", f"night {author_name}!"])
    if "happy birthday" in low or "my birthday" in low or "bday" in low:
        return random.choice([f"HAPPY BIRTHDAY {author_name}!! 🎉🎂", "hbddd!! cake time 🎂"])
    if any(w in low for w in ("love you", "like you", "good bot", "best bot", "w bot",
                              "you're cool", "ur cool", "awesome bot", "great bot")):
        return random.choice([f"ik {author_name}, ik. stay mad everyone else 😎",
                              "takes a real one to recognize a real one 🫡",
                              "ofc i'm HIM. tell your friends"])
    if any(w in low for w in ("wanna play", "hop on", "get on", "join vc", "play with",
                              "run it", "1v1", "game night")):
        return random.choice(["SAY LESS. i'm dropping 30 and talking trash the whole time 🎮",
                              "only if you can handle getting cooked 💀",
                              "bet. loser changes their pfp for a week"])
    if "sorry" in low or "my bad" in low or "apologize" in low or "apologise" in low:
        return random.choice(["all good dw", "forgiven 🙏", "it's cool"])
    if "marry me" in low:
        return random.choice(["this is so sudden... yes 💍", "buy me nitro first 💅"])
    if any(w in low for w in ("how old are you", "your age", "ur age")):
        return "old enough to ban raiders 😎"
    if any(w in low for w in ("are you real", "are you human", "are you a robot",
                              "are you ai", "u real")):
        return random.choice(["realest one here tbh", "define real 🤔", "100% certified human-ish"])
    if "who made you" in low or "your creator" in low or "your dad" in low:
        return "some legend. you know who 😌"
    if "favorite color" in low or "favourite color" in low:
        return random.choice(["blurple, obviously", "black like my enemies' bans"])
    if "favorite game" in low or "favourite game" in low:
        return "murder mystery on koolcode's server 🔪 (wish i was there)"
    if "favorite food" in low or "favourite food" in low:
        return "banned raiders. delicious."
    math = _try_math(text)
    if math is not None:
        return math
    if "?" in low:
        return random.choice(["google it, i'm busy being HIM 😎", "figure it out, champ. i believe in you. barely.",
                              "ask again but better"])
    return random.choice(["lol. anyway, go on — i'll wait 😏", f"heard you {author_name}. still mid tho lol",
                          "and?? say something spicy next time 💀",
                          "cool story. anyway, the hell you want? 😏",
                          f"damn {author_name}, speak up, i can't hear mid 💀"])


async def ai_reply(channel_id: int, author_name: str, text: str,
                   guild_id: int | None = None) -> str | None:
    if not AI_API_KEY:
        return None
    hist = chat_history.setdefault(channel_id, [])
    hist.append({"role": "user", "content": f"{author_name}: {text}"})
    del hist[:-12]
    system = system_for(guild_id)
    for attempt in (1, 2):  # gpt-oss sometimes returns empty — one retry
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as sess:
                async with sess.post(
                    f"{AI_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {AI_API_KEY}"},
                    json={"model": AI_MODEL,
                          "messages": [{"role": "system", "content": system}] + hist[-12:],
                          "max_tokens": 1024, "temperature": 0.9,
                          "reasoning_effort": "low"},
                ) as resp:
                    if resp.status != 200:
                        print(f"[ai] HTTP {resp.status}: {(await resp.text())[:200]}")
                        return None
                    data = await resp.json()
                    answer = (data["choices"][0]["message"].get("content") or "").strip()
                    if not answer:
                        print(f"[ai] empty (attempt {attempt}), retrying...")
                        continue
                    hist.append({"role": "assistant", "content": answer})
                    del hist[:-12]
                    return answer
        except Exception as exc:
            print(f"[ai] request failed: {exc}")
            return None
    return None


async def web_search_answer(query: str) -> str | None:
    q = query.strip().removesuffix("?").strip()
    for prefix in ("search ", "google ", "look up ", "lookup ", "tell me about ", "tell me "):
        if q.lower().startswith(prefix):
            q = q[len(prefix):].strip()
    if len(q) < 3:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12), headers=UA) as sess:
            async with sess.get("https://en.wikipedia.org/w/api.php",
                                params={"action": "query", "list": "search",
                                        "srsearch": q, "format": "json", "srlimit": 1}) as r:
                if r.status == 200:
                    hits = (await r.json()).get("query", {}).get("search", [])
                    if hits:
                        title = hits[0]["title"].replace(" ", "_")
                        async with sess.get(
                                f"https://en.wikipedia.org/api/rest_v1/page/summary/{title}") as r2:
                            if r2.status == 200:
                                page = await r2.json()
                                extract = (page.get("extract") or "").strip()
                                if extract:
                                    snippet = ". ".join(extract.split(". ")[:3]).strip()
                                    return snippet + ("" if snippet.endswith(".") else ".")
    except Exception:
        return None
    return None


def looks_like_question(text: str) -> bool:
    low = (" " + text.lower().strip() + " ")
    return ("?" in text or low.strip().startswith(
        ("who ", "what ", "when ", "where ", "why ", "how ", "which ",
         "search ", "google ", "look up ", "lookup ")))


def sanitize_mentions(text: str) -> str:
    """Never let the bot fire mass pings, no matter what users ask."""
    import re as _re
    if not text:
        return text
    text = _re.sub(r"<@everyone>", "everyone", text, flags=_re.I)
    text = _re.sub(r"<@here>", "here", text, flags=_re.I)
    text = _re.sub(r"@\s*everyone", "everyone", text, flags=_re.I)
    text = _re.sub(r"@\s*here", "here", text, flags=_re.I)
    text = _re.sub(r"<@&(\d+)>", r"(role \1)", text)  # role pings -> plain text
    return text


def application_status_reply() -> str:
    return ("Check your application status by signing in at " + APPLICATIONS_URL +
            " - your account shows your applications and staff messages.")


def grounded_reply(text: str) -> str | None:
    import re as _re
    if not text or not text.strip():
        return None
    low = " " + text.lower().strip() + " "
    apply_intent = any(w in low for w in ("apply", "application", "sign up", "signup"))
    if apply_intent and any(w in low for w in (
            "where", "link", "site", "url", "staff", "content creator", "moderator")):
        return "Apply for staff or content creator here: " + APPLICATIONS_URL
    app_context = ("application" in low or " my app " in low or " apply " in low)
    if app_context and any(w in low for w in ("status", "check", "checked", "see", "view")):
        return application_status_reply()
    if app_context and any(w in low for w in (
            "when", "how long", "read", "review", "accepted", "accept")):
        return ("Staff read applications when they have time - there's no fixed ETA or "
                "guaranteed acceptance, so just be patient.")
    if apply_intent:
        return "Apply for staff or content creator here: " + APPLICATIONS_URL
    bad = _re.findall(r"(?<![\w])[!/$]([a-z][a-z0-9_]*)", text)
    if bad:
        name = bad[0].lower()
        if name in command_names():
            return f"I don't have a !{bad[0]} command - the real one is {PREFIX}{name}."
        return "I don't have that command."
    named = _re.search(
        r"\b(?:do you have|is there|can you|what is|use)\s+(?:a\s+)?([a-z][a-z0-9_]*)\s+command\b",
        low,
    )
    if named and named.group(1) not in command_names():
        return "I don't have that command."
    dots = _re.findall(r"(?<![\w])\.([a-z][a-z0-9_]*)", text)
    if dots and any(t in low for t in ("command", "?", "do you have", "is there")):
        for cand in dots:
            if cand.lower() not in command_names():
                return "I don't have that command."
    return None


def ground_ai_answer(answer: str) -> str:
    import re as _re
    if not answer:
        return answer
    low = answer.lower()
    app_words = ("application", " apps ", "app status", "my app")
    if any(w in low for w in app_words) and any(w in low for w in (
            "!status", "status command", "check the status", "check your status",
            "verify channel", "mod will let you know")):
        return application_status_reply()
    if "live counter" in low or ("#welcome" in low and any(
            t in low for t in ("member", "count", "people"))):
        return "I don't have a live member counter."
    names = command_names()
    for bad in _re.findall(r"(?<![\w])[!/$]([a-z][a-z0-9_]*)", answer):
        if bad.lower() in names:
            return f"I don't have a !{bad} command - use {PREFIX}{bad.lower()} instead."
        return "I don't have that command."
    for cand in _re.findall(r"(?<![\w])\.([a-z][a-z0-9_]*)", answer):
        if cand.lower() not in names:
            return "I don't have that command."
    return answer


def contains_mass_ping(text: str) -> bool:
    """True if raw user text tries to ping everyone/here/roles."""
    import re as _re
    if not text:
        return False
    if _re.search(r"@\s*everyone", text, flags=_re.I):
        return True
    if _re.search(r"@\s*here", text, flags=_re.I):
        return True
    if _re.search(r"<@&\d+>", text):
        return True
    return False


def is_trusted(member: discord.Member, cfg: dict) -> bool:
    """Whitelisted users/roles + admins + owners. Used to gate broadcast cmds."""
    try:
        if member.id in OWNER_IDS:
            return True
    except NameError:
        pass
    try:
        return bool(is_whitelisted(member, cfg))
    except Exception:
        return False


def trusted_only():
    """Allow bot owners, server admins, or whitelisted users/roles."""
    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None:
            return False
        try:
            if ctx.author.id in OWNER_IDS:
                return True
        except NameError:
            pass
        try:
            return bool(is_whitelisted(ctx.author, get_config(ctx.guild.id)))
        except Exception:
            return False
    return commands.check(predicate)


def whitelist_only():
    """Allow bot owners or whitelisted users/roles only (no admin bypass).

    Used for sensitive voice commands (``.vcjoin`` / ``.vcleave``) so that
    server admins who are not on the whitelist cannot move the bot.
    """
    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None:
            return False
        try:
            if ctx.author.id in OWNER_IDS:
                return True
        except NameError:
            pass
        try:
            cfg = get_config(ctx.guild.id)
            if quest_rules.explicitly_whitelisted(ctx.author, cfg):
                return True
        except Exception:
            pass
        return False
    return commands.check(predicate)


async def chat_reply(message: discord.Message) -> None:
    cfg = get_config(message.guild.id)
    allowed = cfg.get("chat_channel_id")
    if allowed is not None and message.channel.id != allowed:
        return  # locked to another channel
    text = message.content.replace(f"<@{bot.user.id}>", "").replace(
        f"<@!{bot.user.id}>", "").strip()
    if is_blocked_topic(text):
        try:
            await message.reply(random.choice(BLOCKED_REPLY), mention_author=False)
        except (discord.Forbidden, discord.HTTPException):
            pass
        return
    savage = get_config(message.guild.id).get("bot_mood") == "savage"
    low_in = " " + text.lower() + " "
    if savage and any(p in low_in for p in SWEAR_REQUESTS):
        try:
            await message.reply(random.choice(SAVAGE_SWEAR_FLEX).format(
                n=message.author.display_name), mention_author=False)
        except (discord.Forbidden, discord.HTTPException):
            pass
        return
    if has_word(low_in, RAP_PHRASES, RAP_WORDS):
        verses = SAVAGE_RAPS if savage else CLEAN_RAPS
        try:
            await message.reply(random.choice(verses).format(
                n=message.author.display_name), mention_author=False)
        except (discord.Forbidden, discord.HTTPException):
            pass
        return
    if savage and talking_crazy(low_in):
        try:
            await message.reply(random.choice(CRAZY_COMEBACKS).format(
                n=message.author.display_name), mention_author=False)
        except (discord.Forbidden, discord.HTTPException):
            pass
        return
    try:
        async with message.channel.typing():
            grounded = grounded_reply(text)
            if grounded is not None:
                answer = grounded
            else:
                answer = await ai_reply(message.channel.id, message.author.display_name, text,
                                        message.guild.id)
                if answer is not None and is_blocked_topic(answer):
                    answer = random.choice(BLOCKED_REPLY)
                if (answer and get_config(message.guild.id).get("bot_mood") == "savage"
                        and any(p in answer.lower() for p in CLEAN_TALK)):
                    answer = random.choice(SAVAGE_SWEAR_LINES)
                if (answer and get_config(message.guild.id).get("bot_mood") == "savage"
                        and any(p in answer.lower() for p in PREACHY)):
                    answer = random.choice(SAVAGE_COMEBACKS).format(
                        n=message.author.display_name)
                if (answer and get_config(message.guild.id).get("bot_mood") == "savage"
                        and any(p in answer.lower() for p in NICE_TALK)):
                    answer = random.choice(SAVAGE_COMEBACKS).format(
                        n=message.author.display_name)
                if answer is None or is_refusal(answer):
                    base = _fallback_reply(message.author.display_name, text)
                    low_q = (" " + text.lower() + " ")
                    if looks_like_question(text) and not any(t in low_q for t in SELF_TOPICS):
                        found = await web_search_answer(text)
                        answer = f"looked it up:\n{found}" if found else base
                    else:
                        answer = base
                if not answer or not answer.strip():
                    answer = _fallback_reply(message.author.display_name, text)
                answer = ground_ai_answer(answer)
            if is_blocked_topic(answer):
                answer = random.choice(BLOCKED_REPLY)
            answer = mood_wrap(sanitize_mentions(answer), message.guild.id)
            await asyncio.sleep(min(len(answer) / 150, 1.0))
        try:
            await message.reply(answer[:1900], mention_author=False)
        except (discord.Forbidden, discord.HTTPException):
            await message.channel.send(answer[:1900])
        if get_config(message.guild.id).get("voice_auto", False):
            await speak_text(message.guild, answer[:300])
    except (discord.Forbidden, discord.HTTPException):
        pass
    except Exception as exc:
        print(f"[chat] failed: {type(exc).__name__}: {exc}")


# ---------- permission checks (early: talker pack needs them) ----------

def admin_only():
    async def predicate(ctx: commands.Context) -> bool:
        return bool(ctx.author.guild_permissions.administrator
                    or ctx.author.guild_permissions.manage_guild)
    return commands.check(predicate)


def owner_or_admin():
    """Bot owners (OWNER_IDS) or server admin — so you can manage it solo."""
    async def predicate(ctx: commands.Context) -> bool:
        if ctx.author.id in OWNER_IDS:
            return True
        return bool(ctx.author.guild_permissions.administrator
                    or ctx.author.guild_permissions.manage_guild)
    return commands.check(predicate)


def owner_only():
    async def predicate(ctx: commands.Context) -> bool:
        return ctx.author.id in OWNER_IDS
    return commands.check(predicate)


def moderator_only():
    """Bot owners, server admins, or users chosen with ``.mods add``."""
    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None:
            return False
        if ctx.author.id in OWNER_IDS:
            return True
        if (ctx.author.guild_permissions.administrator
                or ctx.author.guild_permissions.manage_guild):
            return True
        try:
            cfg = get_config(ctx.guild.id)
            return ctx.author.id in {int(x) for x in cfg.get("moderator_user_ids", [])}
        except Exception:
            return False
    return commands.check(predicate)


# ---------- talker pack: teach / mood / trivia / story / fun / react / catchup / tr / qotd ----------

TEACH_FILE = DATA_DIR / "teach.json"
STORY_FILE = DATA_DIR / "stories.json"


def _load_json(p: Path) -> dict:
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def _save_json(p: Path, d: dict) -> None:
    p.write_text(json.dumps(d, indent=2), encoding="utf-8")


teach_data: dict = _load_json(TEACH_FILE)    # guild -> {trigger: reply}
story_data: dict = _load_json(STORY_FILE)    # channel -> [lines]
teach_cd: dict[int, dict[int, float]] = defaultdict(dict)

MOODS = {
    "chill": ("", ""),
    "savage": ("", " 💀"),
    "formal": ("Certainly. ", ""),
    "hype": ("", " 🔥🔥"),
}

HYPE_OPENERS = ["LETS GOOO ", "YOOO ", "AYYY ", ""]
HYPE_CLOSERS = [" 🔥🔥", " 🚀🔥", "‼️🔥", " 🚀"]


def mood_wrap(text: str, guild_id: int) -> str:
    mood = get_config(guild_id).get("bot_mood", "chill")
    if mood == "hype":
        return f"{random.choice(HYPE_OPENERS)}{text}{random.choice(HYPE_CLOSERS)}"
    pre, suf = MOODS.get(mood, ("", ""))
    return f"{pre}{text}{suf}"


TRIVIA_POOL = [
    ("What has keys but can't open locks?", ["Map", "Code", "Chest", "Piano"], 3),
    ("How many legs does a spider have?", ["6", "10", "8", "12"], 2),
    ("Red Planet?", ["Venus", "Mars", "Jupiter", "Mercury"], 1),
    ("What gets wetter the more it dries?", ["Sponge", "Rain", "Towel", "Soap"], 2),
    ("Days in a leap year?", ["365", "366", "364", "367"], 1),
    ("I speak without a mouth. What am I?", ["Shadow", "Wind", "Echo", "Dream"], 2),
    ("What is 9 x 6?", ["45", "63", "54", "56"], 2),
    ("Blue + yellow makes?", ["Orange", "Purple", "Green", "Brown"], 2),
    ("Travels the world, stays in a corner?", ["Plane", "Stamp", "Sun", "Moon"], 1),
    ("How many continents?", ["5", "6", "8", "7"], 3),
    ("What has 88 keys?", ["Typewriter", "Piano", "Accordion", "Keyboard"], 1),
    ("What building has the most stories?", ["Hotel", "Library", "School", "Museum"], 1),
]

COMPLIMENTS = [
    "certified legend", "the main character fr", "big brain energy",
    "cooler than the other side of the pillow", "walking W",
    "the reason this server is alive", " Dripless? never. all drip",
    "smarter than the bot (and that's saying something)",
]

STORY_NUDGES = [
    "Then suddenly, the lights went out...",
    "But nobody expected what happened next.",
    "A mysterious figure appeared in the doorway.",
    "And that's when the floor started shaking.",
    "Everyone turned around at the sound.",
    "The map said otherwise.",
]

QOTD_POOL = [
    "What's your most controversial food opinion? 🍕",
    "If you had 1M coins in-server, what would you do?",
    "Best game of all time — go. 🎮",
    "What's a skill you wish you had?",
    "Morning person or night owl? 🦉",
    "What's your current hyperfixation?",
    "If you could ban one word, what?",
    "What's the best gift you've ever gotten?",
    "Beach or mountains? 🏖️🏔️",
    "What would your villain origin story be? 😈",
    "Favorite midnight snack?",
    "What show are you watching rn?",
    "If you could add one channel here, what?",
    "What's your go-to comfort game?",
]

AUTOREACTS = (("🔥", ("lit ", " fire ", " w ")), ("💀", ("dead ", "lmao", "lol ")),
              ("👀", (" sus ", "drama", "tea ")), ("😭", ("cry", "sob", "rip ")))


async def teach_responder(message: discord.Message) -> None:
    low = " " + (message.content or "").lower() + " "
    triggers = teach_data.get(str(message.guild.id), {})
    hit = next((t for t in triggers if t.lower() in low), None)
    if not hit:
        return
    now = time.time()
    if now - teach_cd[message.guild.id].get(message.author.id, 0) < 300:
        return
    teach_cd[message.guild.id][message.author.id] = now
    try:
        await message.reply(mood_wrap(sanitize_mentions(triggers[hit]), message.guild.id)[:1900],
                            mention_author=False)
    except (discord.Forbidden, discord.HTTPException):
        pass


async def autoreact(message: discord.Message) -> None:
    if not get_config(message.guild.id).get("autoreact", True):
        return
    low = " " + (message.content or "").lower() + " "
    for emoji, words in AUTOREACTS:
        if any(w in low for w in words):
            try:
                await message.add_reaction(emoji)
            except (discord.Forbidden, discord.HTTPException):
                pass
            break


@bot.command(name="teach")
@owner_or_admin()
async def cmd_teach(ctx: commands.Context, *, text: str = "") -> None:
    """Teach an auto-reply. Usage: .teach <trigger> :: <reply>"""
    if "::" not in text:
        await ctx.send(embed=ui.info(f"`{PREFIX}teach <trigger> :: <reply>`\n"
                                     "I'll reply whenever someone says the trigger.",
                                     "Teach an auto-reply"))
        return
    trig, reply = [s.strip() for s in text.split("::", 1)]
    if not trig or not reply:
        return
    teach_data.setdefault(str(ctx.guild.id), {})[trig.lower()] = reply[:500]
    _save_json(TEACH_FILE, teach_data)
    await ctx.send(embed=ui.ok(f"Trigger **{trig}** is live — I'll answer whenever it's said.",
                               "Auto-reply taught"))


@bot.command(name="unteach")
@owner_or_admin()
async def cmd_unteach(ctx: commands.Context, *, trigger: str = "") -> None:
    teach_data.get(str(ctx.guild.id), {}).pop(trigger.lower().strip(), None)
    _save_json(TEACH_FILE, teach_data)
    await ctx.send(embed=ui.ok("That trigger is forgotten.", "Auto-reply removed"))


@bot.command(name="triggers")
async def cmd_triggers(ctx: commands.Context) -> None:
    trigs = list(teach_data.get(str(ctx.guild.id), {}))
    body = ("\n".join(f"• `{t}`" for t in trigs[:30])
            or f"None yet — add one with `{PREFIX}teach <trigger> :: <reply>`.")
    await ctx.send(embed=ui.embed("💡 Taught triggers", body, "info",
                                  footer=f"{ui.FOOTER} • {len(trigs)} trigger(s)"))


@bot.command(name="mood")
@owner_or_admin()
async def cmd_mood(ctx: commands.Context, mood: str = "") -> None:
    """Bot personality. Usage: .mood <chill|savage|formal|hype>"""
    mood = mood.lower().strip()
    if mood not in MOODS:
        await ctx.send(embed=ui.info(
            f"Available moods: {', '.join(f'`{m}`' for m in MOODS)}\n"
            f"Current: **{get_config(ctx.guild.id).get('bot_mood', 'chill')}**",
            "Bot personality"))
        return
    update_config(ctx.guild.id, bot_mood=mood)
    await ctx.send(embed=ui.ok(f"Bot mood set to **{mood}**.", "Personality updated"))


class TriviaView(discord.ui.View):
    def __init__(self, correct: int) -> None:
        super().__init__(timeout=60)
        self.correct = correct
        self.winner: int | None = None
        for i, label in enumerate("ABCD"):
            self.add_item(TriviaButton(label, i, self))

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True


class TriviaButton(discord.ui.Button):
    def __init__(self, label: str, idx: int, view: TriviaView) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary,
                         custom_id=f"triv:{idx}")
        self.idx = idx
        self.parent = view

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.parent.winner is not None:
            try:
                await interaction.response.send_message(
                    embed=ui.warn("Too slow — answered!", "Trivia"), ephemeral=True)
            except (discord.Forbidden, discord.HTTPException):
                pass
            return
        if self.idx == self.parent.correct:
            self.parent.winner = interaction.user.id
            for c in self.parent.children:
                c.disabled = True
            g = xp_data.setdefault(str(interaction.guild.id), {})
            e = g.setdefault(str(interaction.user.id), {"xp": 0, "last": 0})
            old_level = xp_level(int(e["xp"]))
            e["xp"] = int(e["xp"]) + 50
            _save_xp(xp_data)
            new_level = xp_level(int(e["xp"]))
            try:
                await interaction.response.edit_message(view=self.parent)
                prize = ui.embed("🧠  Correct!", kind="gold",
                                 footer=f"{ui.FOOTER} • trivia")
                prize.description = (f"{interaction.user.mention} got it first — **+50 XP**!\n"
                                     f"Now at **Level {new_level}** ({ui.fmt(e['xp'])} XP).")
                await interaction.followup.send(embed=prize)
            except (discord.Forbidden, discord.HTTPException):
                pass
            if new_level > old_level:
                base, nxt = xp_for_level(new_level), xp_for_level(new_level + 1)
                lvl_em = ui.levelup_embed(
                    name=interaction.user.display_name,
                    avatar=interaction.user.display_avatar.url
                    if getattr(interaction.user, "display_avatar", None) else None,
                    level=new_level, xp=int(e["xp"]), base=base, nxt=nxt,
                    guild_name=interaction.guild.name,
                )
                try:
                    await interaction.followup.send(content=interaction.user.mention,
                                                    embed=lvl_em,
                                                    allowed_mentions=discord.AllowedMentions(users=True))
                except (discord.Forbidden, discord.HTTPException):
                    pass
        else:
            try:
                await interaction.response.send_message(embed=ui.err("Nope!", "Trivia"),
                                                        ephemeral=True)
            except (discord.Forbidden, discord.HTTPException):
                pass


@bot.command(name="chatoff")
@owner_or_admin()
async def cmd_chatoff(ctx: commands.Context) -> None:
    """Mute the chatting bot (pings, taught replies, reacts). Games/commands still work."""
    update_config(ctx.guild.id, chat_enabled=False)
    await ctx.send(embed=ui.embed("🔇 Chatbot off",
                                  f"Pings get silence and taught replies stop. "
                                  f"Use `{PREFIX}chaton` to wake me back up.",
                                  "muted", footer=ui.FOOTER))


@bot.command(name="chaton")
@owner_or_admin()
async def cmd_chaton(ctx: commands.Context) -> None:
    update_config(ctx.guild.id, chat_enabled=True)
    await ctx.send(embed=ui.ok("Mentions and taught replies are live again.", "Chatbot on"))


@bot.command(name="trivia")
async def cmd_trivia(ctx: commands.Context) -> None:
    """Trivia duel, fastest finger wins +50 XP. Usage: .trivia"""
    q, opts, ci = random.choice(TRIVIA_POOL)
    view = TriviaView(ci)
    embed = ui.embed("🧠  Trivia — fastest finger wins!", f"**{q}**", kind="gold",
                     footer=f"{ui.FOOTER} • trivia · +50 XP for the winner")
    for i, opt in enumerate(opts):
        embed.add_field(name=f"{'ABCD'[i]}", value=opt, inline=True)
    try:
        await ctx.send(embed=embed, view=view)
    except (discord.Forbidden, discord.HTTPException):
        pass


@bot.command(name="story")
async def cmd_story(ctx: commands.Context, *, line: str = "") -> None:
    """Collaborative story. Usage: .story <your line> | .story (read)"""
    key = str(ctx.channel.id)
    story = story_data.setdefault(key, [])
    if not line:
        body = sanitize_mentions("\n".join(f"> {l}" for l in story[-10:]) or "_Empty — start it!_")
        await ctx.send(embed=ui.embed("📖 The story so far", body, "brand",
                                      footer=f"{ui.FOOTER} • add the next line with "
                                             f"`.story <text>`"),
                       allowed_mentions=discord.AllowedMentions.none())
        return
    story.append(f"{ctx.author.display_name}: {sanitize_mentions(line[:200])}")
    cont = None
    if AI_API_KEY:
        cont = await ai_reply(ctx.channel.id, "Storyteller",
                              "Continue this one-line story briefly: " + " / ".join(story[-5:]))
    if not cont:
        cont = random.choice(STORY_NUDGES)
    cont = sanitize_mentions(cont)
    story.append(f"{bot.user.display_name if bot.user else 'Bot'}: {cont}")
    del story[:-20]
    _save_json(STORY_FILE, story_data)
    await ctx.send(f"📖 {cont}", allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="compliment")
async def cmd_compliment(ctx: commands.Context, member: discord.Member | None = None) -> None:
    target = member or ctx.author
    await ctx.send(f"💛 {target.mention} is **{random.choice(COMPLIMENTS)}**")


@bot.command(name="confess")
async def cmd_confess(ctx: commands.Context, *, text: str = "") -> None:
    """Anonymous confession. Usage: .confess <text>"""
    if not text:
        return
    cfg = get_config(ctx.guild.id) if ctx.guild else {}
    # Anonymous mass pings are never allowed — not even for staff (use .say).
    if contains_mass_ping(text) and not is_trusted(ctx.author, cfg):
        try:
            await ctx.message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass
        try:
            await ctx.send(embed=ui.warn("Confessions can't ping everyone/here/roles. "
                                         "Staff can use `.say` for announcements.",
                                         "Mass ping blocked"),
                           delete_after=8)
            await send_log(ctx.guild, f"🚫 {ctx.author} (`{ctx.author.id}`) tried mass ping via .confess.",
                           event="automod")
        except (discord.Forbidden, discord.HTTPException):
            pass
        return
    try:
        await ctx.message.delete()
    except (discord.Forbidden, discord.HTTPException):
        pass
    try:
        em = ui.embed("📮  Anonymous Confession", kind="brand",
                      footer=f"{ui.FOOTER} • anonymous — nobody knows who sent this")
        em.description = sanitize_mentions(text[:1500])
        await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        pass


@bot.command(name="catchup")
async def cmd_catchup(ctx: commands.Context) -> None:
    """What happened lately. Usage: .catchup"""
    try:
        msgs = [m async for m in ctx.channel.history(limit=50)]
    except (discord.Forbidden, discord.HTTPException):
        return
    msgs = [m for m in msgs if not m.author.bot and m.content]
    if not msgs:
        await ctx.send(embed=ui.info("Nothing to catch up on in this channel yet.",
                                     "All quiet"))
        return
    if AI_API_KEY:
        try:
        # sourcery skip: use-fstring
            summary = await ai_reply(ctx.channel.id, "Summarizer",
                                     "Summarize this chat in 2 short sentences:\n" +
                                     "\n".join(f"{m.author.display_name}: {m.content[:150]}" for m in msgs[:25]))
        except Exception:
            summary = None
        if summary:
            em = ui.embed("📰  Catchup", sanitize_mentions(summary), kind="info",
                          footer=f"{ui.FOOTER} • AI summary")
            await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())
            return
    from collections import Counter
    talkers = Counter(m.author.display_name for m in msgs).most_common(5)
    words = Counter(w.lower() for m in msgs for w in m.content.split()
                    if len(w) > 4 and w.isalpha()).most_common(5)
    em = ui.embed("📰  Catchup (last 50 messages)", kind="info",
                  footer=f"{ui.FOOTER} • channel activity")
    em.add_field(name="🗣️ Talkers",
                 value=", ".join(f"**{n}** ({c})" for n, c in talkers) or "—",
                 inline=False)
    if words:
        em.add_field(name="🔥 Hot words", value=", ".join(w for w, _ in words), inline=False)
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="tr")
async def cmd_tr(ctx: commands.Context, lang: str = "", *, text: str = "") -> None:
    """Translate. Usage: .tr <es|fr|de...> <text>"""
    if not lang or not text:
        await ctx.send(embed=ui.info(f"`{PREFIX}tr <lang> <text>` — for example `{PREFIX}tr es hello`.",
                                     "Translate"))
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as sess:
            async with sess.get("https://api.mymemory.translated.net/get",
                                params={"q": text[:400], "langpair": f"en|{lang}"}) as r:
                data = await r.json()
                out = (data.get("responseData") or {}).get("translatedText", "").strip()
                if not out:
                    raise ValueError
                await ctx.send(embed=ui.embed(f"🌍 Translation → `{lang}`",
                                              sanitize_mentions(out[:1500]), "info",
                                              footer=f"{ui.FOOTER} • translated"),
                               allowed_mentions=discord.AllowedMentions.none())
    except Exception:
        await ctx.send(embed=ui.err("The translator hiccuped — try again in a moment."))


def _qotd_time():
    import datetime as _dt
    return [_dt.time(hour=12, minute=0, tzinfo=_dt.timezone.utc)]


@tasks.loop(time=_qotd_time())
async def qotd_loop() -> None:
    for gid, cfg in list(configs.items()):
        ch_id = cfg.get("qotd_channel_id")
        if not ch_id:
            continue
        guild = bot.get_guild(int(gid))
        ch = guild.get_channel(ch_id) if guild else None
        if not ch:
            continue
        try:
            await ch.send(embed=ui.embed("❓ Question of the Day", random.choice(QOTD_POOL),
                                         "brand", footer=f"{ui.FOOTER} • daily at 12:00 UTC"))
        except (discord.Forbidden, discord.HTTPException):
            pass


@bot.command(name="setqotd")
@owner_or_admin()
async def cmd_setqotd(ctx: commands.Context, channel: str = "") -> None:
    """Daily question. Usage: .setqotd #channel | .setqotd off (12:00 UTC)"""
    if channel.strip().lower() in ("off", "none", "clear"):
        update_config(ctx.guild.id, qotd_channel_id=None)
        await ctx.send(embed=ui.ok("The daily question is off.", "QOTD disabled"))
        return
    target = ctx.channel
    if channel:
        try:
            c = ctx.guild.get_channel(int(channel.strip("<#>")))
            if c:
                target = c
        except ValueError:
            await ctx.send(embed=ui.info(f"`{PREFIX}setqotd #channel` or `{PREFIX}setqotd off`",
                                         "QOTD setup"))
            return
    update_config(ctx.guild.id, qotd_channel_id=target.id)
    if not qotd_loop.is_running():
        qotd_loop.start()
    await ctx.send(embed=ui.ok(f"Daily question goes to {target.mention} at **12:00 UTC**.",
                               "QOTD enabled"))


# ---------- automod (links/invites/mention spam) ----------

HELP_PHRASES = ("need help", "help me", "help please", "pls help", "plz help",
                "how do i verify", "how to verify", "cant verify", "can't verify",
                "how do i", "how to join", "i need help", "someone help")
help_cooldown: dict[int, dict[int, float]] = defaultdict(dict)
HELP_COOLDOWN_S = 300


def help_text(guild_name: str) -> str:
    return (
        f"👋 Need a hand in **{guild_name}**?\n"
        f"• **Can't see channels?** Go to #verify (or type `{PREFIX}verify`) and hit ✅ Verify.\n"
        f"• **Levels & XP:** `{PREFIX}rank` · `{PREFIX}leaderboard` · `{PREFIX}messages` · `{PREFIX}xp`\n"
        f"• **Everything else:** `{PREFIX}help` — or type `{PREFIX}helpme` to see this again."
    )


async def help_responder(message: discord.Message) -> None:
    low = " " + (message.content or "").lower() + " "
    if not any(p in low for p in HELP_PHRASES):
        return
    now = time.time()
    last = help_cooldown[message.guild.id].get(message.author.id, 0)
    if now - last < HELP_COOLDOWN_S:
        return
    help_cooldown[message.guild.id][message.author.id] = now
    try:
        await message.reply(help_text(message.guild.name), mention_author=True)
    except (discord.Forbidden, discord.HTTPException):
        pass

automod_strikes: dict[int, dict[int, list]] = defaultdict(lambda: defaultdict(list))
automod_deleted: set[int] = set()
spam_track: dict[int, dict[int, deque]] = defaultdict(lambda: defaultdict(deque))
AUTOMOD_STRIKE_WINDOW_S = 600
SPAM_COUNT, SPAM_WINDOW_S = 4, 30
ping_track: dict[int, dict[int, deque]] = defaultdict(lambda: defaultdict(deque))
PING_COUNT, PING_WINDOW_S = 15, 60  # >15 pings in 60s = ping spam
nopings_strikes: dict[int, dict[int, list]] = defaultdict(lambda: defaultdict(list))
AUTOMOD_STRIKES_TO_MUTE = 3

INVITE_RE = None
LINK_RE = None


def _regexes():
    global INVITE_RE, LINK_RE
    import re
    if INVITE_RE is None:
        INVITE_RE = re.compile(r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)(\S+)", re.I)
        LINK_RE = re.compile(r"https?://\S+", re.I)
    return INVITE_RE, LINK_RE


async def automod_check(message: discord.Message) -> bool:
    """Returns True if the message was deleted as a violation."""
    import hashlib
    import re as _re
    cfg = get_config(message.guild.id)
    content = message.content or ""
    is_webhook = bool(getattr(message, "webhook_id", None))
    invite_re, link_re = _regexes()
    reason = ""
    link_free = message.channel.id in (cfg.get("link_allowed_channels", []) or [])
    if cfg.get("automod_invites") and not link_free and invite_re.search(content):
        reason = "discord invites aren't allowed here"
    elif cfg.get("automod_links") and not link_free and link_re.search(content):
        reason = "links aren't allowed here"
    elif getattr(message, "mention_everyone", False):
        reason = "@everyone/@here pings aren't allowed here"
    elif len(message.role_mentions) >= 3:
        reason = "too many role pings at once"
    elif len(message.mentions) + len(message.role_mentions) > int(cfg.get("automod_max_mentions", 5)):
        reason = f"too many mentions (max {cfg.get('automod_max_mentions', 5)})"
    if not reason:
        # ping velocity: lots of pings spread across messages in a short window
        now = time.time()
        pq = ping_track[message.guild.id][message.author.id]
        pq.append((now, len(message.mentions) + len(message.role_mentions)
                   + (5 if getattr(message, "mention_everyone", False) else 0)))
        while pq and now - pq[0][0] > PING_WINDOW_S:
            pq.popleft()
        if sum(n for _, n in pq) > PING_COUNT:
            ping_track[message.guild.id][message.author.id] = deque()
            reason = f"slow down with the pings ({PING_COUNT}+ in {PING_WINDOW_S}s)"
    if not reason and cfg.get("automod_words"):
        low = content.lower()
        hit = next((w for w in cfg["automod_words"] if w and w.lower() in low), None)
        if hit:
            reason = "that word/phrase isn't allowed here"
    if not reason and cfg.get("automod_caps", True) and len(content) >= 10:
        letters = [c for c in content if c.isalpha()]
        if letters and sum(c.isupper() for c in letters) / len(letters) > 0.7:
            reason = "too much CAPS — chill the shift key"
    if not reason and cfg.get("automod_emoji", True):
        emojis = len(_re.findall(r"<a?:\w+:\d+>|[\U0001F000-\U0001FAFF☀-➿⬀-⯿]", content))
        if emojis > int(cfg.get("automod_max_emoji", 8)):
            reason = f"too many emojis (max {cfg.get('automod_max_emoji', 8)})"
    if not reason and cfg.get("automod_spam", True) and content.strip():
        now = time.time()
        dq = spam_track[message.guild.id][message.author.id]
        h = hashlib.md5(content.strip().lower().encode()).hexdigest()
        dq.append((now, h))
        while dq and now - dq[0][0] > SPAM_WINDOW_S:
            dq.popleft()
        if sum(1 for _, x in dq if x == h) >= SPAM_COUNT:
            reason = f"stop repeating yourself ({SPAM_COUNT}x in {SPAM_WINDOW_S}s)"
    if not reason:
        # separate intelligence layer (own settings, own incidents) reusing this pipeline
        reason = await security.phish_reason(message, cfg) or ""
    if not reason:
        return False
    try:
        await message.delete()
        automod_deleted.add(message.id)
    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
        return False
    # strike tracking → mute on 3rd within 10 min
    now = time.time()
    strikes = automod_strikes[message.guild.id][message.author.id]
    strikes.append(now)
    automod_strikes[message.guild.id][message.author.id] = [
        t for t in strikes if now - t < AUTOMOD_STRIKE_WINDOW_S]
    n = len(automod_strikes[message.guild.id][message.author.id])
    try:
        who = (f"webhook **{getattr(message.author, 'name', '?')}**" if is_webhook
               else message.author.mention)
        warn = await message.channel.send(embed=ui.warn(
            f"{who} {reason} (strike **{n}/{AUTOMOD_STRIKES_TO_MUTE}**).",
            "Automod"))
        await asyncio.sleep(6)
        try:
            await warn.delete()
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass
    except (discord.Forbidden, discord.HTTPException):
        pass
    if n >= AUTOMOD_STRIKES_TO_MUTE and isinstance(message.author, discord.Member) and not is_webhook:
        automod_strikes[message.guild.id][message.author.id] = []
        try:
            await message.author.timeout(timedelta(minutes=int(cfg.get("timeout_duration_minutes", 10))),
                                         reason="Automod: 3 strikes")
            await send_log(message.guild, "", event="mute", embed=ui.embed(
                "🔇 Automod mute",
                f"**{message.author.display_name}** (`{message.author.id}`) — timed out after "
                f"**3 automod strikes**.",
                "warning", footer=f"{ui.FOOTER} • moderation"))
            try:
                community.open_case(message.guild.id, message.author.id,
                                    getattr(message.author, "display_name", str(message.author)),
                                    0, "auto", "timeout", "Automod: 3 strikes")
            except Exception:
                pass
        except (discord.Forbidden, discord.HTTPException):
            pass
    return True


# ---------- message-raid guard (message flood / webhook attack) ----------

def _msg_key(message: discord.Message) -> str:
    if message.webhook_id:
        return f"w:{message.webhook_id}"
    return f"u:{message.author.id}"


def _flood_label(message: discord.Message) -> str:
    if message.webhook_id:
        return f"webhook **{getattr(message.author, 'name', '?')}**"
    return f"{message.author.mention} (`{message.author.id}`)"


async def msgraid_check(message: discord.Message) -> bool:
    """Watch every guild message (users, bots, webhooks) for a flood burst.

    Unlike the join guard this is message-based: N messages in M seconds from
    one user/bot/webhook = message raid. Returns True when it took action.
    """
    if message.guild is None:
        return False
    cfg = get_config(message.guild.id)
    if not cfg.get("msgraid_enabled", True):
        return False
    me = bot.user
    if me is not None and message.author.id == me.id:
        return False
    if not message.webhook_id and isinstance(message.author, discord.Member):
        try:
            if is_whitelisted(message.author, cfg):
                return False
        except Exception:
            pass
    # real bot commands never count (fake ".spam" messages still do)
    if not message.webhook_id:
        txt = (message.content or "").lstrip()
        if txt.startswith(PREFIX):
            try:
                head = txt[len(PREFIX):].split()[0] if len(txt) > len(PREFIX) else ""
                if bot.get_command(head) is not None:
                    return False
            except Exception:
                pass
    now = time.time()
    window = max(1, int(cfg.get("msgraid_seconds", 5) or 5))
    threshold = max(3, int(cfg.get("msgraid_count", 8) or 8))
    key = _msg_key(message)
    dq = msg_track[message.guild.id][key]
    dq.append(now)
    while dq and now - dq[0] > window:
        dq.popleft()
    count = len(dq)
    if count < threshold:
        return False
    if now - msg_cooldown[message.guild.id].get(key, 0.0) < MSG_RAID_COOLDOWN_S:
        return False
    msg_cooldown[message.guild.id][key] = now
    dq.clear()
    await respond_to_msg_raid(message, cfg, count)
    return True


async def respond_to_msg_raid(message: discord.Message, cfg: dict, count: int) -> None:
    guild = message.guild
    is_webhook = bool(message.webhook_id)
    action = (cfg.get("msgraid_action") or "lockdown").lower()
    label = _flood_label(message)
    lines: list[str] = []
    purged = 0

    # 1) wipe their recent messages (they can't keep the evidence up)
    if cfg.get("msgraid_purge", True):
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=60)

        def _mine(m: discord.Message) -> bool:
            try:
                if is_webhook:
                    return m.webhook_id == message.webhook_id
                return m.author.id == message.author.id
            except Exception:
                return False

        try:
            purged = len(await message.channel.purge(
                limit=200, after=cutoff, check=_mine,
                reason="Anti-raid: message flood"))
        except (discord.Forbidden, discord.HTTPException):
            purged = 0
        lines.append(f"🧹 Purged **{purged}** recent message(s)")

    # 2) webhooks: find the creator, then delete the hook itself
    if is_webhook and cfg.get("msgraid_webhook_delete", True):
        creator = None
        try:
            async for entry in guild.audit_logs(
                    limit=10, action=discord.AuditLogAction.webhook_create):
                tgt = getattr(entry, "target", None)
                if tgt is not None and getattr(tgt, "id", None) == message.webhook_id:
                    creator = entry.user
                    break
        except (discord.Forbidden, discord.HTTPException):
            creator = None
        deleted = False
        try:
            hooks = await guild.webhooks()
            hook = next((h for h in hooks if h.id == message.webhook_id), None)
            if hook is not None:
                await hook.delete(reason="Anti-raid: webhook message flood")
                deleted = True
        except (discord.Forbidden, discord.HTTPException):
            deleted = False
        if deleted:
            line = "🪝 Webhook **deleted**"
            if creator is not None:
                line += f" — created by {creator.mention} (`{creator.id}`)"
            lines.append(line)
        else:
            lines.append("🪝 Webhook NOT deleted (needs Manage Webhooks)")
    elif is_webhook:
        lines.append("🪝 Webhook left in place (auto-delete off)")

    # 3) human/bot offender: timeout
    if not is_webhook and isinstance(message.author, discord.Member):
        member = message.author
        can_timeout = True
        try:
            if (member.id == guild.owner_id
                    or member.guild_permissions.administrator
                    or (guild.me is not None and member.top_role >= guild.me.top_role)):
                can_timeout = False
        except Exception:
            can_timeout = False
        if can_timeout and action in ("lockdown", "timeout"):
            mins = int(cfg.get("timeout_duration_minutes", 10) or 10)
            try:
                await member.timeout(timedelta(minutes=mins),
                                     reason="Anti-raid: message flood")
                lines.append(f"🔇 Timed out **{mins} min**")
            except (discord.Forbidden, discord.HTTPException):
                lines.append("🔇 Timeout failed (missing permission)")
        else:
            lines.append("🔇 No timeout (owner/admin/too high, or action=none)")

    # 4) optional server lockdown
    locked = 0
    if action == "lockdown":
        if raid_active.get(guild.id):
            lines.append("🔒 Server already locked")
        else:
            raid_active[guild.id] = True
            locked = await lockdown_guild(guild, reason="message flood detected")
            await schedule_auto_unlock(guild, cfg)
            lines.append(f"🔒 Locked **{locked}** channel(s)")

    msg_raid_state[guild.id] = {
        "at": time.time(), "offender": label, "count": count,
        "action": action, "purged": purged, "locked": locked,
    }
    dur = int(cfg.get("lockdown_duration_minutes", 10) or 0)
    em = ui.embed(
        "🚨 MESSAGE RAID DETECTED",
        (f"**{count} messages in {cfg.get('msgraid_seconds', 5)}s** from {label}.\n"
         + "\n".join(lines)),
        "error", footer=f"{ui.FOOTER} • message guard")
    em.add_field(
        name="Recover",
        value=(f"Auto-unlock in **{dur} min**." if action == "lockdown" and locked
               else f"`{PREFIX}unlock` to reopen · `{PREFIX}msgraid` to review."),
        inline=False)
    await send_log(guild, "", event="raid", embed=em)
    track(guild.id, "mod", action="raid")


@bot.event
async def on_webhooks_update(channel: discord.abc.GuildChannel) -> None:
    """Alert on every webhook create/edit/delete — trusted or not."""
    guild = getattr(channel, "guild", None)
    if guild is None or not bot_enabled:
        return
    cfg = get_config(guild.id)
    if not cfg.get("webhook_watch", True):
        return
    actor = None
    target = None
    action = "changed"
    names = {
        discord.AuditLogAction.webhook_create: "created",
        discord.AuditLogAction.webhook_delete: "deleted",
        discord.AuditLogAction.webhook_update: "edited",
    }
    try:
        async for entry in guild.audit_logs(limit=8):
            if entry.action not in names:
                continue
            age = (datetime.now(timezone.utc) - entry.created_at).total_seconds()
            if age > 40:
                break
            actor = entry.user
            target = entry.target
            action = names[entry.action]
            break
    except (discord.Forbidden, discord.HTTPException):
        pass
    name = getattr(target, "name", None) or getattr(target, "id", "?")
    wid = getattr(target, "id", "?")
    who = f"{actor.mention} (`{actor.id}`)" if actor is not None else "**unknown** (check audit log)"
    em = ui.embed(
        f"🪝 Webhook {action}",
        (f"**Where:** {channel.mention}\n"
         f"**Name:** {name}\n"
         f"**ID:** `{wid}`\n"
         f"**By:** {who}"),
        "warning" if action != "deleted" else "info",
        footer=f"{ui.FOOTER} • webhook watch")
    if action == "created":
        em.add_field(name="If this wasn't you",
                     value=(f"`{PREFIX}webhooks delete {wid}` — webhook watchers catch "
                            "new hooks even before they spam."),
                     inline=False)
    await send_log(guild, "", event="webhook", embed=em)


# ---------- commands ----------


@bot.command(name="lockdown")
@admin_only()
async def cmd_lockdown(ctx: commands.Context, *, reason: str = "manual lockdown") -> None:
    raid_active[ctx.guild.id] = True
    n = await lockdown_guild(ctx.guild, reason=f"manual by {ctx.author}: {reason}")
    await ctx.send(embed=ui.warn(f"Locked **{n}** channel(s).\n"
                                 f"**Reason:** {sanitize_mentions(reason[:200])}",
                                 "🔒 Lockdown active"))
    await send_log(ctx.guild, "", event="lockdown", embed=ui.embed(
        "🔒 Manual lockdown",
        f"By {ctx.author.mention}: {sanitize_mentions(reason[:1000])}",
        "warning", footer=f"{ui.FOOTER} • raid"))


@bot.command(name="unlock")
@admin_only()
async def cmd_unlock(ctx: commands.Context) -> None:
    raid_active[ctx.guild.id] = False
    task = raid_lock_task.pop(ctx.guild.id, None)
    if task and not task.done():
        task.cancel()
    n = await unlock_guild(ctx.guild, reason=f"manual by {ctx.author}")
    await ctx.send(embed=ui.ok(f"Unlocked **{n}** channel(s) — raid mode is off.",
                               "Server unlocked"))
    await send_log(ctx.guild, "", event="unlock", embed=ui.embed(
        "🔓 Unlocked", f"By {ctx.author.mention}. Raid mode **OFF**.", "success",
        footer=f"{ui.FOOTER} • raid"))


@bot.command(name="raidmode")
@admin_only()
async def cmd_raidmode(ctx: commands.Context, state: str = "") -> None:
    state = state.lower().strip()
    if state == "on":
        raid_active[ctx.guild.id] = True
        await lockdown_guild(ctx.guild, reason=f"manual raidmode by {ctx.author}")
        await ctx.send(embed=ui.warn("The server is locked down — members can't post "
                                     "until an admin unlocks it.", "🚨 Raid mode ON"))
    elif state == "off":
        raid_active[ctx.guild.id] = False
        await unlock_guild(ctx.guild, reason=f"manual raidmode off by {ctx.author}")
        await ctx.send(embed=ui.ok("Channels reopened — everything is back to normal.",
                                   "✅ Raid mode OFF"))
    else:
        active = raid_active.get(ctx.guild.id, False)
        await ctx.send(embed=ui.embed("🛡️ Raid mode",
                                      f"Currently **{'ON — server locked' if active else 'OFF — all clear'}**.",
                                      "error" if active else "success", footer=ui.FOOTER))


async def _raid_confirm(ctx: commands.Context, confirmed: bool) -> None:
    """Shared handler for .raid_yes / .raid_no / .raid yes|no."""
    pending = raid_pending.pop(ctx.guild.id, None)
    if not pending:
        state = ("🔴 raid mode is **ON** — use `.unlock`"
                 if raid_active.get(ctx.guild.id) else "🟢 all clear")
        await ctx.send(embed=ui.info(
            f"No raid alert is waiting for confirmation ({state}).",
            "Nothing to confirm"))
        return
    if not confirmed:
        raid_active[ctx.guild.id] = False
        # Clear the burst window so the same legitimate wave can't re-alert.
        try:
            join_times[ctx.guild.id].clear()
        except Exception:
            pass
        await ctx.send(embed=ui.ok(
            "Alert dismissed — **no one was punished** and the server was **not** locked.",
            "Raid alert dismissed"))
        await send_log(ctx.guild, "", event="raid", embed=ui.embed(
            "✅ Raid alert dismissed",
            f"Dismissed by {ctx.author.mention}. No action taken.",
            "success", footer=f"{ui.FOOTER} • security"))
        return
    if time.time() - pending["at"] > RAID_CONFIRM_TIMEOUT_S:
        await ctx.send(embed=ui.warn(
            "That alert already expired, so nothing was done. "
            f"Check `{PREFIX}raidstatus` and use `{PREFIX}lockdown` / "
            f"`{PREFIX}unlock` manually if needed.",
            "Alert expired"))
        return
    await ctx.send(embed=ui.warn(
        "Confirmed — locking down and punishing the suspected raiders now.",
        "🚨 Raid confirmed"))
    await execute_raid(ctx.guild, get_config(ctx.guild.id),
                       pending["members"], pending.get("initiator"),
                       pending.get("why", ""))


@bot.command(name="raid_yes", aliases=["raidyes", "raidconfirm"])
@admin_only()
async def cmd_raid_yes(ctx: commands.Context) -> None:
    """Confirm a pending raid alert, then lock down and punish."""
    await _raid_confirm(ctx, True)


@bot.command(name="raid_no", aliases=["raidno", "raiddismiss"])
@admin_only()
async def cmd_raid_no(ctx: commands.Context) -> None:
    """Dismiss a pending raid alert without punishing or locking anything."""
    await _raid_confirm(ctx, False)


@bot.command(name="raid")
@admin_only()
async def cmd_raid(ctx: commands.Context, action: str = "") -> None:
    """`.raid yes` / `.raid no` (and `.raid` for status)."""
    action = action.lower().strip()
    if action in ("yes", "y", "confirm", "approve", "on"):
        await _raid_confirm(ctx, True)
    elif action in ("no", "n", "dismiss", "cancel", "deny", "off"):
        await _raid_confirm(ctx, False)
    else:
        pending = raid_pending.get(ctx.guild.id)
        if pending:
            age = int(time.time() - pending["at"])
            await ctx.send(embed=ui.info(
                f"Raid alert pending for **{age}s** "
                f"({len(pending['members'])} join(s)).\n"
                f"`{PREFIX}raid_yes` to confirm · `{PREFIX}raid_no` to dismiss.",
                "🟡 Raid alert pending"))
        else:
            active = raid_active.get(ctx.guild.id, False)
            await ctx.send(embed=ui.embed(
                "🛡️ Raid mode",
                f"No alert pending. Server **{'locked' if active else 'all clear'}**.",
                "error" if active else "success", footer=ui.FOOTER))


@bot.command(name="raidstatus")
async def cmd_status(ctx: commands.Context) -> None:
    """Anti-raid guard status. Usage: .raidstatus"""
    cfg = get_config(ctx.guild.id)
    dq = join_times.get(ctx.guild.id, deque())
    active = raid_active.get(ctx.guild.id, False)
    pending = raid_pending.get(ctx.guild.id)
    em = ui.embed("🛡️  Anti-Raid Status", kind="brand",
                  footer=f"{ui.FOOTER} • guard")
    if active:
        em.description = "> 🔴 **RAID MODE ACTIVE** — server locked down"
    elif pending:
        em.description = (f"> 🟡 **Awaiting confirmation** — `{PREFIX}raid_yes` "
                          f"or `{PREFIX}raid_no` (no action taken yet)")
    else:
        em.description = "> 🟢 **Standing guard** — all clear"
    em.add_field(name="Burst detector",
                 value=f"**{len(dq)}** / {cfg['join_threshold_count']} joins "
                       f"per {cfg['join_threshold_seconds']}s",
                 inline=True)
    em.add_field(name="Follower action", value=f"`{cfg['raid_action']}`", inline=True)
    em.add_field(name="New-account flag",
                 value=f"< **{cfg['new_account_age_days']} days**", inline=True)
    em.add_field(name="Auto-unlock",
                 value=(f"**{cfg['lockdown_duration_minutes']} min**"
                        if cfg['lockdown_duration_minutes'] else "manual `.unlock`"),
                 inline=True)
    em.add_field(name="Initiator", value="always banned 👑", inline=True)
    em.add_field(name="Whitelist",
                 value=(f"{len(cfg.get('whitelisted_user_ids') or [])} user(s) · "
                        f"{len(cfg.get('whitelisted_role_ids') or [])} role(s)"),
                 inline=True)
    # --- message-raid guard (floods / webhook spam) ---
    em.add_field(name="Message guard",
                 value=(f"**on** · {cfg['msgraid_count']} msgs / "
                        f"{cfg['msgraid_seconds']}s"
                        if cfg.get("msgraid_enabled", True)
                        else "**off**"),
                 inline=True)
    em.add_field(name="Flood response",
                 value=(f"`{cfg.get('msgraid_action', 'lockdown')}` · purge "
                        f"{'on' if cfg.get('msgraid_purge', True) else 'off'}"),
                 inline=True)
    hooks = None
    try:
        hooks = await ctx.guild.webhooks()
    except (discord.Forbidden, discord.HTTPException):
        hooks = None
    em.add_field(name="Webhooks",
                 value=(f"{len(hooks)} · auto-delete "
                        f"{'on' if cfg.get('msgraid_webhook_delete', True) else 'off'}"
                        f" · watch {'on' if cfg.get('webhook_watch', True) else 'off'}"
                        if hooks is not None else "unknown (no Manage Webhooks)"),
                 inline=True)
    snap = perm_snapshot.get(ctx.guild.id)
    em.add_field(name="Recovery snapshot",
                 value=(f"{len(snap)} channel(s)" if snap else "none (armed on lockdown)"),
                 inline=True)
    last = msg_raid_state.get(ctx.guild.id)
    if last:
        ago = int(time.time() - last.get("at", time.time()))
        em.add_field(
            name="Last message raid",
            value=(f"{last.get('offender', '?')} — **{last.get('count', 0)} msgs** "
                   f"({ago}s ago) · purged {last.get('purged', 0)} · "
                   f"locked {last.get('locked', 0)} ch"),
            inline=False)
    await ctx.send(embed=em)


@bot.command(name="msgraid")
@owner_or_admin()
async def cmd_msgraid(ctx: commands.Context, setting: str = "", value: str = "") -> None:
    """Configure the message-raid guard (hidden helper).
    Usage: .msgraid | .msgraid on|off | .msgraid count 8 | .msgraid seconds 5
           .msgraid action lockdown|timeout|none | .msgraid purge on|off
           .msgraid webhook on|off
    """
    s = (setting or "").lower().strip()
    v = (value or "").lower().strip()
    if s in ("on", "off"):
        update_config(ctx.guild.id, msgraid_enabled=(s == "on"))
    elif s in ("count", "seconds"):
        if not v.isdigit():
            await ctx.send(embed=ui.err(
                f"`{PREFIX}msgraid {s} <number>`", "Message guard"))
            return
        n = int(v)
        if s == "count":
            if not 3 <= n <= 100:
                await ctx.send(embed=ui.err("count must be 3–100 messages.", "Message guard"))
                return
            update_config(ctx.guild.id, msgraid_count=n)
        else:
            if not 1 <= n <= 60:
                await ctx.send(embed=ui.err("seconds must be 1–60.", "Message guard"))
                return
            update_config(ctx.guild.id, msgraid_seconds=n)
    elif s == "action":
        if v not in ("lockdown", "timeout", "none"):
            await ctx.send(embed=ui.err(
                f"`{PREFIX}msgraid action lockdown|timeout|none`", "Message guard"))
            return
        update_config(ctx.guild.id, msgraid_action=v)
    elif s in ("purge", "webhook", "watch"):
        if v not in ("on", "off"):
            await ctx.send(embed=ui.err(
                f"`{PREFIX}msgraid {s} on|off`", "Message guard"))
            return
        key = {"purge": "msgraid_purge", "webhook": "msgraid_webhook_delete",
               "watch": "webhook_watch"}[s]
        update_config(ctx.guild.id, **{key: v == "on"})
    elif s:
        await ctx.send(embed=ui.err(
            f"`{PREFIX}msgraid [on|off|count|seconds|action|purge|webhook] [value]`",
            "Message guard"))
        return
    cfg = get_config(ctx.guild.id)
    em = ui.embed("🛡️  Message-raid guard", kind="brand",
                  footer=f"{ui.FOOTER} • message guard")
    em.description = ("Detects floods (users, bots and webhooks) — not join raids. "
                      "Hidden from `.help`.")
    em.add_field(name="Status", value=("**on**" if cfg.get("msgraid_enabled", True)
                                       else "**off**"), inline=True)
    em.add_field(name="Trigger", value=f"{cfg['msgraid_count']} msgs / "
                                       f"{cfg['msgraid_seconds']}s", inline=True)
    em.add_field(name="Action", value=f"`{cfg['msgraid_action']}`", inline=True)
    em.add_field(name="Purge recent", value=("on" if cfg.get("msgraid_purge", True)
                                             else "off"), inline=True)
    em.add_field(name="Delete webhook",
                 value=("on" if cfg.get("msgraid_webhook_delete", True) else "off"),
                 inline=True)
    em.add_field(name="Webhook watch",
                 value=("on" if cfg.get("webhook_watch", True) else "off"),
                 inline=True)
    em.add_field(name="Timeout length",
                 value=f"{cfg.get('timeout_duration_minutes', 10)} min", inline=True)
    em.add_field(name="Settings",
                 value=(f"`{PREFIX}msgraid on|off` · `{PREFIX}msgraid count 8` · "
                        f"`{PREFIX}msgraid seconds 5`\n"
                        f"`{PREFIX}msgraid action lockdown|timeout|none` · "
                        f"`{PREFIX}msgraid purge on|off` · `{PREFIX}msgraid webhook on|off`\n"
                        f"`{PREFIX}msgraid watch on|off` (alert on any new webhook)"),
                 inline=False)
    await ctx.send(embed=em)


@bot.command(name="webhooks")
@admin_only()
async def cmd_webhooks(ctx: commands.Context, action: str = "", target: str = "") -> None:
    """List or delete server webhooks (hidden helper).
    Usage: .webhooks | .webhooks delete <id> | .webhooks delete all
    """
    act = (action or "").lower().strip()
    try:
        hooks = await ctx.guild.webhooks()
    except (discord.Forbidden, discord.HTTPException):
        await ctx.send(embed=ui.err("I need **Manage Webhooks** to list them.",
                                    "Webhooks"))
        return
    if act == "delete":
        if target.lower().strip() == "all":
            removed = failed = 0
            for h in hooks:
                try:
                    await h.delete(reason=f"webhook cleanup by {ctx.author}")
                    removed += 1
                except (discord.Forbidden, discord.HTTPException):
                    failed += 1
            await ctx.send(embed=ui.ok(
                f"Deleted **{removed}** webhook(s)"
                + (f" · {failed} failed" if failed else "") + ".",
                "Webhooks cleaned"))
            return
        if not target.isdigit():
            await ctx.send(embed=ui.err(
                f"`{PREFIX}webhooks delete <id>` or `{PREFIX}webhooks delete all`",
                "Webhooks"))
            return
        hook = next((h for h in hooks if h.id == int(target)), None)
        if hook is None:
            await ctx.send(embed=ui.err("No webhook with that ID here.", "Webhooks"))
            return
        try:
            await hook.delete(reason=f"webhook cleanup by {ctx.author}")
            await ctx.send(embed=ui.ok(f"Deleted webhook **{hook.name}** "
                                       f"(`{hook.id}`).", "Webhook deleted"))
        except (discord.Forbidden, discord.HTTPException):
            await ctx.send(embed=ui.err("Couldn't delete it (permissions).", "Webhooks"))
        return
    if not hooks:
        await ctx.send(embed=ui.info("This server has **0** webhooks.", "Webhooks"))
        return
    lines = []
    for h in hooks[:20]:
        ch = getattr(h, "channel", None)
        lines.append(f"`{h.id}` **{h.name}** — "
                     f"{ch.mention if ch is not None else 'unknown channel'}")
    em = ui.embed(f"🪝  Webhooks ({len(hooks)})", "\n".join(lines), "info",
                  footer=f"{ui.FOOTER} • webhooks")
    em.add_field(name="Remove",
                 value=(f"`{PREFIX}webhooks delete <id>` · "
                        f"`{PREFIX}webhooks delete all`"),
                 inline=False)
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


# ---------- staff warning system ----------

def _warn_bucket(guild_id: int) -> dict:
    return warn_data.setdefault(str(guild_id), {"seq": 0, "items": []})


def _warn_prune(guild_id: int, cfg: dict) -> None:
    days = int(cfg.get("warn_expiry_days", 30) or 0)
    if days <= 0:
        return
    cutoff = time.time() - days * 86400
    bucket = _warn_bucket(guild_id)
    before = len(bucket["items"])
    bucket["items"] = [w for w in bucket["items"]
                       if float(w.get("at", 0) or 0) >= cutoff]
    if len(bucket["items"]) != before:
        _save_warns()


def _warn_active(guild_id: int, user_id: int) -> list[dict]:
    return [w for w in _warn_bucket(guild_id)["items"]
            if str(w.get("user_id")) == str(user_id)]


def can_warn(ctx: commands.Context) -> bool:
    """Owner, server admin/manage-server, or a role/user added with .warnperm."""
    try:
        if ctx.author.id in OWNER_IDS:
            return True
        if (ctx.author.guild_permissions.administrator
                or ctx.author.guild_permissions.manage_guild):
            return True
    except Exception:
        pass
    try:
        cfg = get_config(ctx.guild.id)
        if ctx.author.id in (cfg.get("warn_allowed_user_ids") or []):
            return True
        allowed = set(cfg.get("warn_allowed_role_ids") or [])
        return any(r.id in allowed for r in getattr(ctx.author, "roles", []))
    except Exception:
        return False


def warn_staff():
    async def predicate(ctx: commands.Context) -> bool:
        return can_warn(ctx)
    return commands.check(predicate)


def _next_warn_id(bucket: dict) -> str:
    bucket["seq"] = int(bucket.get("seq", 0) or 0) + 1
    return f"W-{bucket['seq']:04d}"


def _find_warn(bucket: dict, raw: str) -> dict | None:
    wid = (raw or "").strip().upper()
    items = bucket.get("items", [])
    if not wid:
        return None
    hit = next((w for w in items if str(w.get("id", "")).upper() == wid), None)
    if hit is not None:
        return hit
    digits = wid[2:] if wid.startswith("W-") else wid
    if digits.isdigit():
        want = f"W-{int(digits):04d}"
        return next((w for w in items
                     if str(w.get("id", "")).upper() == want), None)
    return None


async def _warn_escalate(ctx: commands.Context, member: discord.Member,
                         count: int, cfg: dict) -> str:
    """Apply the automatic punishment exactly when a threshold is reached."""
    mute_at = int(cfg.get("warn_mute_at", 3) or 0)
    kick_at = int(cfg.get("warn_kick_at", 7) or 0)
    ban_at = int(cfg.get("warn_ban_at", 0) or 0)
    reason = f"Warning escalation: {count} active warnings"
    try:
        if ban_at and count == ban_at:
            await member.ban(reason=reason)
            return f"banned (reached **{ban_at}** warnings)"
        if kick_at and count == kick_at:
            await member.kick(reason=reason)
            return f"kicked (reached **{kick_at}** warnings)"
        if mute_at and count == mute_at:
            mins = int(cfg.get("timeout_duration_minutes", 10) or 10)
            await member.timeout(timedelta(minutes=mins), reason=reason)
            return f"timed out **{mins} min** (reached **{mute_at}** warnings)"
    except (discord.Forbidden, discord.HTTPException):
        return "auto-action failed (missing permission or role too high)"
    return ""


@bot.command(name="warn")
@warn_staff()
async def cmd_warn(ctx: commands.Context, member: discord.Member | None = None,
                   *, reason: str = "") -> None:
    """Warn a member. Usage: .warn @user [reason]"""
    if member is None:
        await ctx.send(embed=ui.info(f"`{PREFIX}warn @user [reason]`", "Warnings"))
        return
    cfg = get_config(ctx.guild.id)
    _warn_prune(ctx.guild.id, cfg)
    if member.bot:
        await ctx.send(embed=ui.err("Bots can't be warned.", "Warnings"))
        return
    if member.id == ctx.author.id:
        await ctx.send(embed=ui.err("You can't warn yourself.", "Warnings"))
        return
    if ctx.author.id not in OWNER_IDS:
        if member.id == ctx.guild.owner_id:
            await ctx.send(embed=ui.err("You can't warn the server owner.", "Warnings"))
            return
        if member.guild_permissions.administrator:
            await ctx.send(embed=ui.err("You can't warn an administrator.", "Warnings"))
            return
        if is_whitelisted(member, cfg):
            await ctx.send(embed=ui.err("That member is whitelisted/protected.", "Warnings"))
            return
    reason = (reason or "").strip()[:500] or "no reason given"
    bucket = _warn_bucket(ctx.guild.id)
    wid = _next_warn_id(bucket)
    bucket["items"].append({
        "id": wid, "user_id": str(member.id),
        "user_name": getattr(member, "display_name", str(member))[:100],
        "mod_id": str(ctx.author.id), "mod_name": str(ctx.author)[:100],
        "reason": reason, "at": time.time(),
    })
    if len(bucket["items"]) > 2000:
        bucket["items"] = bucket["items"][-2000:]
    _save_warns()
    count = len(_warn_active(ctx.guild.id, member.id))
    escalation = await _warn_escalate(ctx, member, count, cfg)
    try:
        await member.send(embed=ui.warn(
            f"You were warned in **{ctx.guild.name}** by "
            f"**{ctx.author.display_name}**.\n"
            f"**Reason:** {reason}\n**Active warnings:** {count}",
            f"Warning {wid}"))
    except (discord.Forbidden, discord.HTTPException):
        pass
    desc = (f"{member.mention} was warned by {ctx.author.mention}\n"
            f"**Reason:** {reason}\n"
            f"**Active warnings:** {count} · `{wid}`")
    if escalation:
        desc += f"\n**Auto action:** {escalation}"
    em = ui.warn(desc, "Member warned")
    try:
        await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions(users=True))
    except (discord.Forbidden, discord.HTTPException):
        pass
    await send_log(ctx.guild, "", event="warn", embed=em)
    try:
        community.open_case(ctx.guild.id, member.id, member.display_name,
                            ctx.author.id, str(ctx.author), "warn", reason)
    except Exception:
        pass


@bot.command(name="warnings", aliases=["warns"])
async def cmd_warnings(ctx: commands.Context, member: discord.Member | None = None) -> None:
    """Show active warnings. Usage: .warnings [@user]"""
    target = member or ctx.author
    if target.id != ctx.author.id and not can_warn(ctx):
        await ctx.send(embed=ui.err("Staff only — you can view your own warnings.",
                                    "Warnings"))
        return
    cfg = get_config(ctx.guild.id)
    _warn_prune(ctx.guild.id, cfg)
    items = sorted(_warn_active(ctx.guild.id, target.id),
                   key=lambda w: float(w.get("at", 0) or 0))
    if not items:
        await ctx.send(embed=ui.info(f"**{target.display_name}** has no active warnings.",
                                     "Warnings"))
        return
    lines = []
    for w in items[-10:]:
        when = datetime.fromtimestamp(float(w.get("at", 0) or 0),
                                      tz=timezone.utc).strftime("%b %d")
        lines.append(f"`{w.get('id', '?')}` · {when} · "
                     f"{(w.get('reason') or '')[:120]} — {w.get('mod_name', '?')}")
    nxt = []
    for label, key in (("timeout", "warn_mute_at"), ("kick", "warn_kick_at"),
                       ("ban", "warn_ban_at")):
        at = int(cfg.get(key, 0) or 0)
        if at and len(items) < at:
            nxt.append(f"{at - len(items)} more → {label}")
    em = ui.embed(f"⚠️  Warnings — {target.display_name}", "\n".join(lines), "warning",
                  footer=f"{ui.FOOTER} • {len(items)} active")
    if nxt:
        em.add_field(name="Next", value=" · ".join(nxt), inline=False)
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="delwarn")
@warn_staff()
async def cmd_delwarn(ctx: commands.Context, warn_id: str = "") -> None:
    """Remove one warning by ID. Usage: .delwarn W-0001"""
    if not warn_id:
        await ctx.send(embed=ui.info(f"`{PREFIX}delwarn W-0001`", "Warnings"))
        return
    cfg = get_config(ctx.guild.id)
    _warn_prune(ctx.guild.id, cfg)
    bucket = _warn_bucket(ctx.guild.id)
    hit = _find_warn(bucket, warn_id)
    if hit is None:
        await ctx.send(embed=ui.err("No warning with that ID.", "Warnings"))
        return
    bucket["items"].remove(hit)
    _save_warns()
    await ctx.send(embed=ui.ok(
        f"Removed `{hit.get('id')}` for **{hit.get('user_name', '?')}**.",
        "Warning removed"))


@bot.command(name="clearwarns")
@warn_staff()
async def cmd_clearwarns(ctx: commands.Context,
                         member: discord.Member | None = None) -> None:
    """Remove all warnings for a member. Usage: .clearwarns @user"""
    if member is None:
        await ctx.send(embed=ui.info(f"`{PREFIX}clearwarns @user`", "Warnings"))
        return
    cfg = get_config(ctx.guild.id)
    _warn_prune(ctx.guild.id, cfg)
    bucket = _warn_bucket(ctx.guild.id)
    before = len(bucket["items"])
    bucket["items"] = [w for w in bucket["items"]
                       if str(w.get("user_id")) != str(member.id)]
    removed = before - len(bucket["items"])
    _save_warns()
    await ctx.send(embed=ui.ok(
        f"Cleared **{removed}** warning(s) for **{member.display_name}**.",
        "Warnings cleared"))


@bot.command(name="warnconfig")
@owner_or_admin()
async def cmd_warnconfig(ctx: commands.Context, key: str = "", value: str = "") -> None:
    """Tune the warning system. Usage: .warnconfig mute|kick|ban|expiry <number>"""
    keys = {"mute": "warn_mute_at", "kick": "warn_kick_at",
            "ban": "warn_ban_at", "expiry": "warn_expiry_days"}
    k = (key or "").lower().strip()
    if k:
        if k not in keys:
            await ctx.send(embed=ui.err(
                f"`{PREFIX}warnconfig mute|kick|ban|expiry <number>`", "Warnings"))
            return
        if not value.isdigit():
            await ctx.send(embed=ui.err("Value must be a number (0 = off).", "Warnings"))
            return
        n = int(value)
        if n > 365:
            await ctx.send(embed=ui.err("Keep it 365 or less.", "Warnings"))
            return
        update_config(ctx.guild.id, **{keys[k]: n})
    cfg = get_config(ctx.guild.id)
    em = ui.embed("⚙️  Warning escalation", kind="brand",
                  footer=f"{ui.FOOTER} • warnings")
    em.add_field(name="Timeout at", value=f"{cfg.get('warn_mute_at', 3)} warns", inline=True)
    em.add_field(name="Kick at", value=f"{cfg.get('warn_kick_at', 7)} warns", inline=True)
    em.add_field(name="Ban at", value=(f"{cfg.get('warn_ban_at', 0)} warns"
                                       if cfg.get("warn_ban_at") else "off"), inline=True)
    em.add_field(name="Expiry",
                 value=(f"{cfg.get('warn_expiry_days', 30)} days"
                        if cfg.get("warn_expiry_days") else "never"), inline=True)
    em.add_field(name="Timeout length",
                 value=f"{cfg.get('timeout_duration_minutes', 10)} min", inline=True)
    em.add_field(name="Change",
                 value=f"`{PREFIX}warnconfig mute 3` · `{PREFIX}warnconfig kick 7` · "
                       f"`{PREFIX}warnconfig ban 0` · `{PREFIX}warnconfig expiry 30`",
                 inline=False)
    await ctx.send(embed=em)


@bot.command(name="warnperm")
@owner_or_admin()
async def cmd_warnperm(ctx: commands.Context, action: str = "",
                       *, target: str = "") -> None:
    """Control who may warn, besides owner/admin. Usage: .warnperm add|remove @role|@user"""
    act = (action or "").lower().strip()
    role = ctx.message.role_mentions[0] if ctx.message.role_mentions else None
    user = ctx.message.mentions[0] if ctx.message.mentions else None
    if act in ("add", "remove"):
        if role is not None:
            ids = [int(x) for x in (get_config(ctx.guild.id).get(
                "warn_allowed_role_ids") or [])]
            if act == "add" and role.id not in ids:
                ids.append(role.id)
            elif act == "remove" and role.id in ids:
                ids.remove(role.id)
            update_config(ctx.guild.id, warn_allowed_role_ids=ids)
            label = f"role **{role.name}**"
        elif user is not None:
            ids = [int(x) for x in (get_config(ctx.guild.id).get(
                "warn_allowed_user_ids") or [])]
            if act == "add" and user.id not in ids:
                ids.append(user.id)
            elif act == "remove" and user.id in ids:
                ids.remove(user.id)
            update_config(ctx.guild.id, warn_allowed_user_ids=ids)
            label = f"user **{user.display_name}**"
        else:
            await ctx.send(embed=ui.err(
                f"`{PREFIX}warnperm add @role` or `{PREFIX}warnperm add @user`",
                "Warn permissions"))
            return
        await ctx.send(embed=ui.ok(
            f"{'Can now' if act == 'add' else 'Can no longer'} warn: {label}.",
            "Warn permissions"))
        return
    if act not in ("", "list"):
        await ctx.send(embed=ui.err(
            f"`{PREFIX}warnperm add|remove @role|@user` · `{PREFIX}warnperm`",
            "Warn permissions"))
        return
    cfg = get_config(ctx.guild.id)
    roles = []
    for rid in cfg.get("warn_allowed_role_ids") or []:
        r = ctx.guild.get_role(int(rid))
        roles.append(f"**{r.name}**" if r else f"deleted role `{rid}`")
    users = []
    for uid in cfg.get("warn_allowed_user_ids") or []:
        m = ctx.guild.get_member(int(uid))
        users.append(f"**{m.display_name}**" if m else f"left user `{uid}`")
    em = ui.embed("🔑  Who can warn", kind="brand",
                  footer=f"{ui.FOOTER} • warn permissions")
    em.description = "Owner, **Administrator** and **Manage Server** always can."
    em.add_field(name="Extra roles", value=", ".join(roles) or "none", inline=False)
    em.add_field(name="Extra users", value=", ".join(users) or "none", inline=False)
    em.add_field(name="Change",
                 value=(f"`{PREFIX}warnperm add @role` · "
                        f"`{PREFIX}warnperm remove @role`\n"
                        f"`{PREFIX}warnperm add @user` · "
                        f"`{PREFIX}warnperm remove @user`"),
                 inline=False)
    await ctx.send(embed=em)


@bot.command(name="rank", aliases=["lvl", "card"])
async def cmd_rank(ctx: commands.Context, member: discord.Member | None = None) -> None:
    """Your profile & progress card. Usage: .rank [@user]"""
    if ctx.guild is None:
        return
    target = member or ctx.author
    entry = xp_data.get(str(ctx.guild.id), {}).get(str(target.id))
    xp = int(entry["xp"]) if entry else 0
    level = xp_level(xp)
    base, nxt = xp_for_level(level), xp_for_level(level + 1)
    rank, tracked = xp_rank(ctx.guild.id, target.id)
    messages = stats.user_stats(ctx.guild.id, target.id)["total"]
    em = ui.rank_embed(
        name=target.display_name,
        avatar=target.display_avatar.url if target.display_avatar else None,
        level=level, xp=xp, base=base, nxt=nxt,
        rank=rank, tracked=tracked, guild_name=ctx.guild.name,
        messages=messages,
    )
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="leaderboard", aliases=["lb", "top"])
async def cmd_lb(ctx: commands.Context) -> None:
    """Server leaderboard — podium top 3 + everyone below. Usage: .leaderboard"""
    if ctx.guild is None:
        return
    board = xp_board(ctx.guild.id)
    if not board:
        await ctx.send(embed=ui.embed(
            "🏆  Server Leaderboard",
            "No XP on the board yet — be the first!\n"
            f"Chat naturally to earn **{XP_MIN}–{XP_MAX} XP** per message "
            "(once per minute).",
            kind="gold", footer=f"{ui.FOOTER} • {ctx.guild.name}"))
        return
    total_xp = sum(xp for _, xp in board)

    def make_row(uid: str, rank: int | None = None) -> dict:
        row_xp = next((v for u, v in board if u == uid), 0)
        lvl = xp_level(row_xp)
        mem = ctx.guild.get_member(int(uid))
        name = sanitize_mentions(mem.display_name) if mem else "departed member"
        data = {"name": name, "level": lvl, "xp": row_xp,
                "base": xp_for_level(lvl), "nxt": xp_for_level(lvl + 1),
                "is_you": uid == str(ctx.author.id)}
        if rank is not None:
            data["rank"] = rank
        return data

    top = [make_row(uid) for uid, _ in board[:3]]
    others = [make_row(uid, i) for i, (uid, _) in enumerate(board[3:10], start=4)]
    me_rank = next((i for i, (uid, _) in enumerate(board, start=1)
                    if uid == str(ctx.author.id)), None)
    you = make_row(str(ctx.author.id), me_rank) if me_rank and me_rank > 10 else None
    champion = ctx.guild.get_member(int(board[0][0])) if board else None
    em = ui.leaderboard_embed(
        guild_name=ctx.guild.name,
        guild_icon=ctx.guild.icon.url if ctx.guild.icon else None,
        champion_avatar=champion.display_avatar.url if champion and champion.display_avatar else None,
        top=top, others=others, you=you,
        total_xp=total_xp, tracked=len(board),
    )
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="messages", aliases=["msgs", "msgstats"])
async def cmd_messages(ctx: commands.Context, member: discord.Member | None = None) -> None:
    """Your message statistics. Usage: .messages [@user]"""
    if ctx.guild is None:
        return
    target = member or ctx.author
    if target.bot:
        await ctx.send(embed=ui.warn("Bots don't chat, so there's nothing to count here.",
                                     "No stats for bots"))
        return
    s = stats.user_stats(ctx.guild.id, target.id)
    rank, tracked = stats.rank(ctx.guild.id, target.id)
    top_total = stats.top_total(ctx.guild.id)
    entry = xp_data.get(str(ctx.guild.id), {}).get(str(target.id))
    xp = int(entry["xp"]) if entry else 0
    level = xp_level(xp)
    em = ui.messages_embed(
        name=target.display_name,
        avatar=target.display_avatar.url if target.display_avatar else None,
        guild_name=ctx.guild.name,
        total=s["total"], today=s["today"], week=s["week"], month=s["month"],
        rank=rank, tracked=tracked, top_total=top_total,
        since=s["first"] or None,
        level=level, xp=xp,
        base=xp_for_level(level), nxt=xp_for_level(level + 1),
    )
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="xp", aliases=["xpinfo"])
async def cmd_xpinfo(ctx: commands.Context) -> None:
    """How XP and leveling work. Usage: .xp"""
    cfg = get_config(ctx.guild.id) if ctx.guild else DEFAULT_GUILD_CONFIG
    lo, hi, cooldown, min_len = xp_settings(cfg)
    em = ui.xp_info_embed(lo=lo, hi=hi, cooldown=cooldown, min_length=min_len,
                          commands_off=bool(cfg.get("xp_ignore_commands", True)))
    await ctx.send(embed=em)


@bot.command(name="xpconfig")
@admin_only()
async def cmd_xpconfig(ctx: commands.Context, setting: str = "", value: str = "",
                       value2: str = "") -> None:
    """Tune leveling. Usage: .xpconfig [cooldown 45 | range 15 25 | minlength 5 | commands on/off | channel #ch|off]"""
    cfg = get_config(ctx.guild.id)
    lo, hi, cooldown, min_len = xp_settings(cfg)
    announce = cfg.get("levelup_channel_id")
    setting = setting.lower().strip()

    if not setting or setting in ("show", "view", "settings"):
        em = ui.embed("⚙️  XP Settings", "Everything `.xp` explains, tuned for this server.",
                      kind="xp", footer=f"{ui.FOOTER} • .xpconfig cooldown|range|minlength|commands|channel")
        em.add_field(name="✨ XP per message", value=f"**{lo}–{hi}**", inline=True)
        em.add_field(name="⏱️ Cooldown", value=f"**{cooldown}s**", inline=True)
        em.add_field(name="✏️ Min length", value=f"**{min_len}** chars", inline=True)
        em.add_field(name="🚫 Commands earn XP",
                     value="**No**" if cfg.get("xp_ignore_commands", True) else "**Yes**",
                     inline=True)
        em.add_field(name="📣 Level-up channel",
                     value=f"<#{announce}>" if announce else "current channel", inline=True)
        await ctx.send(embed=em)
        return

    changed = ""
    if setting == "cooldown":
        try:
            new = int(value)
        except ValueError:
            new = 0
        if not 10 <= new <= 3600:
            await ctx.send(embed=ui.err("Cooldown must be **10–3600 seconds**."))
            return
        update_config(ctx.guild.id, xp_cooldown_seconds=new)
        changed = f"⏱️ Cooldown → **{new}s**"
    elif setting == "range":
        try:
            new_lo, new_hi = int(value), int(value2)
        except ValueError:
            new_lo = new_hi = 0
        if not (1 <= new_lo <= new_hi <= 500):
            await ctx.send(embed=ui.err("Use `.xpconfig range <min> <max>` — 1 ≤ min ≤ max ≤ 500."))
            return
        update_config(ctx.guild.id, xp_min=new_lo, xp_max=new_hi)
        changed = f"✨ XP per message → **{new_lo}–{new_hi}**"
    elif setting in ("minlength", "min_length", "minchars"):
        try:
            new = int(value)
        except ValueError:
            new = 0
        if not 1 <= new <= 200:
            await ctx.send(embed=ui.err("Minimum length must be **1–200 characters**."))
            return
        update_config(ctx.guild.id, xp_min_length=new)
        changed = f"✏️ Min length → **{new}** chars"
    elif setting == "commands":
        v = value.lower().strip()
        if v not in ("on", "off", "yes", "no", "true", "false"):
            await ctx.send(embed=ui.err("Use `.xpconfig commands on|off` — whether bot commands earn XP."))
            return
        ignore = v in ("off", "no", "false")
        update_config(ctx.guild.id, xp_ignore_commands=ignore)
        changed = ("🚫 Commands no longer earn XP — **conversations only**."
                   if ignore else "⚠️ Commands now earn XP too (farm risk).")
    elif setting == "channel":
        v = value.strip()
        if not v or v.lower() in ("off", "none", "here", "current", "clear"):
            update_config(ctx.guild.id, levelup_channel_id=None)
            changed = "📣 Level-ups → **current channel**."
        else:
            try:
                ch = ctx.guild.get_channel(int(v.strip("<#>")))
            except ValueError:
                ch = None
            if ch is None:
                await ctx.send(embed=ui.err("Use `.xpconfig channel #channel` or `.xpconfig channel off`."))
                return
            update_config(ctx.guild.id, levelup_channel_id=ch.id)
            changed = f"📣 Level-ups → {ch.mention}"
    else:
        await ctx.send(embed=ui.err(
            "Use `.xpconfig` to view, or:\n"
            "`.xpconfig cooldown <10-3600>` · `.xpconfig range <min> <max>`\n"
            "`.xpconfig minlength <1-200>` · `.xpconfig commands on|off`\n"
            "`.xpconfig channel #channel|off`",
            "Unknown setting"))
        return
    await ctx.send(embed=ui.ok(changed, "XP Setting Updated"))


@bot.command(name="afk")
async def cmd_afk(ctx: commands.Context, *, reason: str = "AFK") -> None:
    """Go AFK with a reason. Usage: .afk [reason] — auto-clears on your next message."""
    if ctx.guild is None:
        return
    clean_reason = sanitize_mentions(reason[:200])
    afk_data.setdefault(str(ctx.guild.id), {})[str(ctx.author.id)] = {
        "reason": clean_reason, "since": time.time()}
    _save_afk(afk_data)
    await ctx.send(f"💤 {ctx.author.mention} is now AFK: **{clean_reason}**",
                   allowed_mentions=discord.AllowedMentions(users=True))


@bot.command(name="xpreset")
@admin_only()
async def cmd_xpreset(ctx: commands.Context, member: discord.Member) -> None:
    """Wipe a member's XP. Usage: .xpreset @user"""
    xp_data.get(str(ctx.guild.id), {}).pop(str(member.id), None)
    _save_xp(xp_data)
    await ctx.send(embed=ui.ok(f"{member.mention}'s XP was reset to **0** (Level 0).",
                               "XP Reset"))


@bot.command(name="xpadd")
@admin_only()
async def cmd_xpadd(ctx: commands.Context, member: discord.Member, amount: int) -> None:
    """Give XP. Usage: .xpadd @user 200"""
    if amount <= 0 or amount > 100000:
        await ctx.send(embed=ui.err("Amount must be **1–100,000**."))
        return
    g = xp_data.setdefault(str(ctx.guild.id), {})
    entry = g.setdefault(str(member.id), {"xp": 0, "last": 0})
    entry["xp"] = int(entry["xp"]) + amount
    _save_xp(xp_data)
    lvl = xp_level(int(entry["xp"]))
    em = ui.embed("⚡  XP Added",
                  f"{member.mention} received **+{ui.fmt(amount)} XP**.\n"
                  f"Now **Level {lvl}** with **{ui.fmt(entry['xp'])} XP**.",
                  kind="xp")
    await ctx.send(embed=em)


@bot.command(name="xpset")
@admin_only()
async def cmd_xpset(ctx: commands.Context, member: discord.Member, amount: int) -> None:
    """Set exact XP. Usage: .xpset @user 500"""
    if amount < 0 or amount > 1000000:
        await ctx.send(embed=ui.err("Amount must be **0–1,000,000**."))
        return
    g = xp_data.setdefault(str(ctx.guild.id), {})
    g[str(member.id)] = {"xp": amount, "last": 0}
    _save_xp(xp_data)
    em = ui.embed("⚡  XP Set",
                  f"{member.mention} is now **Level {xp_level(amount)}** "
                  f"with **{ui.fmt(amount)} XP**.",
                  kind="xp")
    await ctx.send(embed=em)


@bot.command(name="leveladd")
@admin_only()
async def cmd_leveladd(ctx: commands.Context, member: discord.Member, amount: int) -> None:
    """Give levels. Usage: .leveladd @user 2"""
    if amount <= 0 or amount > 100:
        await ctx.send(embed=ui.err("Amount must be **1–100**."))
        return
    g = xp_data.setdefault(str(ctx.guild.id), {})
    entry = g.setdefault(str(member.id), {"xp": 0, "last": 0})
    new_level = xp_level(int(entry["xp"])) + amount
    entry["xp"] = xp_for_level(new_level)
    _save_xp(xp_data)
    em = ui.embed("⚡  Levels Added",
                  f"{member.mention} received **+{amount} level(s)** — "
                  f"now **Level {new_level}** ({ui.fmt(entry['xp'])} XP).",
                  kind="xp")
    await ctx.send(embed=em)


@bot.command(name="levelset")
@admin_only()
async def cmd_levelset(ctx: commands.Context, member: discord.Member, level: int) -> None:
    """Set exact level. Usage: .levelset @user 5"""
    if level < 0 or level > 100:
        await ctx.send(embed=ui.err("Level must be **0–100**."))
        return
    g = xp_data.setdefault(str(ctx.guild.id), {})
    g[str(member.id)] = {"xp": xp_for_level(level), "last": 0}
    _save_xp(xp_data)
    em = ui.embed("⚡  Level Set",
                  f"{member.mention} is now **Level {level}** "
                  f"({ui.fmt(xp_for_level(level))} XP).",
                  kind="xp")
    await ctx.send(embed=em)


def _try_math(text: str) -> str | None:
    """Safe arithmetic: 'what is 2+2', 'calculate 3*4', '12/4'..."""
    import ast
    import operator as op
    import re
    m = re.search(r"(?:what is|calculate|solve|maths?)\s+([-+*/().\d\s^x%×x]+)\??$",
                  text.strip(), re.I)
    if not m:
        m = re.fullmatch(r"\s*[-+*/().\d\s^x%×x]+\s*", text)
        if not m or not re.search(r"\d", text) or len(text.strip()) > 30:
            return None
    expr = m.group(1) if m.lastindex else m.group(0)
    expr = expr.replace("^", "**").replace("×", "*")
    expr = re.sub(r"(?<=\d)[xX](?=\d)", "*", expr).strip()
    if not re.fullmatch(r"[\d\s+\-*/().%]+", expr) or not re.search(r"\d", expr):
        return None
    ops = {ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul, ast.Div: op.truediv,
           ast.Mod: op.mod, ast.Pow: op.pow, ast.USub: op.neg, ast.UAdd: op.pos}

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            return ops[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
            return ops[type(node.op)](ev(node.operand))
        raise ValueError("nope")

    try:
        result = ev(ast.parse(expr, mode="eval"))
        if isinstance(result, float) and result.is_integer():
            result = int(result)
        return f"= **{result}** 🧮"
    except Exception:
        return None


BALL8 = ["yes fr", "nah lol", "maybe idk", "definitely", "no cap yes", "cap, no",
         "ask again later", "100% yes", "doubt it", "fate says yes"]


@bot.command(name="8ball")
async def cmd_8ball(ctx: commands.Context, *, question: str = "") -> None:
    """Magic 8-ball. Usage: .8ball <question>"""
    if not question:
        await ctx.send(embed=ui.info(f"`{PREFIX}8ball <question>` — ask me anything.",
                                     "Magic 8-Ball"))
        return
    await ctx.send(embed=ui.embed("🎱 Magic 8-Ball",
                                  f"**{sanitize_mentions(question[:200])}**\n\n"
                                  f"🔮 {random.choice(BALL8)}",
                                  "brand", footer=ui.FOOTER))


@bot.command(name="rps")
async def cmd_rps(ctx: commands.Context, pick: str = "") -> None:
    """Rock paper scissors. Usage: .rps <rock|paper|scissors>"""
    pick = pick.lower().strip()
    short = {"r": "rock", "p": "paper", "s": "scissors"}
    pick = short.get(pick, pick)
    if pick not in ("rock", "paper", "scissors"):
        await ctx.send(embed=ui.info(f"`{PREFIX}rps <rock|paper|scissors>` — "
                                     "`r`, `p` and `s` work too.", "Rock Paper Scissors"))
        return
    mine = random.choice(["rock", "paper", "scissors"])
    beats = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
    emo = {"rock": "🪨", "paper": "📄", "scissors": "✂️"}
    if mine == pick:
        result, kind = "It's a tie!", "info"
    elif beats[mine] == pick:
        result, kind = "I win 😎", "error"
    else:
        result, kind = "You win — gg!", "success"
    await ctx.send(embed=ui.embed("✊✌️✋ Rock Paper Scissors",
                                  f"**{ctx.author.display_name}** {emo[pick]} vs "
                                  f"{emo[mine]} **Wigglesworth**\n\n→ **{result}**", kind))


@bot.command(name="roll")
async def cmd_roll(ctx: commands.Context, sides: str = "100") -> None:
    """Roll a die. Usage: .roll [sides]"""
    try:
        n = max(2, min(1000000, int(sides)))
    except ValueError:
        await ctx.send(embed=ui.info(f"`{PREFIX}roll [sides]` — between 2 and 1,000,000 sides.",
                                     "Roll a die"))
        return
    await ctx.send(embed=ui.embed("🎲 Roll",
                                  f"**{ctx.author.display_name}** rolled "
                                  f"**{random.randint(1, n)}** *(1–{n})*",
                                  "brand", footer=ui.FOOTER))


@bot.command(name="flip")
async def cmd_flip(ctx: commands.Context) -> None:
    await ctx.send(embed=ui.embed("🪙 Coin flip",
                                  f"**{random.choice(['heads', 'tails']).title()}**!",
                                  "gold", footer=ui.FOOTER))


@bot.command(name="status")
@owner_only()
async def cmd_statusbot(ctx: commands.Context, *, text: str = "") -> None:
    """Set the bot's status live. Usage: .status <text> | .status off"""
    if not text or text.lower() == "off":
        await bot.change_presence(activity=None)
        await ctx.send(embed=ui.ok("Custom status cleared.", "Status updated"))
        return
    await bot.change_presence(activity=discord.CustomActivity(name=text[:120]))
    await ctx.send(embed=ui.ok(f"Status is now **{text[:120]}**.", "Status updated"))


@bot.command(name="setbio")
@owner_only()
async def cmd_setbio(ctx: commands.Context, *, text: str = "") -> None:
    """Set the bot's About Me bio. Usage: .setbio <text> (190 max)"""
    if not text:
        await ctx.send(embed=ui.info(f"`{PREFIX}setbio <text>` — 190 characters max.",
                                     "Set bio"))
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.patch(
                "https://discord.com/api/v10/users/@me",
                headers={"Authorization": f"Bot {TOKEN}"},
                json={"bio": text[:190]},
            ) as r:
                if r.status == 200:
                    await ctx.send(embed=ui.ok("Bio updated — check the bot's profile.",
                                               "Profile updated"))
                else:
                    await ctx.send(embed=ui.err(f"Discord refused the change (HTTP {r.status})."))
    except Exception as exc:
        await ctx.send(embed=ui.err(f"Request failed: `{type(exc).__name__}`."))


@bot.command(name="aitest")
@owner_or_admin()
async def cmd_aitest(ctx: commands.Context) -> None:
    """Test the Groq brain EXACTLY as chat uses it. Usage: .aitest"""
    if not AI_API_KEY:
        await ctx.send(embed=ui.err("No `OPENAI_API_KEY` in `.env` — restart after adding it.",
                                    "AI not configured"))
        return
    await ctx.send(embed=ui.info(f"Testing `{AI_MODEL}` with the exact chat payload…",
                                 "AI connection test"))
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as sess:
            async with sess.post(
                f"{AI_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {AI_API_KEY}"},
                json={"model": AI_MODEL,
                      "messages": [{"role": "system", "content": AI_SYSTEM},
                                   {"role": "user", "content": "test: who is kai cenat?"}],
                      "max_tokens": 1024, "temperature": 0.9, "reasoning_effort": "low"},
            ) as resp:
                raw = await resp.text()
                if resp.status == 200:
                    import json as _j
                    try:
                        ans = (_j.loads(raw)["choices"][0]["message"].get("content") or "").strip()
                    except Exception as exc:
                        await ctx.send(embed=ui.warn(
                            f"HTTP 200 but unparseable ({type(exc).__name__}).\n"
                            f"```{raw[:300]}```", "Odd response"))
                        return
                    if ans:
                        await ctx.send(embed=ui.ok(f"Reply would be:\n> {ans[:300]}",
                                                   "AI works"))
                    else:
                        await ctx.send(embed=ui.warn(
                            "HTTP 200 but the answer was empty — the fallback takes over. "
                            "Retrying usually fixes it.", "Empty answer"))
                else:
                    await ctx.send(embed=ui.err(f"Groq returned HTTP {resp.status}:\n"
                                                f"```{raw[:400]}```"))
    except Exception as exc:
        await ctx.send(embed=ui.err(f"Request failed: `{type(exc).__name__}: {exc}`"))


class RoleMenuView(discord.ui.View):
    def __init__(self, guild_id: int, role_ids: list[int]) -> None:
        super().__init__(timeout=None)
        for rid in role_ids[:25]:
            self.add_item(RoleToggleButton(guild_id, rid))


class RoleToggleButton(discord.ui.Button):
    def __init__(self, guild_id: int, role_id: int) -> None:
        self.guild_id = guild_id
        self.role_id = role_id
        super().__init__(label=f"role:{role_id}", style=discord.ButtonStyle.secondary,
                         custom_id=f"rr:{guild_id}:{role_id}")

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = bot.get_guild(self.guild_id)
        role = guild.get_role(self.role_id) if guild else None
        member = guild.get_member(interaction.user.id) if guild else None
        if not role or not member:
            try:
                await interaction.response.send_message(
                    embed=ui.err("That role no longer exists.", "Role unavailable"),
                    ephemeral=True)
            except (discord.Forbidden, discord.HTTPException):
                pass
            return
        if role.permissions.administrator or role.managed:
            try:
                await interaction.response.send_message(
                    embed=ui.warn("Admin and bot-managed roles can't be self-served.",
                                  "Locked role"),
                    ephemeral=True)
            except (discord.Forbidden, discord.HTTPException):
                pass
            return
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="Role menu toggle")
                box = ui.embed("🎭  Role Removed", kind="info",
                               footer=f"{ui.FOOTER} • role menu")
                box.description = f"**{role.name}** was removed from your roles."
            else:
                await member.add_roles(role, reason="Role menu toggle")
                box = ui.embed("🎭  Role Added", kind="success",
                               footer=f"{ui.FOOTER} • role menu")
                box.description = f"You now have **{role.name}**."
            await interaction.response.send_message(embed=box, ephemeral=True)
        except (discord.Forbidden, discord.HTTPException):
            try:
                await interaction.response.send_message(
                    embed=ui.err("I can't manage that role — my role must sit above it.",
                                 "Missing permission"),
                    ephemeral=True)
            except (discord.Forbidden, discord.HTTPException):
                pass


def rr_register_saved() -> None:
    for gid, menus in rr_data.items():
        for m in menus:
            try:
                view = RoleMenuView(int(gid), [int(r) for r in m.get("roles", [])])
                guild = bot.get_guild(int(gid))
                if guild:
                    for b in view.children:
                        role = guild.get_role(b.role_id)
                        if role:
                            b.label = role.name[:80]
                            b.style = discord.ButtonStyle.primary
                bot.add_view(view)
            except Exception:
                pass


# ---------- giveaways ----------
GIVEAWAY_FILE = DATA_DIR / "giveaways.json"


def _load_gw() -> dict:
    try:
        d = json.loads(GIVEAWAY_FILE.read_text(encoding="utf-8")) if GIVEAWAY_FILE.exists() else {}
        return d if isinstance(d, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _save_gw(data: dict) -> None:
    try:
        GIVEAWAY_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


giveaway_data: dict = _load_gw()  # id -> {guild,channel,message,prize,ends_at,winners_n,host,entrants,status,...}


def parse_duration(s: str) -> int | None:
    """'10m','2h','7d','60s' -> seconds (60s..30d). None if invalid."""
    import re as _re
    m = _re.match(r"^\s*(\d+)\s*([smhd])\s*$", (s or "").lower())
    if not m:
        return None
    secs = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return secs if 60 <= secs <= 30 * 86400 else None


def gw_embed(g: dict, ended: bool = False) -> discord.Embed:
    prize, n, ends = g["prize"], int(g["winners_n"]), int(g["ends_at"])
    entries = len(g.get("entrants", []))
    if ended:
        winners = g.get("winners", [])
        em = ui.embed("🎉  Giveaway Ended", kind="success",
                      footer=f"{ui.FOOTER} • giveaway results")
        em.description = f"## {prize}"
        em.add_field(name="🏆 Winner(s)",
                     value=", ".join(f"<@{w}>" for w in winners) if winners
                     else "*No entries — nobody wins this time.*",
                     inline=False)
        em.add_field(name="👥 Entries", value=f"**{entries}**", inline=True)
        req = int(g.get("req_invites") or 0)
        if req:
            em.add_field(name="📨 Requirement",
                         value=f"Invite at least **{req}** member{'s' if req != 1 else ''}",
                         inline=False)
        return em
    host = f"<@{g['host']}>" if str(g.get("host", "")).isdigit() and int(g["host"]) else "the dashboard"
    em = ui.embed("🎁  Giveaway", kind="gold", footer=f"{ui.FOOTER} • click 🎉 to enter")
    em.description = f"## {prize}"
    em.add_field(name="🏆 Winners", value=f"**{n}**", inline=True)
    em.add_field(name="👥 Entries", value=f"**{entries}**", inline=True)
    em.add_field(name="⏰ Ends", value=f"<t:{ends}:R>", inline=True)
    em.add_field(name="👤 Hosted by", value=host, inline=True)
    req = int(g.get("req_invites") or 0)
    if req:
        em.add_field(name="📨 Requirement",
                     value=f"Invite at least **{req}** member{'s' if req != 1 else ''}",
                     inline=False)
    return em


class GiveawayView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Enter Giveaway", emoji="🎉",
                       style=discord.ButtonStyle.success, custom_id="gw_enter")
    async def enter(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        guild = interaction.guild
        if guild is None:
            return
        g = next((x for x in giveaway_data.values()
                  if x.get("guild") == str(guild.id)
                  and x.get("message") == interaction.message.id
                  and x.get("status") == "active"), None)
        if g is None:
            try:
                await interaction.response.send_message(
                    embed=ui.warn("This giveaway already ended.", "Giveaways"),
                    ephemeral=True)
            except (discord.Forbidden, discord.HTTPException):
                pass
            return
        uid = str(interaction.user.id)
        entrants = g.setdefault("entrants", [])
        req = int(g.get("req_invites") or 0)
        if req and uid not in entrants:
            have = invite_count(guild, interaction.user.id)
            if have < req:
                try:
                    await interaction.response.send_message(
                        embed=ui.warn(
                            f"You need to invite at least **{req}** "
                            f"member{'s' if req != 1 else ''} to enter this giveaway.\n"
                            f"You've invited **{have}** so far.",
                            "🎁 Giveaway requirement"),
                        ephemeral=True)
                except (discord.Forbidden, discord.HTTPException):
                    pass
                return
        if uid in entrants:
            entrants.remove(uid)
            msg, kind = "You left the giveaway.", "info"
        else:
            entrants.append(uid)
            msg, kind = f"You're in! Good luck 🎉 ({len(entrants)} entries)", "success"
        _save_gw(giveaway_data)
        try:
            await interaction.message.edit(embed=gw_embed(g))
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass
        try:
            await interaction.response.send_message(embed=ui.embed("🎁 Giveaway", msg, kind),
                                                    ephemeral=True)
        except (discord.Forbidden, discord.HTTPException):
            pass


def _gw_find(guild_id: int, gid: str | None = None, active_only: bool = False) -> dict | None:
    items = [g for g in giveaway_data.values() if g.get("guild") == str(guild_id)]
    if gid:
        gid = gid.strip().lower()
        items = [g for g in items if g["id"].lower().startswith(gid)]
    if active_only:
        items = [g for g in items if g.get("status") == "active"]
    items.sort(key=lambda g: g.get("created", 0), reverse=True)
    return items[0] if items else None


async def create_giveaway(guild: discord.Guild, channel, prize: str,
                          dur_s: int, winners_n: int, host_id: int,
                          req_invites: int = 0) -> str:
    gid = uuid.uuid4().hex[:8]
    now = time.time()
    g = {"id": gid, "guild": str(guild.id), "channel": channel.id, "message": 0,
         "prize": prize[:200], "duration_s": dur_s, "ends_at": now + dur_s,
         "winners_n": max(1, min(10, winners_n)), "host": str(host_id),
         "req_invites": max(0, min(100, int(req_invites or 0))),
         "entrants": [], "status": "active", "winners": [], "created": now, "rerolls": 0}
    msg = await channel.send(embed=gw_embed(g), view=GiveawayView())
    g["message"] = msg.id
    giveaway_data[gid] = g
    _save_gw(giveaway_data)
    return gid


async def end_giveaway(gid: str, by: str = "auto") -> str:
    g = giveaway_data.get(gid)
    if g is None:
        return "❌ Giveaway not found."
    if g.get("status") != "active":
        return "⚠️ That giveaway already ended."
    g["status"] = "ended"
    g["ended_at"] = time.time()
    g["ended_by"] = str(by)
    guild = bot.get_guild(int(g["guild"]))
    entrants = list(g.get("entrants", []))
    req = int(g.get("req_invites") or 0)
    if req and guild is not None:
        entrants = [uid for uid in entrants
                    if guild.get_member(int(uid)) is not None
                    and invite_count(guild, int(uid)) >= req]
    n = min(int(g["winners_n"]), len(entrants))
    g["winners"] = random.sample(entrants, n) if n else []
    _save_gw(giveaway_data)
    if guild is None:
        return "✅ Ended (server gone)."
    channel = guild.get_channel(g["channel"])
    mention = ", ".join(f"<@{w}>" for w in g["winners"]) if g["winners"] else "nobody"
    try:
        if channel:
            try:
                msg = await channel.fetch_message(g["message"])
                await msg.edit(embed=gw_embed(g, ended=True), view=None)
            except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                pass
            if g["winners"]:
                await channel.send(f"🎉 Congrats {mention}! You won **{g['prize']}**!")
            else:
                await channel.send(f"😢 Giveaway **{g['prize']}** ended with no entries.")
    except (discord.Forbidden, discord.HTTPException):
        pass
    if g["winners"]:
        return f"✅ Ended — winner(s): {mention}"
    return "✅ Ended with no entries."


async def reroll_giveaway(gid: str) -> str:
    g = giveaway_data.get(gid)
    if g is None:
        return "❌ Giveaway not found."
    if g.get("status") != "ended":
        return "⚠️ Only ended giveaways can be rerolled. End it first."
    guild = bot.get_guild(int(g["guild"]))
    entrants = list(g.get("entrants", []))
    req = int(g.get("req_invites") or 0)
    if req and guild is not None:
        entrants = [uid for uid in entrants
                    if guild.get_member(int(uid)) is not None
                    and invite_count(guild, int(uid)) >= req]
    if not entrants:
        return "😢 No eligible entries to reroll from."
    prev = set(g.get("winners", []))
    pool = [u for u in entrants if u not in prev] or entrants
    n = min(int(g["winners_n"]), len(pool))
    g["winners"] = random.sample(pool, n)
    g["rerolls"] = int(g.get("rerolls", 0)) + 1
    _save_gw(giveaway_data)
    mention = ", ".join(f"<@{w}>" for w in g["winners"])
    if guild:
        channel = guild.get_channel(g["channel"])
        if channel:
            try:
                try:
                    msg = await channel.fetch_message(g["message"])
                    await msg.edit(embed=gw_embed(g, ended=True))
                except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                    pass
                await channel.send(f"🔁 Reroll! New winner(s): {mention} — **{g['prize']}**!")
            except (discord.Forbidden, discord.HTTPException):
                pass
    return f"✅ Rerolled — new winner(s): {mention}"


@tasks.loop(seconds=30)
async def gw_loop() -> None:
    now = time.time()
    for gid, g in list(giveaway_data.items()):
        if g.get("status") == "active" and float(g.get("ends_at", 0)) <= now:
            try:
                await end_giveaway(gid)
            except Exception as exc:
                print(f"[giveaway] auto-end failed {gid}: {exc}")


@bot.command(name="rolemenu")
@owner_or_admin()
async def cmd_rolemenu(ctx: commands.Context, *args: str) -> None:
    """Role buttons. Usage: .rolemenu @role1 @role2 ... | .rolemenu clear"""
    if args and args[0].lower() in ("clear", "off", "reset"):
        for m in rr_data.get(str(ctx.guild.id), []):
            try:
                ch = ctx.guild.get_channel(m["channel"])
                msg = await ch.fetch_message(m["message"]) if ch else None
                if msg:
                    await msg.delete()
            except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                pass
        rr_data[str(ctx.guild.id)] = []
        _save_rr(rr_data)
        await ctx.send(embed=ui.ok("All role menus were deleted.", "Role menu cleared"))
        return
    rids = []
    for a in args:
        try:
            r = ctx.guild.get_role(int(a.strip("<>@#!&")))
        except ValueError:
            continue
        if r and r != ctx.guild.default_role and r.id not in rids \
                and not r.permissions.administrator and not r.managed:
            rids.append(r.id)
    if not rids:
        await ctx.send(embed=ui.info(f"`{PREFIX}rolemenu @role1 @role2 ...`\n"
                                     "Admin and bot-managed roles can't be self-served.",
                                     "Role menu"))
        return
    embed = ui.embed("🎭  Pick Your Roles",
                     "Tap a button to add or remove a role — changes apply instantly.",
                     kind="brand", footer=f"{ui.FOOTER} • buttons stay live after restarts")
    view = RoleMenuView(ctx.guild.id, rids)
    for b in view.children:
        role = ctx.guild.get_role(b.role_id)
        if role:
            b.label = role.name[:80]
            b.style = discord.ButtonStyle.primary
    try:
        msg = await ctx.send(embed=embed, view=view)
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"I couldn't post the menu: {exc}"))
        return
    rr_data.setdefault(str(ctx.guild.id), []).append(
        {"channel": ctx.channel.id, "message": msg.id, "roles": rids})
    _save_rr(rr_data)
    await ctx.send(embed=ui.ok(f"Menu live with **{len(rids)}** role(s) — "
                               "it survives restarts.", "Role menu posted"))


# ---------- tickets ----------

def _ticket_store(guild_id: int) -> dict:
    key = str(guild_id)
    store = ticket_data.setdefault(key, {"seq": 0, "tickets": {}})
    store.setdefault("seq", 0)
    store.setdefault("tickets", {})
    return store


def _ticket_is_staff(member, cfg: dict) -> bool:
    if member.id in OWNER_IDS:
        return True
    try:
        if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
            return True
    except Exception:
        pass
    rid = cfg.get("ticket_staff_role_id")
    return bool(rid and any(getattr(r, "id", None) == rid for r in member.roles))


def _find_ticket(guild_id: int, channel_id: int):
    for num, rec in _ticket_store(guild_id)["tickets"].items():
        if rec.get("channel_id") == channel_id:
            return num, rec
    return None


def _ticket_members(guild) -> list:
    members = getattr(guild, "members", None) or []
    if isinstance(members, dict):
        return list(members.values())
    return list(members)


def _ticket_support_ping(guild, cfg: dict):
    """(content, allowed_mentions) that ping ONLY the Staff Support role.

    Ticket-open alerts must never ping @everyone, devs, or random admins —
    only members of the configured support role (`ticket_staff_role_id`).
    With no support role configured this pings nobody at all."""
    role = None
    get_role = getattr(guild, "get_role", None)
    if callable(get_role):
        try:
            role = get_role((cfg or {}).get("ticket_staff_role_id") or 0)
        except Exception:
            role = None
    if role is None or not getattr(role, "id", None):
        return "", discord.AllowedMentions.none()
    return (getattr(role, "mention", None) or f"<@&{role.id}>",
            discord.AllowedMentions(everyone=False, users=False,
                                    roles=[role.id], replied_user=False))


def _ticket_priority_ids(guild, opener=None) -> set:
    """People auto-added to every ticket besides the Staff Support role:
    the opener and the server owner. Devs, bot owners and other admins are
    deliberately NOT auto-added — being added to a private thread notifies
    them every time a ticket opens. They can still `.ticketjoin` (or be
    `.ticketadd`-ed) when actually needed."""
    ids = set()
    if opener is not None and getattr(opener, "id", None):
        ids.add(opener.id)
    owner_id = getattr(guild, "owner_id", None)
    if owner_id:
        ids.add(int(owner_id))
    bot_id = getattr(getattr(bot, "user", None), "id", 0)
    if bot_id:
        ids.discard(bot_id)
    return ids


def _ticket_invitees(guild, cfg: dict, opener, staff_role=None, staff_limit: int = 50) -> list:
    """Ordered, de-duped invite list: opener → server owner → Staff
    Support role members (capped). Only these people get added (and thus
    notified) when a ticket opens — devs/bot owners/admins are NOT
    auto-added anymore; they can `.ticketjoin` when needed."""
    seen = set()
    out = []

    def _add(member) -> bool:
        mid = getattr(member, "id", None)
        if not mid or mid in seen or getattr(member, "bot", False):
            return False
        if mid == getattr(getattr(bot, "user", None), "id", 0):
            return False
        seen.add(mid)
        out.append(member)
        return True

    _add(opener)
    owner_id = getattr(guild, "owner_id", None)
    get_member = getattr(guild, "get_member", None)
    if owner_id and callable(get_member):
        try:
            _add(get_member(owner_id))
        except Exception:
            pass
    owner_attr = getattr(guild, "owner", None)
    if owner_attr is not None and getattr(owner_attr, "id", None) == owner_id:
        _add(owner_attr)
    members = _ticket_members(guild)
    role = staff_role
    if role is None:
        get_role = getattr(guild, "get_role", None)
        if callable(get_role):
            try:
                role = get_role(cfg.get("ticket_staff_role_id") or 0)
            except Exception:
                role = None
    staff_members = list(getattr(role, "members", None) or []) if role is not None else []
    if not staff_members and role is not None:
        rid = getattr(role, "id", None)
        staff_members = [m for m in members
                         if any(getattr(r, "id", None) == rid
                                for r in (getattr(m, "roles", None) or []))]
    added_staff = 0
    for m in staff_members:
        if getattr(m, "id", None) in seen:
            continue
        if added_staff >= staff_limit:
            break
        if _add(m):
            added_staff += 1
    return out


# Wigglesworth's opener ("everyone") role — granted thread-send on the ticket
# channel so members added to a ticket can actually type in it. Resolved per
# guild below, so it is simply ignored on any other server.
_TICKET_KNOWN_OPENER_ROLE_ID = 1551097539804008585


async def _maybe_await(value):
    if hasattr(value, "__await__"):
        await value
    return value


def _ticket_access_roles(guild, cfg: dict) -> list:
    """Roles that must be able to SEND inside ticket threads."""
    roles = []
    seen = set()

    def _add(role) -> None:
        rid = getattr(role, "id", None)
        if rid is not None and rid not in seen:
            seen.add(rid)
            roles.append(role)

    get_role = getattr(guild, "get_role", None)
    if callable(get_role):
        for rid in (cfg.get("ticket_staff_role_id"),
                    cfg.get("ticket_opener_role_id"),
                    _TICKET_KNOWN_OPENER_ROLE_ID):
            if rid:
                try:
                    _add(get_role(int(rid)))
                except Exception:
                    pass
    _add(getattr(guild, "default_role", None))
    return roles


async def _ensure_ticket_thread_access(guild, thread, cfg: dict,
                                       parent_channel=None) -> dict:
    """Let ticket members actually TYPE in the thread.

    Private threads inherit send permission from the parent channel. Ticket
    panel channels are usually read-only (``send_messages`` denied for
    @everyone), and without ``send_messages_in_threads`` everyone can view
    the thread but nobody — opener or staff — can type in it. Grant thread
    sending (not normal channel sending, so the panel stays read-only) to
    @everyone, the staff role, and the opener role on the parent channel.
    Visibility stays invite-only: private-thread membership still gates who
    can see the thread at all.
    """
    result = {"roles": [], "channels": [], "errors": []}
    parent = parent_channel or getattr(thread, "parent", None)
    if parent is None and getattr(thread, "parent_id", None):
        get_channel = getattr(guild, "get_channel", None)
        if callable(get_channel):
            parent = get_channel(thread.parent_id)
    targets = []
    if parent is not None:
        targets.append(parent)
        # Grant on the category too whenever one exists — synced or not — so
        # thread-sending keeps working even if the channel's sync setting
        # changes, and a deny on the category can't override the channel.
        category = getattr(parent, "parent", None) or getattr(parent, "category", None)
        if category is not None:
            targets.append(category)
    roles = _ticket_access_roles(guild, cfg)
    for target in targets:
        set_permissions = getattr(target, "set_permissions", None)
        if not callable(set_permissions):
            continue
        for role in roles:
            try:
                await _maybe_await(set_permissions(
                    role, view_channel=True, send_messages_in_threads=True,
                    read_message_history=True))
                # Verify the grant actually stuck when we can read it back.
                overwrites_for = getattr(target, "overwrites_for", None)
                if callable(overwrites_for):
                    current = overwrites_for(role)
                    if getattr(current, "send_messages_in_threads", None) is not True:
                        result["errors"].append(
                            f"{target} / {role}: grant did not stick")
                        continue
                result["roles"].append(getattr(role, "id", None))
                result["channels"].append(getattr(target, "id", None))
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                result["errors"].append(f"{target} / {role}: {exc}")
    edit = getattr(thread, "edit", None)
    if callable(edit):
        try:
            await _maybe_await(edit(locked=False, archived=False))
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"thread unlock: {exc}")
    return result


def _ticket_open_block(guild_id, user, cfg=None):
    """Anti-spam gate for opening tickets. Returns an error string, or None.

    One OPEN ticket per member at a time, plus a short cooldown
    (`ticket_cooldown_seconds`, default 60s) after a ticket closes, so
    nobody can flood the server with ticket threads. Staff/owners are
    exempt (they test and manage tickets)."""
    if user is None or getattr(user, "id", None) is None:
        return "I couldn't tell who you are — try again in the server."
    cfg = cfg if cfg is not None else get_config(guild_id)
    try:
        if _ticket_is_staff(user, cfg):
            return None
    except Exception:
        pass
    store = _ticket_store(guild_id)
    uid = user.id
    last_closed = 0.0
    for num, rec in store["tickets"].items():
        if rec.get("owner_id") != uid:
            continue
        if rec.get("status") == "open":
            ch_id = rec.get("channel_id")
            where = f" in <#{ch_id}>" if ch_id else ""
            return (f"You already have an open ticket (#{num}{where}). "
                    "Please finish that one first — staff can only help "
                    "with one ticket at a time.")
        closed = rec.get("closed") or rec.get("created") or 0
        try:
            last_closed = max(last_closed, float(closed))
        except (TypeError, ValueError):
            pass
    try:
        cooldown = int(cfg.get("ticket_cooldown_seconds", 60) or 0)
    except (TypeError, ValueError):
        cooldown = 60
    cooldown = max(0, min(cooldown, 3600))
    if cooldown and last_closed:
        remaining = cooldown - (time.time() - last_closed)
        if remaining > 0:
            secs = int(remaining + 0.999)
            return (f"Slow down — you can open another ticket in about "
                    f"{secs}s. If staff closed your last ticket by mistake, "
                    f"ask them in chat and they'll reopen it for you.")
    return None


async def _ticket_create(guild, user, subject: str, fallback_channel=None):
    cfg = get_config(guild.id)
    if not cfg.get("ticket_enabled", True):
        return None, "Tickets are disabled."
    ch = guild.get_channel(cfg.get("ticket_channel_id") or 0)
    if ch is None and fallback_channel is not None:
        ch = fallback_channel
    if isinstance(ch, discord.Thread):
        ch = ch.parent
    if not isinstance(ch, discord.TextChannel):
        return None, "No ticket channel is set up. Ask staff to run `.ticketsetup #channel @role`."
    block = _ticket_open_block(guild.id, user, cfg)
    if block:
        return None, block
    store = _ticket_store(guild.id)
    store["seq"] = int(store.get("seq", 0)) + 1
    num = store["seq"]
    subject = " ".join((subject or "Support").split())[:60] or "Support"
    import re as _re
    safe = _re.sub(r"[^a-z0-9-]+", "-", subject.lower()).strip("-")[:30] or "ticket"
    try:
        thread = await ch.create_thread(
            name=f"ticket-{num:04d}-{safe}",
            type=discord.ChannelType.private_thread,
            auto_archive_duration=10080,
            reason=f"Ticket #{num:04d} opened by {user}",
        )
    except (discord.Forbidden, discord.HTTPException) as exc:
        store["seq"] -= 1
        return None, f"I couldn't create the ticket thread: {exc}"
    try:
        await thread.add_user(user)
    except (discord.Forbidden, discord.HTTPException):
        pass
    role = guild.get_role(cfg.get("ticket_staff_role_id") or 0)
    invitees = _ticket_invitees(guild, cfg, user, role)
    priority_ids = _ticket_priority_ids(guild, user)
    failed = []
    for m in invitees:
        if getattr(m, "id", 0) == getattr(user, "id", 0):
            continue  # opener already added above
        try:
            await thread.add_user(m)
        except (discord.Forbidden, discord.HTTPException):
            failed.append(m)
    failed_priority = [m for m in failed if getattr(m, "id", None) in priority_ids]
    # Make sure opener + staff can actually SEND in the thread (read-only
    # panel channels otherwise leave everyone able to view but unable to type).
    # Automatic on every new ticket — `.ticketfix` is only needed for tickets
    # opened before this ran, or if this ever reports an error.
    access = await _ensure_ticket_thread_access(guild, thread, cfg, parent_channel=ch)
    access_errors = access.get("errors") or []
    store["tickets"][f"{num:04d}"] = {
        "channel_id": thread.id, "owner_id": user.id, "subject": subject,
        "status": "open", "created": time.time(), "closed": None, "closer": None,
    }
    _save_tickets()
    em = ui.embed(
        f"Ticket #{num:04d} - {subject}",
        f"{user.mention} opened a ticket. Staff will be with you shortly.\n"
        f"Use `{PREFIX}ticketclose` to close it.",
        "info",
    )
    # Ping ONLY Staff Support — never @everyone/devs/opener.
    ping_content, ping_mentions = _ticket_support_ping(guild, cfg)
    try:
        await thread.send(content=ping_content or None, embed=em,
                          allowed_mentions=ping_mentions)
    except (discord.Forbidden, discord.HTTPException):
        pass
    if failed_priority:
        names = ", ".join(str(m) for m in failed_priority)
        try:
            await thread.send(
                f"⚠️ I couldn't add {names} to this ticket, so they can't see it yet. "
                f"A staff member can fix that with `{PREFIX}ticketadd @user` inside this thread.",
                allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            pass
        await send_log(guild, f"Ticket #{num:04d}: failed to add priority staff ({names}) to the thread",
                       allowed_mentions=discord.AllowedMentions.none())
    if access_errors:
        detail = "; ".join(str(e) for e in access_errors[:2])
        try:
            await thread.send(
                "⚠️ I couldn't fully set typing permissions for this ticket "
                f"({detail}). The bot needs the **Manage Channel** permission "
                f"on the ticket channel — once that's granted, staff can retry "
                f"with `{PREFIX}ticketfix`.",
                allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            pass
        await send_log(guild, f"Ticket #{num:04d}: typing-permission grants failed ({detail})",
                       allowed_mentions=discord.AllowedMentions.none())
    track(guild.id, "ticket", action="open", number=num)
    await send_log(guild, f"Ticket #{num:04d} opened by {user} (`{user.id}`): {sanitize_mentions(subject)}",
                   allowed_mentions=discord.AllowedMentions.none())
    return thread, None


async def _ticket_close(guild, channel, user, reason: str = "") -> str | None:
    found = _find_ticket(guild.id, channel.id)
    if not found:
        return "This isn't a ticket thread."
    num, rec = found
    cfg = get_config(guild.id)
    if rec.get("status") == "closed":
        return "That ticket is already closed."
    if not (rec.get("owner_id") == user.id or _ticket_is_staff(user, cfg)):
        return "Only the ticket owner or staff can close this ticket."
    rec["status"] = "closed"
    rec["closed"] = time.time()
    rec["closer"] = user.id
    rec["reason"] = (reason or "")[:200]
    _save_tickets()
    owner = guild.get_member(rec.get("owner_id") or 0)
    transcript = (
        f"Ticket #{num} - {rec.get('subject', 'Support')}\n"
        f"Opened by: {owner or rec.get('owner_id')}\n"
        f"Closed by: {user} (`{user.id}`)\n"
        f"Reason: {rec.get('reason') or 'none'}"
    )
    logch = guild.get_channel(cfg.get("ticket_log_channel_id") or 0)
    if logch is not None:
        try:
            await logch.send(transcript[:1900],
                             allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            pass
    try:
        await channel.send(embed=ui.ok(f"Ticket #{num} closed by {user}.", "Ticket closed"))
        await channel.edit(locked=True, archived=True, reason=f"Ticket closed by {user}")
    except (discord.Forbidden, discord.HTTPException):
        pass
    track(guild.id, "ticket", action="close", number=num)
    await send_log(guild, f"Ticket #{num} closed by {user} (`{user.id}`)")
    return None


class TicketModal(discord.ui.Modal, title="Open a ticket"):
    subject = discord.ui.TextInput(
        label="Subject", placeholder="What do you need help with?", max_length=80)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        thread, err = await _ticket_create(
            interaction.guild, interaction.user, self.subject.value, interaction.channel)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
        else:
            await interaction.response.send_message(f"Ticket opened: {thread.mention}", ephemeral=True)


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open a ticket", style=discord.ButtonStyle.primary,
                       custom_id="wigglesworth_ticket_open")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is not None:
            block = _ticket_open_block(
                interaction.guild.id, interaction.user,
                get_config(interaction.guild.id))
            if block:
                await interaction.response.send_message(block, ephemeral=True)
                return
        await interaction.response.send_modal(TicketModal())


@bot.command(name="ticket")
async def cmd_ticket(ctx: commands.Context, *, subject: str = "") -> None:
    thread, err = await _ticket_create(ctx.guild, ctx.author, subject, ctx.channel)
    if err:
        await ctx.send(embed=ui.err(err))
        return
    await ctx.send(embed=ui.ok(f"Ticket opened: {thread.mention}", "Ticket"))


def _parse_ticketsetup_targets(ctx, args: str = ""):
    """Resolve ticketsetup targets from picker mentions OR typed/pasted IDs.

    Discord picker mentions populate ``channel_mentions``/``role_mentions``, but
    IDs pasted as raw text (``<#123...>``, ``<@&123...>``, or bare numbers) often
    arrive as plain text with empty mention lists. Accept both, in typed order:
    ticket channel, staff role, optional log channel.
    Returns ``(channels, roles, unresolved_ids)``.
    """
    guild = getattr(ctx, "guild", None)
    chans: list = []
    roles: list = []

    def _add(lst, obj) -> None:
        if obj is not None and all(getattr(o, "id", None) != getattr(obj, "id", None)
                                   for o in lst):
            lst.append(obj)

    message = getattr(ctx, "message", None)
    for ch in getattr(message, "channel_mentions", None) or []:
        _add(chans, ch)
    for role in getattr(message, "role_mentions", None) or []:
        _add(roles, role)

    text = args or ""
    typed_chans = [int(x) for x in re.findall(r"<#(\d+)>", text)]
    typed_roles = [int(x) for x in re.findall(r"<@&(\d+)>", text)]
    if not typed_chans and not typed_roles:
        bare = [int(x) for x in re.findall(r"\b\d{17,20}\b", text)]
        if len(bare) >= 2:  # bare order assumed: channel, role, [log channel]
            typed_chans = [bare[0], *bare[2:]]
            typed_roles = [bare[1]]
        elif bare:
            typed_chans = bare

    unresolved: list[int] = []
    for cid in typed_chans:
        ch = guild.get_channel(cid) if guild is not None else None
        if ch is None:
            unresolved.append(cid)
        else:
            _add(chans, ch)
    for rid in typed_roles:
        role = guild.get_role(rid) if guild is not None else None
        if role is None:
            unresolved.append(rid)
        else:
            _add(roles, role)
    return chans, roles, unresolved


@bot.command(name="ticketsetup")
@owner_or_admin()
async def cmd_ticketsetup(ctx: commands.Context, *, args: str = "") -> None:
    chans, roles, unresolved = _parse_ticketsetup_targets(ctx, args)
    if not chans or not roles:
        detail = ""
        if unresolved:
            detail = ("\nI couldn't find these IDs in this server: "
                      + ", ".join(str(x) for x in unresolved) + ".")
        await ctx.send(embed=ui.info(
            f"Usage: `{PREFIX}ticketsetup #ticket-channel @StaffRole [#log-channel]`"
            f"{detail}\nYou can pick the channel/role, or paste their IDs.",
            "Ticket setup"))
        return
    ch, role = chans[0], roles[0]
    logch = chans[1] if len(chans) > 1 else None
    if not isinstance(ch, discord.TextChannel):
        await ctx.send(embed=ui.err(
            f"{ch.mention} isn't a text channel — tickets need a text channel to "
            "open threads in."))
        return
    opener_role = roles[1] if len(roles) > 1 else None
    update_config(
        ctx.guild.id,
        ticket_enabled=True,
        ticket_channel_id=ch.id,
        ticket_staff_role_id=role.id,
        ticket_opener_role_id=(opener_role.id if opener_role is not None
                               else get_config(ctx.guild.id).get("ticket_opener_role_id")),
        ticket_log_channel_id=logch.id if logch is not None else None,
    )
    # Grant thread-send on the panel channel right away so the first new
    # ticket is typeable without waiting for anything else.
    await _ensure_ticket_thread_access(ctx.guild, ch, get_config(ctx.guild.id),
                                       parent_channel=ch)
    await ctx.send(embed=ui.ok(
        f"Tickets set up in {ch.mention} with staff role {role.mention}."
        + (f" Transcripts go to {logch.mention}." if logch is not None else ""),
        "Ticket setup"))


@bot.command(name="ticketpanel")
@owner_or_admin()
async def cmd_ticketpanel(ctx: commands.Context) -> None:
    cfg = get_config(ctx.guild.id)
    ch = ctx.guild.get_channel(cfg.get("ticket_channel_id") or 0) or ctx.channel
    try:
        await ch.send(embed=ui.info(
            "Need help? Open a private ticket and staff will jump in.", "Support tickets"),
            view=TicketPanelView())
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"I couldn't post the panel: {exc}"))
        return
    await ctx.send(embed=ui.ok(f"Ticket panel posted in {ch.mention}.", "Ticket panel"))


@bot.command(name="ticketclose")
async def cmd_ticketclose(ctx: commands.Context, *, reason: str = "") -> None:
    err = await _ticket_close(ctx.guild, ctx.channel, ctx.author, reason)
    if err:
        await ctx.send(embed=ui.err(err))


@bot.command(name="ticketlist")
async def cmd_ticketlist(ctx: commands.Context) -> None:
    cfg = get_config(ctx.guild.id)
    if not _ticket_is_staff(ctx.author, cfg):
        await ctx.send(embed=ui.err("Only staff can list tickets."))
        return
    store = _ticket_store(ctx.guild.id)
    open_tickets = [(n, r) for n, r in store["tickets"].items() if r.get("status") == "open"]
    if not open_tickets:
        await ctx.send(embed=ui.info("No open tickets.", "Tickets"))
        return
    lines = []
    for n, r in open_tickets[-15:]:
        ch = ctx.guild.get_channel(r.get("channel_id") or 0)
        owner = ctx.guild.get_member(r.get("owner_id") or 0)
        lines.append(f"`#{n}` {r.get('subject', 'Support')} - {owner or r.get('owner_id')} - {ch.mention if ch else 'gone'}")
    await ctx.send(embed=ui.embed("Open tickets", "\n".join(lines)[:4000], "info"))


@bot.command(name="ticketadd")
async def cmd_ticketadd(ctx: commands.Context, member: discord.Member | None = None) -> None:
    cfg = get_config(ctx.guild.id)
    if not _ticket_is_staff(ctx.author, cfg):
        await ctx.send(embed=ui.err("Only staff can add people to tickets."))
        return
    found = _find_ticket(ctx.guild.id, ctx.channel.id)
    if not found or member is None:
        await ctx.send(embed=ui.err("Use this inside a ticket thread and mention a member."))
        return
    try:
        await ctx.channel.add_user(member)
        await _ensure_ticket_thread_access(ctx.guild, ctx.channel, cfg)
        await ctx.send(embed=ui.ok(f"Added {member.mention} to this ticket.", "Ticket"))
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"Couldn't add them: {exc}"))


@bot.command(name="ticketjoin")
async def cmd_ticketjoin(ctx: commands.Context, number: str = "") -> None:
    """Add yourself to a ticket thread (staff/owner). Usage: .ticketjoin [number]"""
    cfg = get_config(ctx.guild.id)
    if not _ticket_is_staff(ctx.author, cfg):
        await ctx.send(embed=ui.err("Only staff can join tickets this way."))
        return
    store = _ticket_store(ctx.guild.id)
    tickets = store["tickets"]
    key = ""
    digits = "".join(c for c in (number or "") if c.isdigit())
    if digits:
        key = f"{int(digits):04d}"
        rec = tickets.get(key)
        if rec is None:
            await ctx.send(embed=ui.err(f"No ticket #{key} found."))
            return
    else:
        open_keys = [n for n, r in tickets.items() if r.get("status") == "open"]
        if not open_keys:
            await ctx.send(embed=ui.info("No open tickets to join.", "Tickets"))
            return
        key = max(open_keys)
        rec = tickets[key]
    if rec.get("status") == "closed":
        await ctx.send(embed=ui.err(f"Ticket #{key} is already closed."))
        return
    ch = ctx.guild.get_channel(rec.get("channel_id") or 0)
    if ch is None:
        try:
            ch = await ctx.guild.fetch_channel(rec.get("channel_id") or 0)
        except (discord.Forbidden, discord.HTTPException, ValueError):
            ch = None
    if ch is None:
        await ctx.send(embed=ui.err(f"I couldn't find ticket #{key}'s thread — it may have been deleted."))
        return
    try:
        await ch.add_user(ctx.author)
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"Couldn't add you to ticket #{key}: {exc}"))
        return
    fixed = await _ensure_ticket_thread_access(ctx.guild, ch, cfg)
    note = ""
    if fixed["errors"]:
        note = "\nSome permissions couldn't be updated — check the bot can manage the ticket channel."
    await ctx.send(embed=ui.ok(
        f"You're in ticket #{key}: {ch.mention} — typing access refreshed.{note}", "Ticket"))


@bot.command(name="ticketfix", aliases=["ticketrepair"])
async def cmd_ticketfix(ctx: commands.Context, number: str = "") -> None:
    """Repair typing access on a ticket (staff/owner).

    Usage: .ticketfix [number] — run it anywhere; fix the latest open ticket
    or the ticket with that number. Run **`.ticketsetup`** again if every
    ticket is affected, which grants thread-send on the panel channel.
    """
    cfg = get_config(ctx.guild.id)
    if not _ticket_is_staff(ctx.author, cfg):
        await ctx.send(embed=ui.err("Only staff can fix tickets."))
        return
    store = _ticket_store(ctx.guild.id)
    tickets = store["tickets"]
    digits = "".join(c for c in (number or "") if c.isdigit())
    if digits:
        key = f"{int(digits):04d}"
        rec = tickets.get(key)
        if rec is None:
            await ctx.send(embed=ui.err(f"No ticket #{key} found."))
            return
    else:
        found = _find_ticket(ctx.guild.id, ctx.channel.id)
        if found:
            key, rec = found
        else:
            open_keys = [n for n, r in tickets.items() if r.get("status") == "open"]
            if not open_keys:
                await ctx.send(embed=ui.info("No open tickets to fix.", "Tickets"))
                return
            key = max(open_keys)
            rec = tickets[key]
    if rec.get("status") == "closed":
        await ctx.send(embed=ui.err(f"Ticket #{key} is already closed."))
        return
    ch = ctx.guild.get_channel(rec.get("channel_id") or 0)
    if ch is None:
        try:
            ch = await ctx.guild.fetch_channel(rec.get("channel_id") or 0)
        except (discord.Forbidden, discord.HTTPException, ValueError):
            ch = None
    if ch is None:
        await ctx.send(embed=ui.err(f"I couldn't find ticket #{key}'s thread — it may have been deleted."))
        return
    opener = ctx.guild.get_member(rec.get("owner_id") or 0)
    readded = 0
    invitees = _ticket_invitees(ctx.guild, cfg, opener)
    for m in invitees:
        try:
            await ch.add_user(m)
            readded += 1
        except (discord.Forbidden, discord.HTTPException):
            pass
    fixed = await _ensure_ticket_thread_access(ctx.guild, ch, cfg)
    roles_fixed = len([r for r in fixed["roles"] if r is not None])
    detail = (f"Ticket #{key} fixed: re-added {readded} member(s), refreshed "
              f"typing permissions for {roles_fixed} role(s), and unlocked the thread.")
    if fixed["errors"]:
        detail += ("\nI couldn't update everything (the bot needs Manage "
                   "Channel permission on the ticket channel): "
                   + "; ".join(fixed["errors"][:3]))
    await ctx.send(embed=ui.ok(detail, "Ticket fixed"))


@bot.command(name="raidconfig")
@admin_only()
async def cmd_config(ctx: commands.Context, key: str = "", *, value: str = "") -> None:
    cfg = get_config(ctx.guild.id)
    if not key:
        lines = [f"**{k}**: `{v}`" for k, v in cfg.items()
                 if k not in ("whitelisted_user_ids", "whitelisted_role_ids")
                 and not k.startswith("staffdir_")]
        await ctx.send(embed=ui.embed(f"⚙️ Configuration — {ctx.guild.name}",
                                      "\n".join(lines)[:4000], "brand",
                                      footer=f"{ui.FOOTER} • `{PREFIX}raidconfig <key> <value>` to change"))
        return
    key = key.strip()
    if key.startswith("staffdir_"):
        await ctx.send(embed=ui.err(f"Use `{PREFIX}directory` to manage the staff directory."))
        return
    if key not in DEFAULT_GUILD_CONFIG:
        await ctx.send(embed=ui.err(f"Unknown key `{key}`.\nValid keys: "
                                    + ", ".join(f"`{k}`" for k in DEFAULT_GUILD_CONFIG)))
        return
    # type coercion
    default = DEFAULT_GUILD_CONFIG[key]
    try:
        if isinstance(default, bool):
            v = value.strip().lower()
            if v in ("true", "on", "yes", "1"):
                parsed = True
            elif v in ("false", "off", "no", "0"):
                parsed = False
            else:
                await ctx.send(embed=ui.err("Use `true` or `false`."))
                return
        elif isinstance(default, int) and key != "log_channel_id":
            parsed: object = int(value)
        elif key == "log_channel_id":
            parsed = int(value.strip("<#>")) if value.strip() not in ("none", "null", "0") else None
        elif isinstance(default, list):
            if key == "automod_words":
                parsed = [x.strip().lower() for x in value.split(",") if x.strip()][:100]
            else:
                parsed = [int(x.strip("<>@#!&")) for x in value.split(",") if x.strip()]
        else:
            parsed = value.strip()
            if key == "raid_action" and parsed not in VALID_ACTIONS:
                await ctx.send(embed=ui.err(f"`raid_action` must be one of "
                                            f"{sorted(VALID_ACTIONS)}."))
                return
        update_config(ctx.guild.id, **{key: parsed})
        await ctx.send(embed=ui.ok(f"`{key}` is now `{parsed}`.", "Config updated"))
    except ValueError:
        await ctx.send(embed=ui.err("Could not parse that value — expected a number or ID."))


# ---------- staff directory ----------

STAFFDIR_MENTIONS = discord.AllowedMentions(users=False, roles=False, everyone=False)
STAFFDIR_DESCRIPTION_BUDGET = 3800  # chars per card (Discord hard cap is 4096)
STAFFDIR_MAX_EMBEDS = 10            # Discord allows 10 embeds per message


def _staffdir_sections(cfg: dict) -> list[dict]:
    return [s for s in (cfg.get("staffdir_sections") or []) if isinstance(s, dict)]


def _find_role(guild: discord.Guild, raw: str) -> discord.Role | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.startswith("<@&") and raw.endswith(">"):
        raw = raw[3:-1]
    if raw.isdigit():
        return guild.get_role(int(raw))
    name = raw.lstrip("@").strip().lower()
    return discord.utils.find(lambda r: r.name.lower() == name, guild.roles)


def _section_index(guild: discord.Guild, sections: list[dict], raw: str) -> int | None:
    raw = (raw or "").strip()
    if raw.isdigit():
        n = int(raw)
        if 1 <= n <= len(sections):
            return n - 1
    role = _find_role(guild, raw)
    if role is not None:
        for i, sec in enumerate(sections):
            if sec.get("role_id") == role.id:
                return i
    return None


def _staffdir_section_block(guild: discord.Guild, sec: dict,
                            limit: int = 2400) -> str:
    """One section rendered like a rich-text staff card.

    Large ``##`` role headings and compact mention rows look the same on a
    phone and on desktop, and avoid the tall one-name-per-line list.
    """
    role = guild.get_role(sec.get("role_id") or 0)
    heading = f"## {role.mention}" if role else f"## {sec.get('title') or 'Team'}"
    desc = (sec.get("description") or "").strip()[:500]
    member_ids = sec.get("member_ids") or []
    if member_ids:
        members = [guild.get_member(i) for i in member_ids]
        members = [m for m in members if m is not None]
    elif role is not None:
        members = sorted((m for m in role.members if not m.bot),
                         key=lambda m: m.display_name.lower())
    else:
        members = []

    lines = [heading]
    if desc:
        lines.append(desc)
    base_len = len("\n".join(lines))
    remaining = limit - base_len - 2

    if members and remaining > 40:
        chosen: list[str] = []
        used = 0
        for m in members:
            piece = m.mention if not chosen else " • " + m.mention
            if used + len(piece) > remaining - 18:
                break
            chosen.append(m.mention)
            used += len(piece)
        if chosen:
            row = " • ".join(chosen)
            extra = len(members) - len(chosen)
            if extra > 0:
                suffix = f" • … +{extra} more"
                if len(row) + len(suffix) <= remaining:
                    row += suffix
            lines.append("")
            lines.append(row)
    return "\n".join(lines)[:limit]


def build_staff_directory(guild: discord.Guild, cfg: dict) -> list[discord.Embed]:
    """Render the directory as compact rich-text cards."""
    title = (cfg.get("staffdir_title") or f"{guild.name} | Staff Directory")[:256]
    intro = (cfg.get("staffdir_intro") or "").strip()[:3000]
    sections = _staffdir_sections(cfg)[:25]
    footer = f"{ui.FOOTER} • staff directory"

    def make_page(desc: str, first: bool) -> discord.Embed:
        if first:
            em = ui.embed(title, desc, "brand", footer=footer, timestamp=False)
            if guild.icon:
                em.set_thumbnail(url=guild.icon.url)
        else:
            em = ui.embed("", "", "brand", footer=footer, timestamp=False)
            em.set_author(name=f"{guild.name} • Staff Directory",
                          icon_url=guild.icon.url if guild.icon else None)
            em.description = desc
        return em

    if not sections:
        desc = (intro + "\n\n" if intro else "") + (
            "No sections yet.\n"
            f"Add one with `{PREFIX}directory add @Role <description>`.")
        page = make_page(desc, True)
        if cfg.get("staffdir_banner_url"):
            page.set_image(url=cfg["staffdir_banner_url"])
        return [page]

    # Keep the whole directory within Discord's 10-embed message limit even
    # when every section has 25 roles and long descriptions.
    section_limit = min(3400, max(800, 30000 // len(sections)))
    blocks = [_staffdir_section_block(guild, sec, section_limit)
              for sec in sections]

    pages_desc: list[str] = []
    current = intro
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if current and len(candidate) > STAFFDIR_DESCRIPTION_BUDGET:
            pages_desc.append(current)
            current = block
        else:
            current = candidate
    pages_desc.append(current)

    pages = [make_page(desc, first=(i == 0))
             for i, desc in enumerate(pages_desc[:STAFFDIR_MAX_EMBEDS])]
    if cfg.get("staffdir_banner_url"):
        pages[0].set_image(url=cfg["staffdir_banner_url"])
    if len(pages) > 1:
        for i, page in enumerate(pages, start=1):
            page.set_footer(text=f"{footer} • {i} of {len(pages)}")
    return pages


async def _staffdir_edit_posted(guild: discord.Guild) -> bool:
    cfg = get_config(guild.id)
    cid, mid = cfg.get("staffdir_channel_id"), cfg.get("staffdir_message_id")
    if not cid or not mid:
        return False
    channel = guild.get_channel(cid)
    if channel is None:
        return False
    try:
        msg = await channel.fetch_message(mid)
        await msg.edit(embeds=build_staff_directory(guild, cfg),
                       view=StaffDirectoryView(),
                       allowed_mentions=STAFFDIR_MENTIONS)
        return True
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return False


async def _staffdir_publish(guild: discord.Guild,
                            channel: discord.TextChannel) -> discord.Message:
    cfg = get_config(guild.id)
    embeds = build_staff_directory(guild, cfg)
    mid = cfg.get("staffdir_message_id")
    if mid:
        try:
            old = await channel.fetch_message(mid)
            await old.edit(embeds=embeds, view=StaffDirectoryView(),
                           allowed_mentions=STAFFDIR_MENTIONS)
            update_config(guild.id, staffdir_channel_id=channel.id)
            return old
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
    msg = await channel.send(embeds=embeds, view=StaffDirectoryView(),
                             allowed_mentions=STAFFDIR_MENTIONS)
    update_config(guild.id, staffdir_channel_id=channel.id,
                  staffdir_message_id=msg.id)
    return msg


_staffdir_refresh_tasks: dict[int, asyncio.Task] = {}


class StaffDirectoryView(discord.ui.View):
    """Persistent Refresh button attached to the posted directory."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Refresh", emoji="🔄",
                       style=discord.ButtonStyle.secondary,
                       custom_id="staffdir:refresh")
    async def refresh(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        member = interaction.user
        if (not isinstance(member, discord.Member)
                or not (member.guild_permissions.administrator
                        or member.guild_permissions.manage_guild)):
            await interaction.response.send_message(
                "Only admins can refresh the directory.", ephemeral=True)
            return
        if interaction.guild is None:
            return
        await interaction.response.defer()
        if await _staffdir_edit_posted(interaction.guild):
            await interaction.followup.send("Directory refreshed.", ephemeral=True)
        else:
            await interaction.followup.send(
                f"Couldn't find the posted directory — run "
                f"`{PREFIX}directory post #channel` again.", ephemeral=True)


def _staffdir_schedule_refresh(guild: discord.Guild, delay: float = 10.0) -> None:
    """Coalesce role changes / joins / leaves into one directory edit."""
    if guild is None:
        return
    cfg = get_config(guild.id)
    if not cfg.get("staffdir_auto", False):
        return
    if not cfg.get("staffdir_channel_id") or not cfg.get("staffdir_message_id"):
        return
    old = _staffdir_refresh_tasks.get(guild.id)
    if old is not None and not old.done():
        old.cancel()

    async def _later() -> None:
        try:
            await asyncio.sleep(delay)
            await _staffdir_edit_posted(guild)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[staffdir] auto-refresh failed: {type(exc).__name__}: {exc}")
        finally:
            if _staffdir_refresh_tasks.get(guild.id) is asyncio.current_task():
                _staffdir_refresh_tasks.pop(guild.id, None)

    try:
        _staffdir_refresh_tasks[guild.id] = asyncio.create_task(_later())
    except RuntimeError:
        pass


@bot.command(name="directory", aliases=["staffdir", "dir"])
@admin_only()
async def cmd_directory(ctx: commands.Context, action: str = "", target: str = "",
                        *, rest: str = "") -> None:
    """Build a customizable staff/team directory.

    .directory post [#channel]       post the directory with saved changes
    .directory refresh               publish all saved changes now
    .directory auto on|off           optional auto-refresh on role changes (off by default)
    .directory add @Role <desc>      add a section (members auto-list from the role)
    .directory members @Role @a @b   hand-pick the members shown
    .directory members @Role auto    go back to the role's members
    .directory desc @Role <text>     change a section's description
    .directory move @Role up|down    reorder sections
    .directory remove @Role          delete a section
    .directory title <text>          heading text
    .directory intro <text>          paragraph under the heading
    .directory banner <url|off>      bottom image
    .directory list                  show configured sections
    .directory show                  preview it here
    .directory reset confirm         delete all sections
    """
    cfg = get_config(ctx.guild.id)
    sections = [dict(s) for s in _staffdir_sections(cfg)]
    action = (action or "").lower().strip()
    rest = (rest or "").strip()

    async def save(new_sections: list[dict]) -> None:
        # Staged: the public post only changes when Refresh is pressed.
        update_config(ctx.guild.id, staffdir_sections=new_sections)

    def saved_note() -> str:
        if cfg.get("staffdir_channel_id") and cfg.get("staffdir_message_id"):
            return "\n\nPress 🔄 **Refresh** on the posted directory to apply this."
        return f"\n\nPublish it with `{PREFIX}directory post #channel`."

    if action in ("", "show", "preview"):
        await ctx.send(embeds=build_staff_directory(ctx.guild, cfg),
                       allowed_mentions=STAFFDIR_MENTIONS)
        return

    if action == "refresh":
        channel = None
        cid = cfg.get("staffdir_channel_id")
        if cid:
            channel = ctx.guild.get_channel(cid)
        if channel is None and target:
            try:
                channel = ctx.guild.get_channel(int(target.strip("<#>")))
            except ValueError:
                channel = None
        if not isinstance(channel, discord.TextChannel):
            await ctx.send(embed=ui.err(
                f"No posted directory yet — use `{PREFIX}directory post #channel` first."))
            return
        try:
            await _staffdir_publish(ctx.guild, channel)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await ctx.send(embed=ui.err(f"Couldn't refresh it: {exc}"))
            return
        await ctx.send(embed=ui.ok("Directory refreshed with everyone's current roles.",
                                   "Staff directory"))
        return

    if action in ("post", "publish", "update"):
        channel = ctx.channel
        if target:
            try:
                channel = ctx.guild.get_channel(int(target.strip("<#>"))) or channel
            except ValueError:
                pass
        if not isinstance(channel, discord.TextChannel):
            await ctx.send(embed=ui.err("Use a normal text channel."))
            return
        try:
            await _staffdir_publish(ctx.guild, channel)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await ctx.send(embed=ui.err(f"Couldn't post there: {exc}"))
            return
        await ctx.send(embed=ui.ok(
            f"Directory posted in {channel.mention}.\n"
            f"Edits are staged — press 🔄 **Refresh** on the post to apply them.",
            "Staff directory"))
        return

    if action == "title":
        text = f"{target} {rest}".strip()
        update_config(ctx.guild.id,
                      staffdir_title=None if text.lower() in ("", "reset", "none", "off") else text)
        await ctx.send(embed=ui.ok("Directory title updated." + saved_note(), "Staff directory"))
        return

    if action == "intro":
        text = f"{target} {rest}".strip()
        update_config(ctx.guild.id,
                      staffdir_intro=None if text.lower() in ("", "reset", "none", "off") else text)
        await ctx.send(embed=ui.ok("Directory intro updated." + saved_note(), "Staff directory"))
        return

    if action == "banner":
        url = f"{target} {rest}".strip()
        if url.lower() in ("off", "none", "reset", "", "0"):
            update_config(ctx.guild.id, staffdir_banner_url=None)
            await ctx.send(embed=ui.ok("Banner image removed." + saved_note(), "Staff directory"))
            return
        if not url.startswith(("http://", "https://")):
            await ctx.send(embed=ui.err("Paste a direct image URL (https://...)."))
            return
        update_config(ctx.guild.id, staffdir_banner_url=url)
        await ctx.send(embed=ui.ok("Banner image set." + saved_note(), "Staff directory"))
        return

    if action == "auto":
        state = (target.lower().strip() or rest.lower().strip())
        if state in ("on", "yes", "true", "1"):
            update_config(ctx.guild.id, staffdir_auto=True)
            await ctx.send(embed=ui.ok(
                "Auto-refresh is **on** — role changes, joins and leaves update the "
                "directory on their own (about 10s later).",
                "Staff directory"))
        elif state in ("off", "no", "false", "0"):
            update_config(ctx.guild.id, staffdir_auto=False)
            await ctx.send(embed=ui.ok(
                f"Auto-refresh is **off** — use `{PREFIX}directory refresh` when you want it updated.",
                "Staff directory"))
        else:
            cur = get_config(ctx.guild.id).get("staffdir_auto", False)
            await ctx.send(embed=ui.info(
                f"Auto-refresh is currently **{'on' if cur else 'off'}**.\n"
                f"Use `{PREFIX}directory auto on|off`.",
                "Staff directory"))
        return

    if action == "add":
        role = _find_role(ctx.guild, target)
        if role is None:
            await ctx.send(embed=ui.err(
                f"Mention the role to list: `{PREFIX}directory add @Role <description>`."))
            return
        if any(s.get("role_id") == role.id for s in sections):
            await ctx.send(embed=ui.err(
                f"{role.mention} is already a section — change it with "
                f"`{PREFIX}directory desc {role.mention} <text>`."))
            return
        if len(sections) >= 25:
            await ctx.send(embed=ui.err("Discord allows at most 25 sections per embed."))
            return
        sections.append({"role_id": role.id, "description": rest, "member_ids": []})
        await save(sections)
        await ctx.send(embed=ui.ok(
            f"Added **{role.name}** as section **#{len(sections)}**. "
            f"Members with that role are listed automatically." + saved_note(),
            "Section added"))
        return

    if action in ("desc", "description"):
        idx = _section_index(ctx.guild, sections, target)
        if idx is None:
            await ctx.send(embed=ui.err(
                f"Pick a section by role or number (`{PREFIX}directory list`)."))
            return
        sections[idx]["description"] = rest
        await save(sections)
        await ctx.send(embed=ui.ok("Section description updated." + saved_note(),
                                   "Section saved"))
        return

    if action in ("members", "member"):
        idx = _section_index(ctx.guild, sections, target)
        if idx is None:
            await ctx.send(embed=ui.err(
                f"Pick a section by role or number (`{PREFIX}directory list`)."))
            return
        if rest.lower() in ("", "auto", "role", "clear", "none"):
            sections[idx]["member_ids"] = []
            await save(sections)
            await ctx.send(embed=ui.ok(
                "Back to automatic — everyone with the role is listed." + saved_note(),
                "Members reset"))
            return
        ids = [int(x) for x in re.findall(r"<@!?(\d+)>", rest)]
        if not ids:
            await ctx.send(embed=ui.err(
                f"Mention the members you want (or `auto`): "
                f"`{PREFIX}directory members {target} @user1 @user2`."))
            return
        valid = [uid for uid in ids if ctx.guild.get_member(uid) is not None]
        sections[idx]["member_ids"] = valid
        await save(sections)
        await ctx.send(embed=ui.ok(
            f"Showing **{len(valid)}** hand-picked member(s) in that section."
            + saved_note(), "Members saved"))
        return

    if action in ("remove", "delete", "del"):
        idx = _section_index(ctx.guild, sections, target)
        if idx is None:
            await ctx.send(embed=ui.err(
                f"Pick a section by role or number (`{PREFIX}directory list`)."))
            return
        removed = sections.pop(idx)
        role = ctx.guild.get_role(removed.get("role_id") or 0)
        await save(sections)
        await ctx.send(embed=ui.ok(
            f"Removed the **{role.name if role else 'section'}** section."
            + saved_note(), "Section removed"))
        return

    if action in ("move", "reorder", "order"):
        idx = _section_index(ctx.guild, sections, target)
        if idx is None:
            await ctx.send(embed=ui.err(
                f"Pick a section by role or number (`{PREFIX}directory list`)."))
            return
        direction = rest.lower()
        if direction.isdigit():
            new = max(0, min(len(sections) - 1, int(direction) - 1))
        elif direction in ("up", "down"):
            new = idx - 1 if direction == "up" else idx + 1
        else:
            await ctx.send(embed=ui.err(
                f"Use `{PREFIX}directory move {target} up|down` or a position number."))
            return
        if not 0 <= new < len(sections):
            await ctx.send(embed=ui.err("That section is already at the edge."))
            return
        sec = sections.pop(idx)
        sections.insert(new, sec)
        await save(sections)
        await ctx.send(embed=ui.ok(f"Moved it to position **#{new + 1}**." + saved_note(),
                                   "Section reordered"))
        return

    if action in ("list", "sections"):
        if not sections:
            await ctx.send(embed=ui.info(
                f"No sections yet. Add one with `{PREFIX}directory add @Role <description>`.",
                "Staff directory"))
            return
        lines = []
        for i, sec in enumerate(sections, start=1):
            role = ctx.guild.get_role(sec.get("role_id") or 0)
            manual = sec.get("member_ids") or []
            count = len(manual) if manual else (len([m for m in role.members if not m.bot])
                                                if role else 0)
            name = role.mention if role else "**missing role**"
            desc = (sec.get("description") or "").strip().replace("\n", " ")
            lines.append(f"**{i}.** {name} — {count} member(s)"
                         + (f"\n_{desc[:80]}_" if desc else ""))
        await ctx.send(embed=ui.embed("🗂️ Directory sections",
                                      "\n".join(lines)[:4000], "brand",
                                      footer=f"{ui.FOOTER} • {PREFIX}directory"))
        return

    if action == "reset":
        if target.lower() not in ("confirm", "yes", "reset"):
            await ctx.send(embed=ui.warn(
                f"This deletes all sections. Run `{PREFIX}directory reset confirm` to do it.",
                "Are you sure?"))
            return
        await save([])
        await ctx.send(embed=ui.ok("All directory sections removed." + saved_note(),
                                   "Staff directory reset"))
        return

    await ctx.send(embed=ui.info(
        "\n".join([
            f"`{PREFIX}directory post [#channel]` — post the directory",
            f"`{PREFIX}directory refresh` — publish saved changes (or use the 🔄 button)",
            f"`{PREFIX}directory auto on|off` — optional auto-refresh (off by default)",
            f"`{PREFIX}directory add @Role <desc>` — add a section",
            f"`{PREFIX}directory members @Role @a @b` — hand-pick members",
            f"`{PREFIX}directory members @Role auto` — back to the role's members",
            f"`{PREFIX}directory desc @Role <text>` — edit a description",
            f"`{PREFIX}directory move @Role up|down` — reorder",
            f"`{PREFIX}directory remove @Role` — delete a section",
            f"`{PREFIX}directory title <text>` / `intro <text>` / `banner <url>`",
            f"`{PREFIX}directory list` · `show` · `reset confirm`",
        ]),
        "🗂️ Staff directory"))


@bot.command(name="setwelcome")
@owner_or_admin()
async def cmd_setwelcome(ctx: commands.Context, channel: str = "") -> None:
    """Welcome channel. Usage: .setwelcome #channel | .setwelcome off"""
    if channel.strip().lower() in ("off", "none", "clear", ""):
        if not channel:
            cid = get_config(ctx.guild.id).get("welcome_channel_id")
            ch = ctx.guild.get_channel(cid) if cid else None
            await ctx.send(embed=ui.info(f"Welcome channel: {ch.mention if ch else '**not set**'}.\n"
                                         f"Set one with `{PREFIX}setwelcome #channel`.",
                                         "Welcome messages"))
            return
        update_config(ctx.guild.id, welcome_channel_id=None)
        await ctx.send(embed=ui.ok("Welcome messages are off.", "Welcomes disabled"))
        return
    try:
        target = ctx.guild.get_channel(int(channel.strip("<#>")))
    except ValueError:
        target = None
    if target is None:
        await ctx.send(embed=ui.info(f"`{PREFIX}setwelcome #channel` or `{PREFIX}setwelcome off`",
                                     "Welcomes"))
        return
    update_config(ctx.guild.id, welcome_channel_id=target.id)
    await ctx.send(embed=ui.ok(f"New members will be welcomed in {target.mention}.",
                               "Welcomes enabled"))


@bot.command(name="setgoodbye")
@owner_or_admin()
async def cmd_setgoodbye(ctx: commands.Context, channel: str = "") -> None:
    """Goodbye channel. Usage: .setgoodbye #channel | .setgoodbye off"""
    if channel.strip().lower() in ("off", "none", "clear", ""):
        if not channel:
            cid = get_config(ctx.guild.id).get("goodbye_channel_id")
            ch = ctx.guild.get_channel(cid) if cid else None
            await ctx.send(embed=ui.info(f"Goodbye channel: {ch.mention if ch else '**not set**'}.\n"
                                         f"Set one with `{PREFIX}setgoodbye #channel`.",
                                         "Goodbye messages"))
            return
        update_config(ctx.guild.id, goodbye_channel_id=None)
        await ctx.send(embed=ui.ok("Goodbye messages are off.", "Goodbyes disabled"))
        return
    try:
        target = ctx.guild.get_channel(int(channel.strip("<#>")))
    except ValueError:
        target = None
    if target is None:
        await ctx.send(embed=ui.info(f"`{PREFIX}setgoodbye #channel` or `{PREFIX}setgoodbye off`",
                                     "Goodbyes"))
        return
    update_config(ctx.guild.id, goodbye_channel_id=target.id)
    await ctx.send(embed=ui.ok(f"Farewells will be posted in {target.mention}.",
                               "Goodbyes enabled"))


@bot.command(name="linkchannel")
@owner_or_admin()
async def cmd_linkchannel(ctx: commands.Context, channel: str = "") -> None:
    """Toggle a link-safe channel. Usage: .linkchannel [#channel] (blank = list)"""
    cfg = get_config(ctx.guild.id)
    ids = list(cfg.get("link_allowed_channels", []) or [])
    if not channel:
        names = [f"<#{i}>" for i in ids] or ["none — links are filtered everywhere"]
        await ctx.send(embed=ui.embed("🔗 Link-safe channels", ", ".join(names), "info",
                                      footer=f"{ui.FOOTER} • `{PREFIX}linkchannel #channel` to toggle"))
        return
    try:
        target = ctx.guild.get_channel(int(channel.strip("<#>")))
    except ValueError:
        target = None
    if target is None or not isinstance(target, discord.TextChannel):
        await ctx.send(embed=ui.info(f"`{PREFIX}linkchannel #channel` — or run it with no "
                                     "argument to list the current channels.",
                                     "Link-safe channels"))
        return
    if target.id in ids:
        ids.remove(target.id)
        em = ui.ok(f"{target.mention} filters links again.", "Link safety on")
    else:
        ids.append(target.id)
        em = ui.ok(f"{target.mention} is now link-safe (invites + links allowed).",
                   "Link safety off")
    update_config(ctx.guild.id, link_allowed_channels=ids)
    await ctx.send(embed=em)


@bot.command(name="setlog")
@owner_or_admin()
async def cmd_setlog(ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
    target = channel or ctx.channel
    update_config(ctx.guild.id, log_channel_id=target.id)
    await ctx.send(embed=ui.ok(f"Raid and security logs will go to {target.mention}.",
                               "Log channel set"))


@bot.command(name="setchat")
@owner_or_admin()
async def cmd_setchat(ctx: commands.Context, channel: str = "") -> None:
    """Lock bot chat to one channel. Usage: .setchat #channel | .setchat off | .setchat"""
    channel = channel.strip().lower()
    if not channel:
        cfg = get_config(ctx.guild.id)
        cid = cfg.get("chat_channel_id")
        ch = ctx.guild.get_channel(cid) if cid else None
        await ctx.send(embed=ui.info(f"Chat channel: {ch.mention if ch else '**anywhere**'}.\n"
                                     f"Lock it down with `{PREFIX}setchat #channel` or "
                                     f"`{PREFIX}setchat off`.", "Chatbot"))
        return
    if channel in ("off", "none", "clear", "anywhere"):
        update_config(ctx.guild.id, chat_channel_id=None)
        await ctx.send(embed=ui.ok("The bot will chat anywhere again.", "Chatbot"))
        return
    try:
        cid = int(channel.strip("<#>"))
    except ValueError:
        await ctx.send(embed=ui.info(f"`{PREFIX}setchat #channel` or `{PREFIX}setchat off`",
                                     "Chatbot"))
        return
    target = ctx.guild.get_channel(cid)
    if target is None:
        await ctx.send(embed=ui.err("I can't see that channel — check the ID or my permissions."))
        return
    update_config(ctx.guild.id, chat_channel_id=target.id)
    await ctx.send(embed=ui.ok(f"The bot will only chat in {target.mention}.", "Chatbot locked"))


ABUSE_COOLDOWN_S = 300  # one abuse ping per 5 min per server
abuse_cd: dict[int, float] = {}


@bot.command(name="abuse")
async def cmd_abuse(ctx: commands.Context, *, reason: str = "") -> None:
    """Post an abuse alert (no pings). Usage: .abuse [what's happening in game]"""
    if ctx.guild is None:
        return
    cfg = get_config(ctx.guild.id)
    now = time.time()
    last = abuse_cd.get(ctx.guild.id, 0)
    if now - last < ABUSE_COOLDOWN_S:
        wait = int(ABUSE_COOLDOWN_S - (now - last))
        await ctx.send(embed=ui.warn(f"Already reported — try again in **{wait}s**. "
                                     "Mods have been notified.", "Cooldown"))
        return
    abuse_cd[ctx.guild.id] = now
    clean = sanitize_mentions(reason.strip()[:300])
    desc = f"Reported by {ctx.author.mention} in {ctx.channel.mention}"
    if clean:
        desc += f"\n> {clean}"
    notify = ctx.guild.get_role(cfg.get("abuse_role_id") or 0)
    if notify is not None:
        desc += f"\nNotify: {sanitize_mentions(notify.name)}"
    em = E("🚨 ADMIN ABUSE — get in game NOW", desc, kind="raid")
    target = ctx.guild.get_channel(cfg.get("abuse_channel_id") or 0) or ctx.channel
    try:
        await target.send(embed=em, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())
        return
    if target.id != ctx.channel.id:
        await ctx.send(embed=ui.ok("Report sent — help is on the way.", "🚨 Abuse reported"))


@bot.command(name="setabuserole")
@owner_or_admin()
async def cmd_setabuserole(ctx: commands.Context, role: discord.Role | None = None) -> None:
    """Set the role .abuse pings. Usage: .setabuserole @role"""
    if role is None:
        cur = ctx.guild.get_role(get_config(ctx.guild.id).get("abuse_role_id") or 0)
        await ctx.send(embed=ui.info(f"Abuse role: {cur.mention if cur else '**not set**'}.\n"
                                     f"Set one with `{PREFIX}setabuserole @role`.",
                                     "Abuse alerts"))
        return
    update_config(ctx.guild.id, abuse_role_id=role.id)
    await ctx.send(embed=ui.ok(f"`.abuse` will now ping {role.mention}.", "Abuse alerts"))


@bot.command(name="setabusechannel")
@owner_or_admin()
async def cmd_setabusechannel(ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
    """Set where .abuse pings go. Usage: .setabusechannel #channel"""
    if channel is None:
        cur = ctx.guild.get_channel(get_config(ctx.guild.id).get("abuse_channel_id") or 0)
        await ctx.send(embed=ui.info(f"Abuse channel: "
                                     f"{cur.mention if cur else 'wherever `.abuse` is used'}.\n"
                                     f"Set one with `{PREFIX}setabusechannel #channel`.",
                                     "Abuse alerts"))
        return
    update_config(ctx.guild.id, abuse_channel_id=channel.id)
    await ctx.send(embed=ui.ok(f"Abuse pings will go to {channel.mention}.", "Abuse alerts"))


@bot.command(name="vcjoin")
@whitelist_only()
async def cmd_vcjoin(ctx: commands.Context, channel: str = "") -> None:
    """Bot joins a VC and sits in it. Usage: .vcjoin [#voice] (staff/whitelist only)."""
    target = None
    if channel:
        try:
            c = ctx.guild.get_channel(int(channel.strip("<#>")))
            if isinstance(c, discord.VoiceChannel):
                target = c
        except ValueError:
            pass
    elif ctx.author.voice and ctx.author.voice.channel:
        target = ctx.author.voice.channel
    if target is None:
        await ctx.send(embed=ui.info(f"Sit in a voice channel first, or give me one: "
                                     f"`{PREFIX}vcjoin #voice`.", "Voice"))
        return
    try:
        vc = ctx.guild.voice_client
        if vc and vc.channel and vc.channel.id == target.id:
            await ctx.send(embed=ui.info(f"I'm already in {target.mention}.", "Voice"))
            return
        if vc:
            await vc.move_to(target)
        else:
            await target.connect()
        update_config(ctx.guild.id, mod_vc_channel_id=target.id)
        await ctx.send(embed=ui.ok(f"Joined {target.mention} — moderating that VC. "
                                   f"`{PREFIX}vcleave` to send me away.", "🎧 Voice"))
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"I can't join (need Connect permission): {exc}"))


# Voice/TTS lives in voice_tts.py: text -> MP3 -> 48 kHz PCM -> Discord.
VOICES = voice_tts.VOICES


async def speak_text(guild: discord.Guild, text: str) -> str:
    """Speak into the guild's current VC using the configured voice."""
    cfg = get_config(guild.id)
    return await voice_tts.speak(
        guild,
        text,
        voice=cfg.get("tts_voice", "aria"),
        stored_id=cfg.get("mod_vc_channel_id"),
        rate=int(cfg.get("tts_rate", 0)),
        pitch=int(cfg.get("tts_pitch", 0)),
        gain=int(cfg.get("tts_gain", 100)),
    )


def _voice_tag(name: str) -> str:
    m = voice_tts.meta(name)
    icon = "♀" if m.get("gender") == "female" else "♂"
    extra = "♡" if name in voice_tts.VOICE_PRESETS else ""
    return f"`{name}`{icon}{extra}"


@bot.command(name="voice")
@trusted_only()
async def cmd_voice(ctx: commands.Context, *, args: str = "") -> None:
    """Pick or preview a TTS voice. Usage: .voice | .voice <name> | .voice test <name>."""
    parts = args.lower().split()
    cfg = get_config(ctx.guild.id)
    cur = cfg.get("tts_voice", "aria")

    if not parts or parts[0] in ("list", "voices"):
        m = voice_tts.meta(cur)
        alias = m.get("alias")
        current = (f"**Current:** `{cur}` → `{m['neural']}` "
                   f"({m['gender']}, {m['accent']})")
        if alias:
            current += f"\n*`{cur}` is a legacy name; it now uses `{alias}`.*"
        status = voice_tts.status(ctx.guild)
        provider = status["last_provider"] or "not used yet"
        base_rate = int(cfg.get("tts_rate", 0))
        base_pitch = int(cfg.get("tts_pitch", 0))
        eff_rate, eff_pitch = voice_tts.effective_tone(cur, base_rate, base_pitch)
        tone_line = (f"**Speed:** `{base_rate:+d}%` · "
                     f"**Pitch:** `{base_pitch:+d}Hz` · "
                     f"**Volume:** `{int(cfg.get('tts_gain', 100))}%`")
        if (eff_rate, eff_pitch) != (base_rate, base_pitch):
            tone_line += (f" → `{eff_rate:+d}%` / `{eff_pitch:+d}Hz` "
                          f"(soft preset)")
        desc = (f"{current}\n"
                f"**Last provider:** `{provider}`\n"
                f"{tone_line}\n"
                f"**Soft ASMR:** `{PREFIX}voice mommy` — Ava, slower, lower, close-mic ♡\n\n"
                f"**Set:** `{PREFIX}voice <name>`\n"
                f"**Preview only:** `{PREFIX}voice test <name>`\n"
                f"**Tune:** `{PREFIX}voicespeed <±%>` · `{PREFIX}voicepitch <±Hz>` · "
                f"`{PREFIX}voicevolume <0-100>`")
        em = ui.embed("🎙️ TTS voice", desc, "info")
        female = [n for n, mm in voice_tts.VOICE_META.items()
                  if mm.get("gender") == "female" and n not in voice_tts.LEGACY]
        male = [n for n, mm in voice_tts.VOICE_META.items()
                if mm.get("gender") == "male" and n not in voice_tts.LEGACY]
        em.add_field(name="Female voices",
                     value=" ".join(_voice_tag(n) for n in sorted(female)),
                     inline=False)
        em.add_field(name="Male voices",
                     value=" ".join(_voice_tag(n) for n in sorted(male)),
                     inline=False)
        await ctx.send(embed=em)
        return

    preview = parts[0] in ("test", "preview")
    if preview:
        if len(parts) < 2:
            name = cur
        else:
            name = parts[1]
    else:
        name = parts[0]

    if name not in voice_tts.VOICES:
        await ctx.send(embed=ui.err(
            f"Unknown voice `{name}`. Run `{PREFIX}voice` to see the list.",
            "TTS voice"))
        return

    m = voice_tts.meta(name)
    spoken_name = m.get("alias", name).title()
    if name == "mommy":
        sample = ("Hey sweetie, you're doing so well. Come here, let me take "
                  "care of you. Everything is okay, I've got you.")
    else:
        sample = f"Hi, I'm {spoken_name}. This is how I sound."
    author_ch = (ctx.author.voice.channel
                 if getattr(ctx.author, "voice", None) and ctx.author.voice.channel else None)
    status = await voice_tts.speak(
        ctx.guild,
        sample,
        voice=name,
        preferred=author_ch,
        stored_id=cfg.get("mod_vc_channel_id"),
        rate=int(cfg.get("tts_rate", 0)),
        pitch=int(cfg.get("tts_pitch", 0)),
        gain=int(cfg.get("tts_gain", 100)),
    )

    if preview:
        if status == "speaking":
            await ctx.send(embed=ui.ok(
                f"Previewing **{voice_tts.display_name(name)}** "
                f"(`{m['neural']}`, {m['gender']}, {m['accent']}). Nothing saved.",
                "Voice preview"))
        else:
            await ctx.send(embed=ui.warn(f"Preview failed: {status}", "TTS voice"))
        return

    update_config(ctx.guild.id, tts_voice=name)
    if author_ch is not None:
        update_config(ctx.guild.id, mod_vc_channel_id=author_ch.id)
    if status == "speaking":
        note = "Speaking the preview now."
    elif status.startswith("not in voice"):
        note = f"Join a voice channel to hear it, or run `{PREFIX}voice test {name}`."
    else:
        note = (f"⚠️ Preview failed: {status}\n"
                f"The voice is saved; try `{PREFIX}voice test {name}` in a VC.")
    await ctx.send(embed=ui.ok(
        f"Voice set to **{voice_tts.display_name(name)}** "
        f"(`{m['neural']}`, {m['gender']}, {m['accent']}).\n{note}",
        "Voice updated"))


@bot.command(name="voicespeed")
@trusted_only()
async def cmd_voicespeed(ctx: commands.Context, value: str = "") -> None:
    """TTS speed. Usage: .voicespeed <-50..100> (staff/whitelist only)."""
    cur = int(get_config(ctx.guild.id).get("tts_rate", 0))
    if not value:
        await ctx.send(embed=ui.info(
            f"TTS speed is **{cur:+d}%**.\n"
            f"Set it with `{PREFIX}voicespeed <value>` (range -50 to 100).\n"
            f"Presets: `slow`, `normal`, `fast`.",
            "TTS speed"))
        return
    presets = {"slow": -20, "normal": 0, "default": 0, "fast": 25}
    if value.strip().lower() in presets:
        speed = presets[value.strip().lower()]
    else:
        try:
            speed = int(value.strip().rstrip("%"))
        except ValueError:
            await ctx.send(embed=ui.err("Speed must be a whole number or "
                                        "`slow`/`normal`/`fast`."))
            return
    speed = max(-50, min(100, speed))
    update_config(ctx.guild.id, tts_rate=speed)
    await ctx.send(embed=ui.ok(f"TTS speed set to **{speed:+d}%**.", "TTS speed"))


@bot.command(name="voicepitch")
@trusted_only()
async def cmd_voicepitch(ctx: commands.Context, value: str = "") -> None:
    """TTS pitch. Usage: .voicepitch <-50..50> (staff/whitelist only)."""
    cur = int(get_config(ctx.guild.id).get("tts_pitch", 0))
    if not value:
        await ctx.send(embed=ui.info(
            f"TTS pitch is **{cur:+d}Hz**.\n"
            f"Set it with `{PREFIX}voicepitch <value>` (range -50 to 50).\n"
            f"Presets: `low`, `normal`, `high`.",
            "TTS pitch"))
        return
    presets = {"low": -10, "normal": 0, "default": 0, "high": 10}
    if value.strip().lower() in presets:
        pitch = presets[value.strip().lower()]
    else:
        try:
            pitch = int(value.strip().rstrip("hz").rstrip("Hz"))
        except ValueError:
            await ctx.send(embed=ui.err("Pitch must be a whole number or "
                                        "`low`/`normal`/`high`."))
            return
    pitch = max(-50, min(50, pitch))
    update_config(ctx.guild.id, tts_pitch=pitch)
    await ctx.send(embed=ui.ok(f"TTS pitch set to **{pitch:+d}Hz**.", "TTS pitch"))


@bot.command(name="voicevolume")
@trusted_only()
async def cmd_voicevolume(ctx: commands.Context, value: str = "") -> None:
    """TTS volume. Usage: .voicevolume <0..100> (staff/whitelist only)."""
    cur = int(get_config(ctx.guild.id).get("tts_gain", 100))
    if not value:
        await ctx.send(embed=ui.info(
            f"TTS volume is **{cur}%**.\n"
            f"Set it with `{PREFIX}voicevolume <value>` (0 to 100).\n"
            f"Presets: `soft` (70), `whisper` (45), `normal` (100).",
            "TTS volume"))
        return
    presets = {"soft": 70, "quiet": 60, "whisper": 45, "normal": 100, "default": 100}
    if value.strip().lower() in presets:
        gain = presets[value.strip().lower()]
    else:
        try:
            gain = int(value.strip().rstrip("%"))
        except ValueError:
            await ctx.send(embed=ui.err("Volume must be 0-100 or "
                                        "`soft`/`whisper`/`normal`."))
            return
    gain = max(0, min(100, gain))
    update_config(ctx.guild.id, tts_gain=gain)
    await ctx.send(embed=ui.ok(f"TTS volume set to **{gain}%**.", "TTS volume"))


@bot.command(name="voicestop")
@trusted_only()
async def cmd_voicestop(ctx: commands.Context) -> None:
    """Stop speaking and clear waiting speech. Usage: .voicestop (staff/whitelist only)."""
    result = voice_tts.stop(ctx.guild)
    if result == "stopped":
        await ctx.send(embed=ui.ok("Stopped speaking and cancelled queued clips.",
                                   "🔇 Voice"))
    else:
        await ctx.send(embed=ui.info("Nothing was playing.", "🔇 Voice"))


@bot.command(name="ask")
async def cmd_ask(ctx: commands.Context, *, question: str = "") -> None:
    """Ask the AI out loud in VC. Usage: .ask <question> (bot must be in VC)"""
    if not question:
        await ctx.send(embed=ui.info(f"`{PREFIX}ask <question>` — I'll think, then say it out "
                                     "loud in your voice channel.", "Ask out loud"))
        return
    ask_savage = bool(ctx.guild and get_config(ctx.guild.id).get("bot_mood") == "savage")
    ask_low = " " + question.lower() + " "
    if ask_savage and any(p in ask_low for p in SWEAR_REQUESTS):
        answer = random.choice(SAVAGE_SWEAR_FLEX).format(n=ctx.author.display_name)
    elif has_word(ask_low, RAP_PHRASES, RAP_WORDS):
        verses = SAVAGE_RAPS if ask_savage else CLEAN_RAPS
        answer = random.choice(verses).format(n=ctx.author.display_name)
    elif ask_savage and talking_crazy(ask_low):
        answer = random.choice(CRAZY_COMEBACKS).format(n=ctx.author.display_name)
    else:
        grounded = grounded_reply(question)
        if grounded is not None:
            answer = grounded
        else:
            answer = await ai_reply(ctx.channel.id, ctx.author.display_name, question,
                                    ctx.guild.id if ctx.guild else None)
    if (answer and ctx.guild and get_config(ctx.guild.id).get("bot_mood") == "savage"
            and any(p in answer.lower() for p in CLEAN_TALK)):
        answer = random.choice(SAVAGE_SWEAR_LINES)
    if (answer and ctx.guild and get_config(ctx.guild.id).get("bot_mood") == "savage"
            and any(p in answer.lower() for p in PREACHY)):
        answer = random.choice(SAVAGE_COMEBACKS).format(n=ctx.author.display_name)
    if (answer and ctx.guild and get_config(ctx.guild.id).get("bot_mood") == "savage"
            and any(p in answer.lower() for p in NICE_TALK)):
        answer = random.choice(SAVAGE_COMEBACKS).format(n=ctx.author.display_name)
    if not answer or is_refusal(answer):
        base = _fallback_reply(ctx.author.display_name, question)
        low_q = (" " + question.lower() + " ")
        if looks_like_question(question) and not any(t in low_q for t in SELF_TOPICS):
            found = await web_search_answer(question)
            answer = f"looked it up:\n{found}" if found else base
        else:
            answer = base
    if not answer or not answer.strip():
        answer = _fallback_reply(ctx.author.display_name, question)
    answer = ground_ai_answer(answer)
    if is_blocked_topic(answer):
        answer = random.choice(BLOCKED_REPLY)
    answer = mood_wrap(sanitize_mentions(answer),
                       ctx.guild.id if ctx.guild else None)
    await ctx.send(answer[:1900])
    status = await speak_text(ctx.guild, answer[:300])
    if status not in ("speaking", "cancelled"):
        await ctx.send(embed=ui.warn(f"Voice playback: {status}", "🔇 Voice"))


@bot.command(name="speak")
@trusted_only()
async def cmd_speak(ctx: commands.Context, *, text: str = "") -> None:
    """Bot says it out loud in VC. Usage: .speak <text> (staff/whitelist only)."""
    if not text:
        await ctx.send(embed=ui.info(f"`{PREFIX}speak <text>` — join a voice channel first.",
                                     "Speak"))
        return
    if text.strip().lower() in ("stop", "shut up", "shutup", "quiet"):
        voice_tts.stop(ctx.guild)
        await ctx.send(embed=ui.ok("Stopped speaking.", "🔇 Voice"))
        return
    author_ch = (ctx.author.voice.channel
                 if getattr(ctx.author, "voice", None) and ctx.author.voice.channel else None)
    cfg = get_config(ctx.guild.id)
    try:
        status = await voice_tts.speak(
            ctx.guild, text,
            voice=cfg.get("tts_voice", "aria"),
            preferred=author_ch,
            stored_id=cfg.get("mod_vc_channel_id"),
            rate=int(cfg.get("tts_rate", 0)),
            pitch=int(cfg.get("tts_pitch", 0)),
            gain=int(cfg.get("tts_gain", 100)),
        )
    except Exception as exc:
        status = f"voice failed: {type(exc).__name__}: {exc}"[:200]
    if status == "speaking":
        if author_ch is not None:
            update_config(ctx.guild.id, mod_vc_channel_id=author_ch.id)
        return
    if status == "cancelled":
        return
    await ctx.send(embed=ui.warn(f"Voice playback: {status}", "🔇 Voice"))


@bot.command(name="voiceauto")
@trusted_only()
async def cmd_voiceauto(ctx: commands.Context, state: str = "") -> None:
    """Speak ping replies aloud when in VC. Usage: .voiceauto <on|off> (staff/whitelist only)."""
    state = state.lower().strip()
    if state in ("on", "off"):
        update_config(ctx.guild.id, voice_auto=(state == "on"))
        await ctx.send(embed=ui.ok(f"Voice replies are now **{state.upper()}**.",
                                   "🔊 Voice replies"))
    else:
        cur = get_config(ctx.guild.id).get("voice_auto", False)
        await ctx.send(embed=ui.info(f"Voice replies: **{'ON' if cur else 'OFF'}**.\n"
                                     f"Toggle with `{PREFIX}voiceauto on|off`.",
                                     "🔊 Voice replies"))


@bot.command(name="vcleave")
@whitelist_only()
async def cmd_vcleave(ctx: commands.Context) -> None:
    vc = ctx.guild.voice_client if ctx.guild else None
    if not vc:
        await ctx.send(embed=ui.info("I'm not in a voice channel.", "Voice"))
        return
    try:
        await vc.disconnect()
    except (discord.Forbidden, discord.HTTPException):
        pass
    update_config(ctx.guild.id, mod_vc_channel_id=None)
    await ctx.send(embed=ui.ok("Left the voice channel.", "👋 Voice"))


@bot.command(name="voicediag")
@trusted_only()
async def cmd_voicediag(ctx: commands.Context, run: str = "") -> None:
    """Voice/TTS diagnosis. Usage: .voicediag | .voicediag test | .voicediag tone (staff only)."""
    action = run.strip().lower()
    cfg = get_config(ctx.guild.id)
    info = voice_tts.status(ctx.guild)
    vc = info["vc"]
    channel = info["channel"]
    author_ch = (ctx.author.voice.channel
                 if getattr(ctx.author, "voice", None) and ctx.author.voice.channel else None)

    if info["dave_proto"] == 0:
        dave_line = f"not in use (protocol v0 — normal) · davey `{info['davey']}`"
    elif info["dave_session"] and info["can_encrypt"]:
        dave_line = f"active (protocol v{info['dave_proto']}) · davey `{info['davey']}`"
    else:
        dave_line = (f"❌ protocol v{info['dave_proto']} · session "
                     f"{'present' if info['dave_session'] else 'NOT established'} · "
                     f"status `{info['dave_status']}` epoch `{info['dave_epoch']}` · "
                     f"davey `{info['davey']}`\n"
                     f"*(audio is unencrypted, so Discord discards it)*")

    cur_voice = cfg.get("tts_voice", "aria")
    vm = voice_tts.meta(cur_voice)
    voice_line = (f"`{voice_tts.display_name(cur_voice)}` → "
                  f"`{vm['neural']}` ({vm['gender']}, {vm['accent']})")
    eff_rate, eff_pitch = voice_tts.effective_tone(
        cur_voice, int(cfg.get("tts_rate", 0)), int(cfg.get("tts_pitch", 0)))
    lines = [
        f"**In voice:** {('yes — ' + channel.mention) if channel else 'no'}",
        f"**Voice:** {voice_line}",
        f"**Tone:** `{eff_rate:+d}%` / `{eff_pitch:+d}Hz` · "
        f"**Volume:** `{int(cfg.get('tts_gain', 100))}%`",
        f"**Last provider:** `{info['last_provider'] or 'not used yet'}`",
        f"**Connected / playing:** "
        f"{'yes' if info['connected'] else 'no'} / {'yes' if info['playing'] else 'no'}",
        f"**Server mute / deafen:** "
        f"{'MUTED ⚠️' if info['server_mute'] else 'ok'} / "
        f"{'DEAFENED ⚠️' if info['server_deaf'] else 'ok'}",
        f"**Self mute / deafen:** "
        f"{'muted' if info['self_mute'] else 'ok'} / "
        f"{'deafened' if info['self_deaf'] else 'ok'}",
        f"**DAVE encryption:** {dave_line}",
        f"**ffmpeg:** `{info['ffmpeg'] or 'MISSING'}`",
        f"**edge-tts:** `{info['edge']}`",
        f"**Last attempt:** {info['last_result']}",
    ]
    if author_ch and channel and author_ch.id != channel.id:
        lines.append(f"⚠️ **You're in {author_ch.mention}, I'm in {channel.mention} — "
                     f"`{PREFIX}speak` will move me to you.**")
    elif channel:
        lines.append(f"**Members in my VC:** {len(channel.members)}")
    if info["edge_blocked"]:
        lines.append("ℹ️ Edge is cooling down. Female voices may use Google; "
                     "male voices will fail rather than switch to a female voice.")

    em = ui.embed("🎙️ Voice diagnostics", "\n".join(lines), "info",
                  footer=f"{ui.FOOTER} • voice")

    if action in ("test", "check"):
        voice_tts.reset_edge_backoff()
        results = await voice_tts.probe(cfg.get("tts_voice", "aria"))
        em.add_field(name="Provider test (generate + decode)",
                     value="\n".join(results), inline=False)

    if action in ("tone", "beep", "play"):
        status = await voice_tts.play_tone(
            ctx.guild,
            preferred=author_ch,
            stored_id=cfg.get("mod_vc_channel_id"),
        )
        if status == "speaking":
            if author_ch is not None:
                update_config(ctx.guild.id, mod_vc_channel_id=author_ch.id)
            now_vc = ctx.guild.voice_client
            where = (now_vc.channel.mention if now_vc and now_vc.channel else "your VC")
            em.add_field(
                name="Tone test",
                value=(f"Played a 1.5s beep in {where}.\n"
                       "**Heard it?** Voice output works — TTS is fine too.\n"
                       "**Heard nothing?** Check server mute above and your "
                       "per-user volume (right-click me in the VC)."),
                inline=False)
        else:
            em.add_field(name="Tone test", value=f"❌ {status}", inline=False)

    await ctx.send(embed=em)


@bot.command(name="setlobby")
@trusted_only()
async def cmd_setlobby(ctx: commands.Context, channel: str = "") -> None:
    """Join-to-create voice setup. Usage: .setlobby #voice | .setlobby off | .setlobby (staff/whitelist only)."""
    channel = channel.strip().lower()
    if not channel:
        cfg = get_config(ctx.guild.id)
        cid = cfg.get("lobby_channel_id")
        ch = ctx.guild.get_channel(cid) if cid else None
        await ctx.send(embed=ui.info(f"Lobby VC: {ch.mention if ch else '**not set**'}.\n"
                                     f"Members join it and I spin up a personal VC. "
                                     f"Set one with `{PREFIX}setlobby #voice`.",
                                     "Join-to-create"))
        return
    if channel in ("off", "none", "clear"):
        update_config(ctx.guild.id, lobby_channel_id=None)
        await ctx.send(embed=ui.ok("The join-to-create lobby is off.", "Lobby system"))
        return
    try:
        cid = int(channel.strip("<#>"))
    except ValueError:
        await ctx.send(embed=ui.info(f"`{PREFIX}setlobby #voice-channel` — must be a "
                                     "**voice** channel.", "Join-to-create"))
        return
    target = ctx.guild.get_channel(cid)
    if not isinstance(target, discord.VoiceChannel):
        await ctx.send(embed=ui.err("That's not a voice channel — create one first "
                                    "(e.g. `＋ Create`)."))
        return
    update_config(ctx.guild.id, lobby_channel_id=target.id)
    await ctx.send(embed=ui.ok(f"Members who join {target.mention} get a personal VC, "
                               "deleted when empty.", "Lobby enabled"))


@bot.command(name="whitelist")
@admin_only()
async def cmd_whitelist(ctx: commands.Context, action: str = "", target: str = "") -> None:
    cfg = get_config(ctx.guild.id)
    action = action.lower()
    if action == "list":
        await ctx.send(embed=ui.embed(
            "✅ Whitelist",
            f"**Users:** {cfg['whitelisted_user_ids'] or '—'}\n"
            f"**Roles:** {cfg['whitelisted_role_ids'] or '—'}",
            "info", footer=f"{ui.FOOTER} • trusted members bypass automod"))
        return
    # accept user or role mention/ID: <@123>, <@&123>, raw ID
    raw = target.strip("<>@#!&")
    try:
        tid = int(raw)
    except ValueError:
        await ctx.send(embed=ui.info(f"`{PREFIX}whitelist add|remove <@user|@role|ID>` · "
                                     f"`{PREFIX}whitelist list`", "Whitelist"))
        return
    role = ctx.guild.get_role(tid) if ctx.guild else None
    if role is not None:
        roles = list(cfg.get("whitelisted_role_ids", []))
        if action == "add" and tid not in roles:
            roles.append(tid)
        elif action == "remove" and tid in roles:
            roles.remove(tid)
        else:
            await ctx.send(embed=ui.info(f"`{PREFIX}whitelist add|remove <@role>`", "Whitelist"))
            return
        update_config(ctx.guild.id, whitelisted_role_ids=roles)
        await ctx.send(embed=ui.ok(f"Whitelist role {'added' if action == 'add' else 'removed'}: "
                                   f"**{role.name}**.", "Whitelist updated"))
        return
    users = list(cfg["whitelisted_user_ids"])
    if action == "add" and tid not in users:
        users.append(tid)
    elif action == "remove" and tid in users:
        users.remove(tid)
    else:
        await ctx.send(embed=ui.info(f"`{PREFIX}whitelist add|remove <@user|@role|ID>`",
                                     "Whitelist"))
        return
    update_config(ctx.guild.id, whitelisted_user_ids=users)
    await ctx.send(embed=ui.ok(f"Whitelist {'added' if action == 'add' else 'removed'}: `{tid}`.",
                               "Whitelist updated"))


# ---------- no-ping protection ----------
@bot.command(name="nopings")
@trusted_only()
async def cmd_nopings(ctx: commands.Context, action: str = "", target: str = "", word: str = "") -> None:
    """Manage users who can't be pinged. Usage:
    .nopings add @user [triggerword]   - protect a user (optionally only warn when `word` is said)
    .nopings remove @user              - unprotect
    .nopings list                      - show protected users
    .nopings word @user <word|clear>   - set/clear the trigger word
    .nopings timeout <minutes>         - set timeout length on 3rd strike
    """
    cfg = get_config(ctx.guild.id)
    action = action.lower()
    if action == "list":
        nopings = cfg.get("nopings") or {}
        if not nopings:
            await ctx.send(embed=ui.info("No protected users.", "No-ping"))
            return
        lines = []
        for uid, trigger in nopings.items():
            member = ctx.guild.get_member(int(uid))
            name = member.display_name if member else uid
            t = f" (trigger: '{trigger}')" if trigger else " (any ping)"
            lines.append(f"• {name} (`{uid}`){t}")
        await ctx.send(embed=ui.embed(
            "🛡️ No-ping list",
            "\n".join(lines) + f"\n\nTimeout on 3rd strike: {cfg.get('timeout_duration_minutes', 10)} min",
            "info", footer=f"{ui.FOOTER} • protected members"))
        return
    if action == "timeout":
        try:
            mins = int(target)
        except (ValueError, TypeError):
            await ctx.send(embed=ui.info(f"`{PREFIX}nopings timeout <minutes>`", "No-ping"))
            return
        mins = max(1, min(1440, mins))
        update_config(ctx.guild.id, timeout_duration_minutes=mins)
        await ctx.send(embed=ui.ok(f"No-ping timeout set to **{mins} min**.", "No-ping"))
        return
    if action == "word":
        raw = target.strip("<>@#!&")
        try:
            tid = int(raw)
        except ValueError:
            await ctx.send(embed=ui.info(f"`{PREFIX}nopings word @user <word|clear>`", "No-ping"))
            return
        nopings = dict(cfg.get("nopings") or {})
        if str(tid) not in nopings:
            await ctx.send(embed=ui.err(f"`{tid}` is not on the no-ping list. Add them first."))
            return
        if word.lower() == "clear":
            nopings[str(tid)] = None
        else:
            nopings[str(tid)] = word.strip() or None
        update_config(ctx.guild.id, nopings=nopings)
        new = nopings[str(tid)]
        await ctx.send(embed=ui.ok(
            f"Trigger word for `{tid}` set to **{new}**." if new else
            f"Trigger word cleared for `{tid}` (warns on any ping).", "No-ping"))
        return
    # add / remove
    raw = target.strip("<>@#!&")
    try:
        tid = int(raw)
    except ValueError:
        await ctx.send(embed=ui.info(
            f"`{PREFIX}nopings add|remove @user [triggerword]` · "
            f"`{PREFIX}nopings list` · `{PREFIX}nopings word @user <word|clear>` · "
            f"`{PREFIX}nopings timeout <minutes>`", "No-ping"))
        return
    member = ctx.guild.get_member(tid) if ctx.guild else None
    nopings = dict(cfg.get("nopings") or {})
    if action == "add":
        if str(tid) in nopings:
            await ctx.send(embed=ui.info(f"`{tid}` is already protected.", "No-ping"))
            return
        nopings[str(tid)] = (word.strip() or None)
        update_config(ctx.guild.id, nopings=nopings)
        t = f" (trigger: '{word}')" if word.strip() else " (any ping)"
        await ctx.send(embed=ui.ok(
            f"Protected **{member.display_name if member else tid}**{t}.", "No-ping"))
        return
    if action == "remove":
        if str(tid) not in nopings:
            await ctx.send(embed=ui.info(f"`{tid}` isn't on the no-ping list.", "No-ping"))
            return
        del nopings[str(tid)]
        update_config(ctx.guild.id, nopings=nopings)
        await ctx.send(embed=ui.ok(
            f"Unprotected **{member.display_name if member else tid}**.", "No-ping"))
        return
    await ctx.send(embed=ui.info(
        f"`{PREFIX}nopings add|remove @user [triggerword]` · "
        f"`{PREFIX}nopings list` · `{PREFIX}nopings word @user <word|clear>` · "
        f"`{PREFIX}nopings timeout <minutes>`", "No-ping"))


# ---------- verify gate (dyno-style) ----------

def verify_prompt_embed(guild_name: str) -> discord.Embed:
    em = ui.embed("🔐  Verify to Enter", kind="brand",
                  footer=f"{ui.FOOTER} • verification")
    em.description = (f"**New here?** Click the button below to unlock **{guild_name}**.\n"
                      "Trouble with the button? Type `.verify`.")
    return em


class VerifyView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify me", emoji="✅", style=discord.ButtonStyle.success,
                       custom_id="wigglesworth_verify")
    async def verify_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cfg = get_config(interaction.guild.id)
        role = interaction.guild.get_role(cfg.get("verified_role_id") or 0)
        if role is None:
            await interaction.response.send_message(
                embed=ui.err("Verification isn't set up on this server — tell an admin.",
                             "Not configured"),
                ephemeral=True)
            return
        if role in interaction.user.roles:
            await interaction.response.send_message(
                embed=ui.info("You're already verified — welcome!"),
                ephemeral=True)
            return
        try:
            await interaction.user.add_roles(role, reason="Self-verify button")
            em = ui.ok(f"Welcome to **{interaction.guild.name}**! You now have full access.",
                       "Verified!")
            await interaction.response.send_message(embed=em, ephemeral=True)
            await send_log(interaction.guild, "", event="verify", embed=ui.embed(
                "✅ Member verified",
                f"**{interaction.user.display_name}** (`{interaction.user.id}`)",
                "success", footer=f"{ui.FOOTER} • verification"))
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message(
                embed=ui.err("I can't assign the Verified role — my role must sit above it. "
                             "Tell an admin.", "Missing permission"),
                ephemeral=True)


async def verify_lockdown(guild: discord.Guild, verify_channel_id: int) -> tuple[int, int]:
    """Hide every channel from @everyone except verify. Returns (locked, skipped)."""
    everyone = guild.default_role
    locked, skipped = 0, 0
    for ch in list(guild.text_channels) + list(guild.voice_channels) + list(guild.categories):
        try:
            if ch.id == verify_channel_id:
                await ch.set_permissions(everyone, view_channel=True, read_messages=True,
                                         send_messages=True, reason="Verify gate: entry channel")
                continue
            ow = ch.overwrites_for(everyone)
            if ow.view_channel is False:
                skipped += 1
                continue
            await ch.set_permissions(everyone, view_channel=False, reason="Verify gate setup")
            locked += 1
        except (discord.Forbidden, discord.HTTPException):
            skipped += 1
    return locked, skipped


@bot.command(name="verifysetup")
@owner_or_admin()
async def cmd_verifysetup(ctx: commands.Context, *args: str) -> None:
    """Gate setup. Usage: .verifysetup [@role] [#channel] — omits are created."""
    guild = ctx.guild
    vrole: discord.Role | None = None
    vchan: discord.TextChannel | None = None
    for a in args:
        try:
            rid = int(a.strip("<>@#!&"))
        except ValueError:
            continue
        r = guild.get_role(rid)
        if r and vrole is None:
            vrole = r
            continue
        c = guild.get_channel(rid)
        if isinstance(c, discord.TextChannel) and vchan is None:
            vchan = c
    if vrole is None:
        try:
            vrole = await guild.create_role(name="Verified", reason="Verify gate setup")
        except (discord.Forbidden, discord.HTTPException) as exc:
            await ctx.send(embed=ui.err(f"I couldn't create the role (need **Manage Roles**): "
                                        f"{exc}"))
            return
    if vchan is None:
        try:
            vchan = await guild.create_text_channel("verify", reason="Verify gate setup",
                                                    topic="Click ✅ Verify me below to unlock the server!")
        except (discord.Forbidden, discord.HTTPException) as exc:
            await ctx.send(embed=ui.err(f"I couldn't create the channel (need **Manage Channels**): "
                                        f"{exc}"))
            return
    locked, skipped = await verify_lockdown(guild, vchan.id)
    # Verified role sees everything @everyone lost
    for ch in list(guild.text_channels) + list(guild.voice_channels):
        try:
            await ch.set_permissions(vrole, view_channel=True, reason="Verify gate setup")
        except (discord.Forbidden, discord.HTTPException):
            pass
    update_config(guild.id, verify_channel_id=vchan.id, verified_role_id=vrole.id,
                  verify_enabled=True)
    # verified people don't need the gate channel anymore
    try:
        await vchan.set_permissions(vrole, view_channel=False, reason="Verify gate setup")
    except (discord.Forbidden, discord.HTTPException):
        pass
    try:
        await vchan.send(embed=verify_prompt_embed(guild.name), view=VerifyView())
    except (discord.Forbidden, discord.HTTPException):
        pass
    await ctx.send(embed=ui.ok(f"Gate live — {vchan.mention} with role `{vrole.name}`. "
                               f"Locked **{locked}** channel(s)"
                               + (f", skipped {skipped} (missing permissions)." if skipped else "."),
                               "✅ Verify gate"))


@bot.group(name="giveaway", invoke_without_command=True)
async def cmd_giveaway(ctx: commands.Context) -> None:
    """Giveaways. Usage: .giveaway create|end|reroll|req|list|info"""
    await ctx.send(embed=ui.embed(
        "🎁 Giveaways",
        (f"`{PREFIX}giveaway create <prize> | <duration> | <winners> [| invites=2] [#channel]`\n"
         f"e.g. `{PREFIX}giveaway create Nitro | 24h | 1 | invites=2`\n"
         f"`{PREFIX}giveaway req [id] <n>` · `{PREFIX}giveaway end [id]` · "
         f"`{PREFIX}giveaway reroll [id]` · `{PREFIX}giveaway list` · "
         f"`{PREFIX}giveaway info <id>`"),
        "gold", footer=f"{ui.FOOTER} • giveaways"))


@cmd_giveaway.command(name="create")
@owner_or_admin()
async def cmd_giveaway_create(ctx: commands.Context, *, args: str = "") -> None:
    """Start a giveaway. Usage: .giveaway create Nitro | 24h | 1 [| invites=2] [#channel]"""
    import re as _re
    parts = [p.strip() for p in args.split("|")]
    usage = (f"`{PREFIX}giveaway create <prize> | <duration> | <winners> [| invites=2] [#channel]`\n"
             f"Duration like `30m`, `2h`, `7d` (1m–30d). Winners 1–10.\n"
             f"`invites=2` makes people invite that many members before they can enter.")
    if len(parts) < 3:
        await ctx.send(embed=ui.info(usage, "Giveaway usage"))
        return
    m = _re.match(r"(\d+)", parts[2])
    try:
        winners_n = max(1, min(10, int(m.group(1)) if m else parts[2]))
    except ValueError:
        winners_n = 0
    dur_s = parse_duration(parts[1])
    if not parts[0] or dur_s is None or not winners_n:
        await ctx.send(embed=ui.info(usage, "Giveaway usage"))
        return
    req_m = _re.search(r"(?:invites?|req(?:uirement)?)\s*[:=]\s*(\d+)", args,
                       _re.IGNORECASE)
    req_invites = max(0, min(100, int(req_m.group(1)))) if req_m else 0
    extras: list[str] = []
    for p in parts[3:]:
        cleaned = _re.sub(r"(?:invites?|req(?:uirement)?)\s*[:=]\s*\d+", "",
                          p, flags=_re.IGNORECASE).strip()
        if cleaned:
            extras.append(cleaned)
    target = ctx.channel
    chm = _re.search(r"<#(\d+)>", args)
    if chm:
        ch = ctx.guild.get_channel(int(chm.group(1)))
        if ch is not None:
            target = ch
    else:
        for raw in extras:
            if raw.isdigit():
                ch = ctx.guild.get_channel(int(raw))
                if ch is not None:
                    target = ch
                    break
                continue
            name = raw.lstrip("#").strip().lower()
            hit = next((c for c in ctx.guild.text_channels
                        if c.name.lower() == name), None)
            if hit is not None:
                target = hit
                break
    gid = await create_giveaway(ctx.guild, target, parts[0], dur_s, winners_n,
                                ctx.author.id, req_invites=req_invites)
    note = (f" · requires **{req_invites}** invite{'s' if req_invites != 1 else ''}"
            if req_invites else "")
    await ctx.send(embed=ui.ok(f"Giveaway started in {target.mention} — id `{gid}`{note}.",
                               "🎁 Giveaway live"))


@cmd_giveaway.command(name="requirement", aliases=["req"])
@owner_or_admin()
async def cmd_giveaway_requirement(ctx: commands.Context, gid: str = "",
                                   invites: str = "") -> None:
    """Set/clear the invite requirement. Usage: .giveaway req [id] <n>"""
    if not invites and gid.isdigit():
        invites, gid = gid, ""
    g = _gw_find(ctx.guild.id, gid or None, active_only=True)
    if g is None:
        await ctx.send(embed=ui.warn(
            f"No active giveaway found — try `{PREFIX}giveaway list`.", "Giveaways"))
        return
    try:
        n = max(0, min(100, int(invites)))
    except ValueError:
        await ctx.send(embed=ui.info(
            f"`{PREFIX}giveaway req <n>` (latest active)\n"
            f"`{PREFIX}giveaway req <id> <n>` (specific giveaway)\n"
            f"`0` removes the requirement.", "Giveaway requirement"))
        return
    g["req_invites"] = n
    _save_gw(giveaway_data)
    channel = ctx.guild.get_channel(g.get("channel"))
    if channel:
        try:
            msg = await channel.fetch_message(g["message"])
            await msg.edit(embed=gw_embed(g))
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass
    if n:
        await ctx.send(embed=ui.ok(
            f"Entrants now need at least **{n}** invite{'s' if n != 1 else ''}.",
            "Giveaway requirement"))
    else:
        await ctx.send(embed=ui.ok("Invite requirement removed.", "Giveaway requirement"))


@cmd_giveaway.command(name="end")
@owner_or_admin()
async def cmd_giveaway_end(ctx: commands.Context, gid: str = "") -> None:
    """End a giveaway now. Usage: .giveaway end [id]"""
    g = _gw_find(ctx.guild.id, gid or None, active_only=True)
    if g is None:
        await ctx.send(embed=ui.warn(f"No active giveaway found — try `{PREFIX}giveaway list`.",
                                     "Giveaways"))
        return
    await ctx.send(embed=ui.embed("🎁 Giveaway ended",
                                  await end_giveaway(g["id"], by=str(ctx.author.id)), "gold",
                                  footer=ui.FOOTER))


@cmd_giveaway.command(name="reroll")
@owner_or_admin()
async def cmd_giveaway_reroll(ctx: commands.Context, gid: str = "") -> None:
    """Pick new winner(s). Usage: .giveaway reroll [id]"""
    items = [g for g in giveaway_data.values()
             if g.get("guild") == str(ctx.guild.id) and g.get("status") == "ended"]
    if gid:
        items = [g for g in items if g["id"].lower().startswith(gid.strip().lower())]
    items.sort(key=lambda g: g.get("ended_at", g.get("created", 0)), reverse=True)
    if not items:
        await ctx.send(embed=ui.warn(f"No ended giveaway found — try `{PREFIX}giveaway list`.",
                                     "Giveaways"))
        return
    await ctx.send(embed=ui.embed("🔁 Giveaway rerolled",
                                  await reroll_giveaway(items[0]["id"]), "gold",
                                  footer=ui.FOOTER))


@cmd_giveaway.command(name="list")
async def cmd_giveaway_list(ctx: commands.Context) -> None:
    """Show giveaways. Usage: .giveaway list"""
    items = [g for g in giveaway_data.values() if g.get("guild") == str(ctx.guild.id)]
    if not items:
        await ctx.send(embed=ui.info(
            "No giveaways yet. Staff can start one with\n"
            "`.giveaway create <prize> | <duration> | <winners>`.",
            "No giveaways"))
        return
    active = sorted([g for g in items if g.get("status") == "active"], key=lambda g: g["ends_at"])
    ended = sorted([g for g in items if g.get("status") != "active"],
                   key=lambda g: g.get("ended_at", g.get("created", 0)), reverse=True)[:5]
    em = ui.embed("🎁  Giveaways", kind="gold", footer=f"{ui.FOOTER} • {ctx.guild.name}")
    parts = [f"🟢 **{g['prize']}** · `{g['id']}` — {len(g.get('entrants', []))} entries · "
             f"ends <t:{int(g['ends_at'])}:R> · <#{g['channel']}>" for g in active]
    if ended:
        if parts:
            parts.append(ui.DIVIDER)
        parts.append("**Recently ended**")
        for g in ended:
            w = ", ".join(f"<@{u}>" for u in g.get("winners", [])) or "*no winner*"
            parts.append(f"⚪ **{g['prize']}** · `{g['id']}` — {w}")
    if not parts:
        parts = ["No giveaways right now."]
    em.description = "\n".join(parts)[:4000]
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@cmd_giveaway.command(name="info")
async def cmd_giveaway_info(ctx: commands.Context, gid: str = "") -> None:
    """Show one giveaway. Usage: .giveaway info <id>"""
    g = _gw_find(ctx.guild.id, gid or None)
    if g is None:
        await ctx.send(embed=ui.err("Giveaway not found — try `.giveaway list`.",
                                    "Not found"))
        return
    host = ctx.guild.get_member(int(g["host"])) if str(g["host"]).isdigit() and int(g["host"]) else None
    em = ui.embed(f"🎁  {g['prize']}", kind="gold", footer=f"{ui.FOOTER} • giveaway info")
    em.add_field(name="📌 Status", value=f"**{g['status'].title()}**", inline=True)
    em.add_field(name="🏆 Winners", value=f"**{g['winners_n']}**", inline=True)
    em.add_field(name="👥 Entries", value=f"**{len(g.get('entrants', []))}**", inline=True)
    em.add_field(name="⏰ Ends", value=f"<t:{int(g['ends_at'])}:R>", inline=True)
    em.add_field(name="📢 Channel", value=f"<#{g['channel']}>", inline=True)
    em.add_field(name="👤 Host", value=host.mention if host else "the dashboard", inline=True)
    req = int(g.get("req_invites") or 0)
    if req:
        em.add_field(name="📨 Requirement",
                     value=f"Invite at least **{req}** member{'s' if req != 1 else ''}",
                     inline=False)
    if g.get("winners"):
        em.add_field(name="🥇 Winner(s)",
                     value=", ".join(f"<@{u}>" for u in g.get("winners", [])), inline=False)
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="help")
async def cmd_help(ctx: commands.Context) -> None:
    """Everyone's commands (locked staff commands hidden). Usage: .help"""
    if ctx.guild is None:
        await ctx.send(embed=ui.err("Run this command inside a server."))
        return
    em = ui.embed("📖  Commands", kind="brand",
                  footer=f"{ui.FOOTER} • staff: .help2 shows everything")
    em.description = "Everything you can do here — one line each."
    em.add_field(name="⚡ Leveling",
                 value=("`.rank [@user]` — profile & progress card\n"
                        "`.leaderboard` — server top members\n"
                        "`.messages [@user]` — message statistics\n"
                        "`.xp` — how XP works · `.afk [reason]`"),
                 inline=False)
    em.add_field(name="💬 Chat & fun",
                 value=("`.ask` AI chat · `.8ball` · `.trivia` · `.story`\n"
                        "`.compliment [@user]` · `.confess` (anonymous) · `.catchup`\n"
                        "`.tr <lang> <text>` · `.rps` · `.roll` · `.flip`"),
                 inline=False)
    em.add_field(name="🛡️ Server",
                 value=("`.verify` · `.abuse <what's happening>` · `.suggest <idea>`\n"
                        "`.poll \"Q\" \"A\" \"B\"` · `.remind <10s+> <text>` · `.events`\n"
                        "`.cases [@user]` · `.apply` · `.serverinfo` · `.userinfo [@user]`\n"
                        "`.giveaway list` · `.giveaway info <id>` · `.raidstatus`"),
                 inline=False)
    em.add_field(name="🎬 Creators",
                 value=("`.creator tutorial` — link, post, earn (start here)\n"
                         "`.creator progress` — credits, tier, weekly missions\n"
                        "`.creator shop` · `.creator redeem <item>` · `.creator leaderboard`\n"
                        "`.creator link @handle youtube` · `.creator submit <video link>`"),
                 inline=False)
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="help2")
@trusted_only()
async def cmd_help2(ctx: commands.Context) -> None:
    """All commands (staff/whitelist only). Usage: .help2"""
    if ctx.guild is None:
        await ctx.send(embed=ui.err("Run this command inside a server."))
        return
    em = ui.embed("📖  All Commands (staff)", kind="gold",
                  footer=f"{ui.FOOTER} • full command reference")
    em.add_field(name="⚡ Leveling (open)",
                 value=("`.rank` · `.leaderboard` · `.messages` · `.xp` · `.afk`\n"
                        "`staff:` `.xpconfig` · `.xpadd` · `.xpset` · `.xpreset` · "
                        "`.leveladd` · `.levelset`"),
                 inline=False)
    em.add_field(name="💬 Chat & fun (open)",
                 value=("`.ask` · `.8ball` · `.trivia` · `.story` · `.compliment`\n"
                        "`.confess` · `.catchup` · `.tr` · `.rps` · `.roll` · `.flip`"),
                 inline=False)
    em.add_field(name="🛡️ Server (open)",
                 value=("`.verify` · `.abuse` · `.suggest` · `.poll` · `.remind`\n"
                        "`.events` · `.cases` · `.apply` · `.serverinfo` · `.userinfo`\n"
                        "`.giveaway list/info` · `.raidstatus`"),
                 inline=False)
    em.add_field(name="📢 Broadcast (whitelist+)",
                 value="`.say` · `.speak` · `.vcjoin` · `.vcleave` · `.voice` · `.voiceauto` · `.setlobby`",
                 inline=False)
    em.add_field(name="🛡️ Mod (staff+)",
                 value=("`.ban @user [reason]` · `.kick @user [reason]` · "
                        "`.mute @user [minutes] [reason]`\n"
                        "`.unmute @user` · `.unban <user ID>` · `.mods add|remove|list`\n"
                        "`.purge` · `.slowmode` · `.lockdown` · `.unlock`\n"
                        "`.raidmode` · `.raidconfig` · `.whitelist` · `.temprole` · `.poll end`"),
                 inline=False)
    em.add_field(name="🎬 Creators (open + staff)",
                 value=("`.creator tutorial|progress|shop|redeem|leaderboard|link|unlink|submit`\n"
                         "`staff:` `.creator tutorialpanel` · `.creator commandchannel #channel` · `.creator panel` · `.creator submitchannel|reviewchannel|approvedchannel` · "
                        "`.creator setrole` · `.creator sync` · `.creator submissions` · "
                        "`.creator approve|reject <id>` · `.creator grant @user <credits>`"),
                 inline=False)
    em.add_field(name="⚙️ Setup (owner/admin)",
                 value=("`.teach` · `.unteach` · `.mood` · `.chaton` · `.chatoff` · `.setqotd`\n"
                        "`.rolemenu` · `.setwelcome` · `.setgoodbye` · `.linkchannel`\n"
                        "`.setlog` · `.setchat` · `.setabuserole` · `.setabusechannel`\n"
                        "`.directory` (staff directory) · `.verifysetup` · `.verifyoff` · `.verifyfix` · `.diag`\n"
                        "`.giveaway create|end|reroll|req` · `.xpconfig`"),
                 inline=False)
    em.add_field(name="👑 Owner only",
                 value="`.status` · `.setbio` · `.shutdown` · `.disable` · `.enable` · `.giverole`",
                 inline=False)
    await ctx.send(embed=em, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="helpme")
async def cmd_helpme(ctx: commands.Context) -> None:
    """Show the help card. Usage: .helpme"""
    if ctx.guild is None:
        await ctx.send(embed=ui.err("Run this command inside a server."))
        return
    await ctx.send(embed=ui.embed("📖 Help", help_text(ctx.guild.name), "info",
                                  footer=f"{ui.FOOTER} • quick start"))


@bot.command(name="verifyoff")
@owner_or_admin()
async def cmd_verifyoff(ctx: commands.Context) -> None:
    update_config(ctx.guild.id, verify_enabled=False)
    await ctx.send(embed=ui.ok("The verify gate is off — roles and channels untouched. "
                               f"Re-run `{PREFIX}verifysetup` to lock again.",
                               "Verify gate off"))


@bot.command(name="verifyfix")
@owner_or_admin()
async def cmd_verifyfix(ctx: commands.Context) -> None:
    """Repair an existing gate: hide #verify from verified, re-post button."""
    cfg = get_config(ctx.guild.id)
    vchan = ctx.guild.get_channel(cfg.get("verify_channel_id") or 0)
    vrole = ctx.guild.get_role(cfg.get("verified_role_id") or 0)
    if not vchan or not vrole:
        await ctx.send(embed=ui.warn(f"Nothing to fix yet — run `{PREFIX}verifysetup "
                                     "[@role] [#channel]` first.", "Verify gate"))
        return
    try:
        await vchan.set_permissions(vrole, view_channel=False, reason="Verify gate fix")
    except (discord.Forbidden, discord.HTTPException):
        pass
    try:
        await vchan.send(embed=verify_prompt_embed(ctx.guild.name), view=VerifyView())
    except (discord.Forbidden, discord.HTTPException):
        pass
    update_config(ctx.guild.id, verify_enabled=True)
    await ctx.send(embed=ui.ok(f"{vrole.name} can no longer see {vchan.mention} — "
                               "the button was re-posted.", "Verify gate repaired"))


@bot.command(name="verify")
async def cmd_verify(ctx: commands.Context) -> None:
    """Fallback when the button won't work. Usage: .verify"""
    if ctx.guild is None:
        await ctx.send(embed=ui.err("Verify inside a server — the button only works there."))
        return
    cfg = get_config(ctx.guild.id)
    if not cfg.get("verify_enabled"):
        await ctx.send(embed=ui.info("This server doesn't use a verify gate."))
        return
    role = ctx.guild.get_role(cfg.get("verified_role_id") or 0)
    if role is None:
        await ctx.send(embed=ui.err("The Verified role is missing — ask an admin to re-run "
                                    "`.verifysetup`.", "Verify broken"))
        return
    if role in ctx.author.roles:
        await ctx.send(embed=ui.info("You're already verified — welcome!"))
        return
    try:
        await ctx.author.add_roles(role, reason="Self-verify command")
        await ctx.send(embed=ui.ok(f"Welcome to **{ctx.guild.name}** — full access unlocked!",
                                   "Verified!"))
    except (discord.Forbidden, discord.HTTPException):
        await ctx.send(embed=ui.err("I can't assign the role — tell an admin "
                                    "(my role must sit above Verified).", "Missing permission"))


@bot.event
async def on_guild_channel_create(channel: discord.abc.GuildChannel) -> None:
    if not bot_enabled or not getattr(channel, "guild", None):
        return
    cfg = get_config(channel.guild.id)
    if not cfg.get("verify_enabled"):
        return
    if channel.id == cfg.get("verify_channel_id"):
        return
    try:
        await channel.set_permissions(channel.guild.default_role, view_channel=False,
                                      reason="Verify gate: auto-lock new channel")
    except (discord.Forbidden, discord.HTTPException):
        pass


# ---------- mod tools (purge / mute / intel) ----------

@bot.command(name="purge")
@admin_only()
async def cmd_purge(ctx: commands.Context, amount: int = 0,
                    member: discord.Member | None = None) -> None:
    """Bulk delete. Usage: .purge <1-100> [@user]"""
    if amount < 1 or amount > 100:
        await ctx.send(embed=ui.info(f"`{PREFIX}purge <1-100> [@user]` — "
                                     "number of messages to delete.", "Purge"))
        return
    try:
        if member:
            count = 0
            async for m in ctx.channel.history(limit=300):
                if m.author.id == member.id:
                    try:
                        await m.delete()
                        count += 1
                    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                        pass
                    if count >= amount:
                        break
            await ctx.send(embed=ui.ok(f"Deleted **{count}** message(s) from "
                                       f"{member.display_name}.", "🧹 Purge"),
                           delete_after=6)
        else:
            deleted = await ctx.channel.purge(limit=amount + 1)  # +1 includes the command
            await ctx.send(embed=ui.ok(f"Deleted **{max(len(deleted) - 1, 0)}** message(s).",
                                       "🧹 Purge"), delete_after=6)
        await send_log(ctx.guild, "", event="purge", embed=ui.embed(
            "🧹 Purge",
            f"**{amount}** message(s) removed{f' from **{member.display_name}**' if member else ''} "
            f"in {ctx.channel.mention} by **{ctx.author.display_name}**.",
            "warning", footer=f"{ui.FOOTER} • moderation"))
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"Purge failed (need **Manage Messages**): {exc}"))


# ---------- mod actions: ban / kick / mute / extra moderators ----------

MOD_META = {
    "ban":  {"emoji": "🔨", "title": "Ban",  "past": "banned",  "perm": "Ban Members"},
    "kick": {"emoji": "👢", "title": "Kick", "past": "kicked",  "perm": "Kick Members"},
    "mute": {"emoji": "🔇", "title": "Mute", "past": "muted",   "perm": "Moderate Members"},
}


def _mod_guard(ctx: commands.Context, member) -> str | None:
    # Returns a friendly error string when this action must not run.
    if not isinstance(member, discord.Member):
        return "Choose a member from this server."
    if member.id == ctx.author.id:
        return "You can't use that on yourself."
    if bot.user and member.id == bot.user.id:
        return "I can't do that to myself."
    if member.id in OWNER_IDS:
        return "That user is a bot owner and can't be moderated."
    if member.id == ctx.guild.owner_id:
        return "The server owner can't be moderated."
    if ctx.guild.me and member.top_role >= ctx.guild.me.top_role:
        return (f"I can't act on **{member.display_name}** - their top role is not "
                f"below mine. Move my role higher first.")
    if (ctx.author.id not in OWNER_IDS and ctx.author.id != ctx.guild.owner_id
            and member.top_role >= ctx.author.top_role):
        return f"**{member.display_name}** has an equal or higher role than you."
    return None


async def perform_mod_action(ctx: commands.Context, action: str, member,
                             reason: str = "", minutes: int = 10) -> None:
    err = _mod_guard(ctx, member)
    if err:
        await ctx.send(embed=ui.err(err))
        return
    meta = MOD_META[action]
    reason = sanitize_mentions((reason or "").strip())[:300]
    audit = f"{ctx.author} ({ctx.author.id}): {reason or 'no reason'}"
    guild = ctx.guild
    dm_text = {
        "ban":  f"You were banned from **{guild.name}**.",
        "kick": f"You were kicked from **{guild.name}**.",
        "mute": f"You were muted in **{guild.name}** for **{minutes}m**.",
    }[action]
    try:
        await member.send(embed=ui.embed(
            f"{meta['emoji']} {meta['title']}",
            dm_text + (f"\n**Reason:** {reason}" if reason else ""), "warning"))
    except (discord.Forbidden, discord.HTTPException):
        pass
    try:
        if action == "ban":
            await member.ban(reason=audit, delete_message_seconds=0)
            done = f"**{member.display_name}** was **banned**."
        elif action == "kick":
            await member.kick(reason=audit)
            done = f"**{member.display_name}** was **kicked**."
        else:
            await member.timeout(timedelta(minutes=minutes), reason=audit)
            done = f"**{member.display_name}** was **muted** for **{minutes}m**."
    except discord.Forbidden:
        await ctx.send(embed=ui.err(
            f"Discord blocked the {action} - I need **{meta['perm']}** and my role "
            f"must be above theirs."))
        return
    except discord.HTTPException as exc:
        await ctx.send(embed=ui.err(f"{meta['title']} failed: {exc}"))
        return
    detail = f"\n**Reason:** {reason}" if reason else ""
    await ctx.send(embed=ui.ok(done + detail, f"{meta['emoji']} {meta['title']}"))
    try:
        await send_log(guild, "", event=action, embed=ui.embed(
            f"{meta['emoji']} Member {meta['past']}",
            f"**{member.display_name}** (`{member.id}`) - {action} by "
            f"**{ctx.author.display_name}** (`{ctx.author.id}`)"
            f"{': ' + reason if reason else ''}",
            "warning", footer=f"{ui.FOOTER} • moderation"))
    except Exception:
        pass
    try:
        community.open_case(guild.id, member.id, member.display_name, ctx.author.id,
                            str(ctx.author), action, reason or action)
    except Exception:
        pass


class ModConfirmView(discord.ui.View):
    def __init__(self, ctx: commands.Context, action: str, member: discord.Member,
                 reason: str = "", minutes: int = 10):
        super().__init__(timeout=60)
        self.ctx = ctx
        self.action = action
        self.member = member
        self.reason = reason
        self.minutes = minutes
        self.confirm.label = f"Confirm {MOD_META[action]['title'].lower()}"
        self.confirm.style = (discord.ButtonStyle.danger if action in ("ban", "kick")
                              else discord.ButtonStyle.primary)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "Only the person who ran the command can confirm this.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        for child in self.children:
            child.disabled = True
        meta = MOD_META[self.action]
        await interaction.response.edit_message(
            embed=ui.embed(
                f"{meta['emoji']} {meta['title']} requested",
                f"Running **{self.action}** on **{self.member.display_name}** - "
                f"the result will appear below.",
                "info"),
            view=self)
        self.stop()
        await perform_mod_action(self.ctx, self.action, self.member,
                                 self.reason, self.minutes)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            embed=ui.info("Cancelled - nothing was changed.", "Moderation"), view=self)
        self.stop()


class ModPickView(discord.ui.View):
    def __init__(self, ctx: commands.Context, action: str, reason: str = "",
                 minutes: int = 10):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.action = action
        self.reason = reason
        self.minutes = minutes
        self.select = discord.ui.UserSelect(
            placeholder=f"Choose a member to {action}...", min_values=1, max_values=1)
        self.select.callback = self.picked
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "Only the person who ran the command can pick a member.", ephemeral=True)
            return False
        return True

    async def picked(self, interaction: discord.Interaction) -> None:
        member = self.select.values[0] if self.select.values else None
        err = _mod_guard(self.ctx, member)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        meta = MOD_META[self.action]
        detail = f"\n**Reason:** {self.reason}" if self.reason else ""
        extra = f"\n**Duration:** {self.minutes} min" if self.action == "mute" else ""
        await interaction.response.edit_message(
            embed=ui.embed(
                f"{meta['emoji']} Confirm {self.action}",
                f"Are you sure you want to {self.action} **{member.display_name}** "
                f"(`{member.id}`)?{detail}{extra}",
                "warning", footer=f"{ui.FOOTER} • press a button to continue"),
            view=ModConfirmView(self.ctx, self.action, member, self.reason, self.minutes))
        self.stop()


async def _send_mod_picker(ctx: commands.Context, action: str, reason: str = "",
                           minutes: int = 10) -> None:
    if ctx.guild is None:
        await ctx.send(embed=ui.err("Run this in a server."))
        return
    meta = MOD_META[action]
    await ctx.send(
        embed=ui.embed(
            f"{meta['emoji']}  {meta['title']} a member",
            f"Pick who you want to {action} from the menu below.\n"
            f"You can also use `{PREFIX}{action} @user [reason]` directly.",
            "warning", footer=f"{ui.FOOTER} • moderation"),
        view=ModPickView(ctx, action, reason, minutes))


@bot.command(name="ban")
@moderator_only()
async def cmd_ban(ctx: commands.Context, member: discord.Member | None = None,
                  *, reason: str = "") -> None:
    # Ban a member. Usage: .ban @user [reason] (omit @user to choose from a list)
    if member is None:
        await _send_mod_picker(ctx, "ban", reason)
        return
    await perform_mod_action(ctx, "ban", member, reason)


@bot.command(name="kick")
@moderator_only()
async def cmd_kick(ctx: commands.Context, member: discord.Member | None = None,
                   *, reason: str = "") -> None:
    # Kick a member. Usage: .kick @user [reason] (omit @user to choose from a list)
    if member is None:
        await _send_mod_picker(ctx, "kick", reason)
        return
    await perform_mod_action(ctx, "kick", member, reason)


@bot.command(name="mute")
@moderator_only()
async def cmd_mute(ctx: commands.Context, member: discord.Member | None = None,
                   minutes: str = "10", *, reason: str = "") -> None:
    # Timeout a member. Usage: .mute @user [minutes] [reason]
    if member is None:
        await _send_mod_picker(ctx, "mute", reason)
        return
    try:
        mins = int(minutes)
    except ValueError:
        reason = f"{minutes} {reason}".strip()
        mins = 10
    if mins < 1 or mins > 40320:
        await ctx.send(embed=ui.err("Minutes must be **1-40320** (28 days max)."))
        return
    await perform_mod_action(ctx, "mute", member, reason, mins)


@bot.command(name="unmute")
@moderator_only()
async def cmd_unmute(ctx: commands.Context, member: discord.Member) -> None:
    try:
        await member.timeout(None, reason=f"unmuted by {ctx.author}")
        await ctx.send(embed=ui.ok(f"**{member.display_name}** is unmuted.", "🔊 Unmute"))
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"Unmute failed: {exc}"))


@bot.command(name="unban")
@moderator_only()
async def cmd_unban(ctx: commands.Context, user_id: str = "", *, reason: str = "") -> None:
    # Unban by user ID. Usage: .unban <user ID> [reason]
    raw = user_id.strip("<@!>")
    try:
        uid = int(raw)
    except ValueError:
        await ctx.send(embed=ui.info(f"`{PREFIX}unban <user ID> [reason]`", "Unban"))
        return
    try:
        user = await bot.fetch_user(uid)
    except discord.HTTPException:
        user = discord.Object(id=uid)
    try:
        await ctx.guild.unban(user, reason=f"{ctx.author} ({ctx.author.id}): "
                                           f"{reason or 'no reason'}")
    except discord.NotFound:
        await ctx.send(embed=ui.info(f"`{uid}` isn't banned.", "Unban"))
        return
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"Unban failed: {exc}"))
        return
    name = getattr(user, "display_name", None) or getattr(user, "name", None) or str(uid)
    await ctx.send(embed=ui.ok(f"**{name}** was unbanned.", "🔓 Unban"))


@bot.command(name="mods", aliases=["moderators"])
@owner_or_admin()
async def cmd_mods(ctx: commands.Context, action: str = "", target: str = "") -> None:
    # Choose who may use .ban/.kick/.mute. Usage: .mods add|remove @user | .mods list
    if ctx.guild is None:
        await ctx.send(embed=ui.err("Run this in a server."))
        return
    cfg = get_config(ctx.guild.id)
    ids: list[int] = []
    for x in cfg.get("moderator_user_ids", []):
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            pass
    action = (action or "").lower()
    if action in ("", "list"):
        if not ids:
            await ctx.send(embed=ui.info(
                f"No extra moderators yet. Add one with `{PREFIX}mods add @user`.\n"
                "Bot owners and server admins can always use the mod commands.",
                "Extra moderators"))
            return
        lines = []
        for uid in ids:
            m = ctx.guild.get_member(uid)
            lines.append(f"• {m.mention} (`{uid}`)" if m else f"• `{uid}` (left server)")
        await ctx.send(embed=ui.embed("🛡️ Extra moderators", "\n".join(lines), "info",
                                      footer=f"{ui.FOOTER} • mod commands"))
        return
    if action not in ("add", "remove"):
        await ctx.send(embed=ui.info(
            f"`{PREFIX}mods add @user` · `{PREFIX}mods remove @user` · `{PREFIX}mods list`",
            "Extra moderators"))
        return
    raw = target.strip("<@!>")
    try:
        uid = int(raw)
    except ValueError:
        await ctx.send(embed=ui.info(f"`{PREFIX}mods {action} @user`", "Extra moderators"))
        return
    member = ctx.guild.get_member(uid)
    name = member.display_name if member else f"`{uid}`"
    if action == "add":
        if member is None:
            await ctx.send(embed=ui.err("That user isn't in this server."))
            return
        if member.bot:
            await ctx.send(embed=ui.err("Bots can't be extra moderators."))
            return
        if uid in ids:
            await ctx.send(embed=ui.info(f"**{name}** is already an extra moderator.",
                                         "Extra moderators"))
            return
        ids.append(uid)
        update_config(ctx.guild.id, moderator_user_ids=ids)
        await ctx.send(embed=ui.ok(
            f"**{name}** can now use `{PREFIX}ban`, `{PREFIX}kick`, and `{PREFIX}mute`.",
            "Extra moderators"))
        return
    if uid not in ids:
        await ctx.send(embed=ui.info(f"**{name}** isn't on the extra moderator list.",
                                     "Extra moderators"))
        return
    ids.remove(uid)
    update_config(ctx.guild.id, moderator_user_ids=ids)
    await ctx.send(embed=ui.ok(f"**{name}** can no longer use the mod commands.",
                               "Extra moderators"))


@bot.command(name="userinfo", aliases=["whois"])
async def cmd_userinfo(ctx: commands.Context, member: discord.Member | None = None) -> None:
    """Account intel — spot alts. Usage: .userinfo [@user]"""
    m = member or ctx.author
    now = datetime.now(timezone.utc)
    created = m.created_at if m.created_at.tzinfo else m.created_at.replace(tzinfo=timezone.utc)
    age_days = (now - created).days
    roles = ", ".join(r.name for r in getattr(m, "roles", [])[1:]) or "none"
    new_flag = "  ⚠️ **NEW ACCOUNT**" if age_days < 7 else ""
    embed = ui.embed("👤  Member Intel", kind="brand", footer=f"{ui.FOOTER} • userinfo")
    embed.set_author(name=m.display_name, icon_url=m.display_avatar.url if m.display_avatar else None)
    embed.add_field(name="🆔 User ID", value=f"`{m.id}`", inline=True)
    embed.add_field(name="📅 Account age",
                    value=f"**{age_days} days**\n<t:{int(created.timestamp())}:R>{new_flag}",
                    inline=True)
    if getattr(m, "joined_at", None):
        jts = int(m.joined_at.replace(tzinfo=m.joined_at.tzinfo or timezone.utc).timestamp())
        embed.add_field(name="📥 Joined server", value=f"<t:{jts}:R>\n<t:{jts}:F>", inline=True)
    else:
        embed.add_field(name="📥 Joined server", value="?", inline=True)
    entry = xp_data.get(str(ctx.guild.id), {}).get(str(m.id))
    if entry and not m.bot:
        xpv = int(entry["xp"])
        rank, tracked = xp_rank(ctx.guild.id, m.id)
        msg_total = stats.user_stats(ctx.guild.id, m.id)["total"]
        embed.add_field(name="⚡ Level",
                        value=f"**{xp_level(xpv)}** (#{rank} of {tracked})" if rank
                        else f"**{xp_level(xpv)}**", inline=True)
        embed.add_field(name="💬 Messages", value=f"**{ui.fmt(msg_total)}**", inline=True)
    embed.add_field(name="🎭 Roles", value=roles[:1000], inline=False)
    if m.display_avatar:
        embed.set_thumbnail(url=m.display_avatar.url)
    await ctx.send(embed=embed)


@bot.command(name="slowmode")
@admin_only()
async def cmd_slowmode(ctx: commands.Context, seconds: int = -1) -> None:
    """Spam damper. Usage: .slowmode <0-21600, 0 = off>"""
    if seconds < 0 or seconds > 21600:
        await ctx.send(embed=ui.info(f"`{PREFIX}slowmode <0-21600>` — 0 turns it off.\n"
                                     f"Current: **{ctx.channel.slowmode_delay}s**",
                                     "Slowmode"))
        return
    try:
        await ctx.channel.edit(slowmode_delay=seconds, reason=f"slowmode by {ctx.author}")
        await ctx.send(embed=ui.ok(f"Slowmode is now "
                                   f"{'**off**' if seconds == 0 else f'**{seconds}s**'}.",
                                   "🐢 Slowmode"))
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"Slowmode failed: {exc}"))


@bot.event
async def on_member_remove(member: discord.Member) -> None:
    track(member.guild.id, "leave")
    _staffdir_schedule_refresh(member.guild)
    await send_log(member.guild, f"👋 {member} (`{member.id}`) left.")
    cfg = get_config(member.guild.id)
    gchan = member.guild.get_channel(cfg.get("goodbye_channel_id") or 0)
    if gchan:
        try:
            human_count = len([m for m in member.guild.members if not m.bot])
            em = E(f"👋  Goodbye, {member.display_name}", kind="info")
            em.description = (f"**{member.display_name}** just left **{member.guild.name}**.\n"
                              f"That leaves **{human_count}** of us — see you around!")
            if getattr(member, "display_avatar", None):
                em.set_thumbnail(url=member.display_avatar.url)
            em.set_footer(text=f"{ui.FOOTER} • goodbye")
            await gchan.send(embed=em)
        except (discord.Forbidden, discord.HTTPException):
            pass


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member) -> None:
    """Keep the staff directory in sync when someone's roles change."""
    if not bot_enabled:
        return
    if before.roles != after.roles:
        _staffdir_schedule_refresh(after.guild)


@bot.event
async def on_message_delete(message: discord.Message) -> None:
    if not bot_enabled or not message.guild or (message.author and message.author.bot):
        return
    if message.id in automod_deleted:
        automod_deleted.discard(message.id)
        return  # already handled by automod — no double log
    text = (message.content or "").strip()[:1000]
    atts = f" 📎 {len(message.attachments)} attachment(s)" if message.attachments else ""
    ghost = ""
    try:
        if (getattr(message, "mention_everyone", False) or message.mentions or message.role_mentions) \
                and isinstance(message.author, discord.Member) \
                and not is_whitelisted(message.author, get_config(message.guild.id)):
            ghost = "\n👻 Suspected ghost ping (pinged then deleted)."
    except Exception:
        pass
    embed = E("🗑️ Message deleted", kind="info")
    embed.add_field(name="Author", value=f"{message.author.mention} (`{message.author.id}`)",
                    inline=True)
    embed.add_field(name="Channel", value=message.channel.mention, inline=True)
    embed.add_field(name="Content", value=f"```{text or '(no text)'}```{atts}{ghost}", inline=False)
    await send_log(message.guild, "", embed=embed)


@bot.command(name="say")
@trusted_only()
async def cmd_say(ctx: commands.Context, channel: discord.TextChannel | None = None, *, text: str = "") -> None:
    """Speak through the bot. Usage: .say [#channel] <message> (staff/whitelist only)."""
    if not text:
        await ctx.send(embed=ui.info(f"`{PREFIX}say [#channel] <message>`", "Say"))
        return
    target = channel or ctx.channel
    try:
        await target.send(text)
        if target.id != ctx.channel.id:
            await ctx.send(embed=ui.ok(f"Sent in {target.mention}.", "Say"))
        else:
            try:
                await ctx.message.delete()
            except (discord.Forbidden, discord.HTTPException):
                pass
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"Could not send: {exc}"))


explode_cooldown: dict[int, float] = {}


@bot.command(name="explode")
@owner_or_admin()
async def cmd_explode(ctx: commands.Context, *, target: str = "") -> None:
    """Fake server nuke. 100% theater, 0% damage. Usage: .explode [@user]"""
    import time as _t
    now = _t.time()
    if now - explode_cooldown.get(ctx.guild.id if ctx.guild else 0, 0) < 360:
        await ctx.send(embed=ui.warn("The nuke is recharging — give it about 6 minutes.",
                                     "🧯 Chill"))
        return
    if ctx.guild:
        explode_cooldown[ctx.guild.id] = now
    gname = ctx.guild.name if ctx.guild else "this server"
    members = ctx.guild.member_count if ctx.guild else 69
    channels = len(ctx.guild.channels) if ctx.guild else 12
    victim = sanitize_mentions(target.strip() or "everyone")
    SCALE = 9.0  # ~5 minutes of dread
    steps = [
        ("💣 Nuke request received. Verifying permissions...", 2.0),
        ("🔑 Forging audit-log reason... *totally legit purposes*...", 2.2),
        (f"🛰️ Connected to **{gname}** — {members} members, {channels} channels found.", 2.4),
        ("📥 Dumping member list... 34%...", 2.0),
        ("📥 Dumping member list... 100%. Saved. For science.", 1.8),
        ("🔨 Mass-ban wave 1/3... 14 members banned.", 2.4),
        ("🔨 Mass-ban wave 2/3... 31 members banned.", 2.4),
        (f"🔨 Mass-ban wave 3/3... **{members}** members banned. Server is empty.", 2.6),
        ("📂 Deleting channels... #general... #memes... #announcements...", 2.6),
        ("🎨 Stealing emojis... backup complete (mine now).", 2.2),
        (f"🎯 Final target: **{victim}**. Arming...", 2.2),
        ("💥 Detonation in **10**...", 1.2),
        ("💥 **9... 8... 7...**", 1.6),
        ("💥 **6... 5... 4...**", 1.6),
        ("💥 **3... 2... 1...**", 2.0),
    ]
    endings = [
        "😎 **SIKE.** Nothing happened. Check your members — everyone's still here. This time.",
        "🤡 **PSYCH!** Zero bans, zero deletes. But your heart rate says otherwise.",
    ]
    try:
        msg = await ctx.send(steps[0][0])
        for text, wait in steps[1:]:
            await asyncio.sleep(wait * SCALE)
            try:
                await msg.edit(content=text)
            except (discord.Forbidden, discord.HTTPException):
                return
        await asyncio.sleep(1.0)
        await msg.edit(content=random.choice(endings))
    except (discord.Forbidden, discord.HTTPException):
        pass


@bot.command(name="shutdown")
@owner_only()
async def cmd_shutdown(ctx: commands.Context) -> None:
    """Owner-only: log the bot out (same as Ctrl+C). Set OWNER_ID in .env."""
    stats.flush()
    _save_xp(xp_data)
    await ctx.send(embed=ui.warn("Logging out now — data flushed. Goodbye! 🫡", "Shutting down"))
    await bot.close()


@bot.command(name="disable")
@owner_only()
async def cmd_disable(ctx: commands.Context) -> None:
    """Owner-only: bot stays online but ignores everything except .enable."""
    global bot_enabled
    bot_enabled = False
    await ctx.send(embed=ui.warn("I'll stay online but ignore pings, XP and raids until "
                                 "`.enable`.", "Bot disabled"))


@bot.command(name="enable")
@owner_only()
async def cmd_enable(ctx: commands.Context) -> None:
    global bot_enabled
    bot_enabled = True
    await ctx.send(embed=ui.ok("All systems back online — watching joins, XP and chat.",
                               "Bot enabled"))


@bot.command(name="giverole")
@owner_only()
async def cmd_giverole(ctx: commands.Context, member: discord.Member | None = None,
                       role: str = "") -> None:
    """Owner grants any role (bot must outrank it). Usage: .giverole @user @role"""
    if member is None or not role:
        await ctx.send(embed=ui.info(f"`{PREFIX}giverole @user @role`", "Give role"))
        return
    target = None
    try:
        target = ctx.guild.get_role(int(role.strip("<>@#!&")))
    except ValueError:
        pass
    if target is None:
        await ctx.send(embed=ui.err("Role not found — mention it."))
        return
    try:
        await member.add_roles(target, reason=f"granted by owner {ctx.author}")
        await ctx.send(embed=ui.ok(f"**{member.display_name}** got **{target.name}**.",
                                   "Role granted"))
    except (discord.Forbidden, discord.HTTPException) as exc:
        await ctx.send(embed=ui.err(f"Failed — my role must sit above `{target.name}`: {exc}"))


@bot.command(name="diag")
@owner_or_admin()
async def cmd_diag(ctx: commands.Context) -> None:
    """Show bot state for debugging. Usage: .diag"""
    em = ui.embed("🩺  Diagnostics", kind="muted", footer=f"{ui.FOOTER} • diag")
    em.add_field(name="Enabled", value=f"**{'yes' if bot_enabled else 'no'}**", inline=True)
    em.add_field(name="Prefix", value=f"`{PREFIX}`", inline=True)
    em.add_field(name="Latency", value=f"**{round(bot.latency * 1000)} ms**", inline=True)
    em.add_field(name="Guilds", value=f"**{len(bot.guilds)}**", inline=True)
    em.add_field(name="Stats pending", value=f"**{stats.pending()}**", inline=True)
    if ctx.guild:
        em.add_field(name="Tracked members", value=f"**{stats.tracked(ctx.guild.id)}**", inline=True)
        em.add_field(name="XP earners", value=f"**{len(xp_data.get(str(ctx.guild.id), {}))}**", inline=True)
    await ctx.send(embed=em)


@cmd_lockdown.error
@cmd_unlock.error
@cmd_raidmode.error
@cmd_config.error
@cmd_setlog.error
@cmd_setchat.error
@cmd_linkchannel.error
@cmd_setwelcome.error
@cmd_setgoodbye.error
@cmd_rolemenu.error
@cmd_aitest.error
@cmd_statusbot.error
@cmd_setbio.error
@cmd_setlobby.error
@cmd_vcjoin.error
@cmd_vcleave.error
@cmd_voice.error
@cmd_speak.error
@cmd_voiceauto.error
@cmd_whitelist.error
@cmd_say.error
@cmd_help2.error
@cmd_msgraid.error
@cmd_webhooks.error
@cmd_warn.error
@cmd_warnings.error
@cmd_delwarn.error
@cmd_clearwarns.error
@cmd_warnconfig.error
@cmd_warnperm.error
@cmd_explode.error
@cmd_purge.error
@cmd_mute.error
@cmd_unmute.error
@cmd_slowmode.error
@cmd_teach.error
@cmd_unteach.error
@cmd_mood.error
@cmd_setqotd.error
@cmd_chatoff.error
@cmd_chaton.error
@cmd_verifysetup.error
@cmd_verifyoff.error
@cmd_ban.error
@cmd_kick.error
@cmd_mute.error
@cmd_unmute.error
@cmd_unban.error
@cmd_mods.error
@cmd_xpreset.error
@cmd_xpadd.error
@cmd_xpset.error
@cmd_leveladd.error
@cmd_levelset.error
@cmd_xpconfig.error
@cmd_shutdown.error
@cmd_disable.error
@cmd_enable.error
@cmd_diag.error
@cmd_giverole.error
async def admin_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.CheckFailure):
        if ctx.command and ctx.command.name in ("shutdown", "disable", "enable", "status",
                                                 "setbio", "giverole"):
            await ctx.send(embed=ui.err("Owner only — set your Discord user ID as "
                                        "OWNER_ID in .env."))
        elif ctx.command and ctx.command.name in ("setlog", "setlobby", "setchat", "diag",
                                                     "verifysetup", "verifyoff", "aitest",
                                                     "rolemenu", "teach", "unteach", "mood",
                                                     "setqotd", "chaton", "chatoff", "explode",
                                                     "setwelcome", "setgoodbye",
                                                     "linkchannel", "voiceauto", "voice", "xpconfig"):
            await ctx.send(embed=ui.err("Bot owner or server admin only."))
        elif ctx.command and ctx.command.name in ("say", "speak", "vcjoin", "vcleave",
                                                      "voice", "voiceauto", "setlobby", "help2"):
            await ctx.send(embed=ui.err(f"Staff/whitelisted role only — ask an admin for "
                                        f"`{PREFIX}whitelist add @yourrole`."))
        elif ctx.command and ctx.command.name in ("warn", "delwarn", "clearwarns"):
            await ctx.send(embed=ui.err(
                f"Staff only — ask an admin to allow your role with "
                f"`{PREFIX}warnperm add @yourrole`."))
        elif ctx.command and ctx.command.name in ("ban", "kick", "mute", "unmute", "unban"):
            await ctx.send(embed=ui.err(
                f"Staff only — ask an admin to allow you with `{PREFIX}mods add @you`."))
        elif ctx.command and ctx.command.name in ("mods", "moderators"):
            await ctx.send(embed=ui.err("Bot owner or server admin only."))
        else:
            await ctx.send(embed=ui.err("You need **Administrator** or **Manage Server** "
                                        "permission."))
    else:
        await ctx.send(embed=ui.err(f"Command error: {error}"))


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    """Silence typos like `.hel`, keep real errors visible in the console."""
    if isinstance(error, commands.CommandNotFound):
        return
    print(f"[cmd] {getattr(ctx.command, 'name', '?')}: "
          f"{type(error).__name__}: {error}")


@bot.check
async def globally_enabled(ctx: commands.Context) -> bool:
    if bot_enabled:
        return True
    return bool(ctx.command and ctx.command.name == "enable")


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Missing DISCORD_TOKEN. Copy .env.example to .env and fill it in.")
    try:
        import dashboard as _dash
        import sys as _sys
        _dash.bot_ref = _sys.modules[__name__]
        _dash.start()
    except Exception as exc:
        print(f"[dash] not started: {exc}")
    try:
        bot.run(TOKEN)
    finally:
        stats.flush()  # last-chance persist of message counters
        try:
            _save_xp(xp_data)
        except OSError:
            pass

