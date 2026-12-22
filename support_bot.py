"""
Project Intercept request-for-help bot (discord.py 2.x)

/rfh-signup   Sign up once with a Roblox username, user ID or profile link
              (never a password). Saved in rfh_data.json.
/rfh          Ask for help. Posts in one fixed channel,
              pings one role, and shows three buttons:
                - Open profile  (grey link button, opens the requester's Roblox profile)
                - Responding    (green, responders tap it so everyone sees who is coming)
                - All clear     (red, closes the request)
/rfh-forget   Remove your saved Roblox account (sign up again with /rfh-signup).
/rfh-guide    Staff only. Posts a how-to embed in the current channel.
/rfh-block    Staff only. Stop a player from using /rfh.
/rfh-unblock  Staff only. Let them use it again.

Who can close any request: the requester, plus staff / owner / co-owner roles.
Requests auto-close after AUTO_CLOSE_MINUTES. Open requests, saved accounts and
the block list are saved in rfh_data.json, so a restart does not lose them.

Setup:
  pip install discord.py
  export DISCORD_TOKEN="your-bot-token"      (keep this private)
  (or put DISCORD_TOKEN=your-bot-token in a .env file next to this script)
  python support_bot.py
"""

import asyncio
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Optional

import aiohttp
import discord
from discord import app_commands


def load_env_file():
    """Load KEY=VALUE lines from a .env file next to this script (or the working folder).
    Variables already set by the host take priority."""
    for folder in (Path(__file__).resolve().parent, Path.cwd()):
        env_path = folder / ".env"
        if not env_path.is_file():
            continue
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


load_env_file()

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

TOKEN = os.environ.get("DISCORD_TOKEN", "")

GUILD_ID = 1545960035719450715          # your server ID
CHANNEL_ID = 1584481118449565748        # channel where requests get posted
PING_ROLE_ID = 1584503231768170567      # the one role pinged on every request
STAFF_ROLE_ID = 1584507700140572803     # staff role
OWNER_ROLE_ID = 1490312620404904067     # owner role
CO_OWNER_ROLE_ID = 1114913950228816003  # co-owner role

LOG_CHANNEL_ID = 0  # optional: staff channel for a one-line log of closed requests (0 = off)

CLOSE_BUTTON_LABEL = "All clear"
AUTO_CLOSE_MINUTES = 30
INACTIVITY_MINUTES = 15     # close+delete if nobody taps Responding for this long
CLOSE_DELETE_SECONDS = 120  # delete the post this long after All clear / expiry
REMIND_AFTER_MINUTES = 5   # re-ping the role once if nobody has responded by then
COOLDOWN_SECONDS = 30      # per person, between requests
SIGNUP_COOLDOWN_SECONDS = 8  # per person, between sign-up attempts (protects the Roblox lookup)

DATA_FILE = Path(__file__).resolve().parent / "rfh_data.json"

TYPES = {
    "attack": {"label": "Under attack", "dot": "🔴", "color": 0xE74C3C},
    "income": {"label": "Low economic income", "dot": "🟠", "color": 0xF39C12},
    "raid": {"label": "Raid squad", "dot": "🔵", "color": 0x3498DB},
}

# ---------------------------------------------------------------------------

_required = {
    "DISCORD_TOKEN": TOKEN,
    "GUILD_ID": GUILD_ID,
    "CHANNEL_ID": CHANNEL_ID,
    "PING_ROLE_ID": PING_ROLE_ID,
    "STAFF_ROLE_ID": STAFF_ROLE_ID,
    "OWNER_ROLE_ID": OWNER_ROLE_ID,
    "CO_OWNER_ROLE_ID": CO_OWNER_ROLE_ID,
}
_missing = [name for name, value in _required.items() if not value]
if _missing:
    raise SystemExit("Missing config: " + ", ".join(_missing))

GUILD = discord.Object(id=GUILD_ID)
CLOSER_ROLE_IDS = {STAFF_ROLE_ID, OWNER_ROLE_ID, CO_OWNER_ROLE_ID}

ROBLOX_USERS_URL = "https://users.roblox.com/v1/users"
ROBLOX_NAMES_URL = "https://users.roblox.com/v1/usernames/users"


# --- text helpers ---


def clean(text: str) -> str:
    """Collapse whitespace and keep user text from breaking the code block."""
    return " ".join(text.replace("`", "'").split())


def row(label: str, value: str) -> str:
    return f"{label.ljust(9)}{value}"


def safe_note(text: str) -> str:
    """Make a player's note safe to show as normal text:
    no clickable links, no markdown tricks, no pings."""
    text = clean(text)[:300]
    text = discord.utils.escape_markdown(text)
    text = discord.utils.escape_mentions(text)
    return re.sub(r"(?i)\b(https?|ftp)://", lambda m: m.group(1) + ":\u200b//", text)


def profile_url(roblox_id: int) -> str:
    return f"https://www.roblox.com/users/{roblox_id}/profile"


PROFILE_RE = re.compile(r"roblox\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?users?/(\d{1,20})", re.I)
NAME_RE = re.compile(r"[A-Za-z0-9_]{3,20}")


def parse_account(text: str):
    """Work out what the player typed. Returns ("id", number), ("name", text) or None."""
    text = text.strip().lstrip("@")
    match = PROFILE_RE.search(text)
    if match:
        return "id", int(match.group(1))
    if text.isascii() and text.isdigit():
        return "id", int(text)
    if NAME_RE.fullmatch(text):
        return "name", text
    return None


# --- end text helpers ---


# --- storage ---


class Store:
    """Tiny JSON file: saved Roblox accounts, blocked players, open requests."""

    def __init__(self, path: Path):
        self.path = path
        self.data = {"accounts": {}, "blocked": [], "requests": {}}
        self.load()

    def load(self):
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as exc:
            print(f"Could not read {self.path.name}: {exc!r}. Starting fresh, old file kept as .bad")
            try:
                self.path.replace(self.path.with_suffix(".bad"))
            except OSError:
                pass
            return
        for key, default in self.data.items():
            value = loaded.get(key)
            if isinstance(value, type(default)):
                self.data[key] = value

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            print(f"Could not save {self.path.name}: {exc!r}")


# --- end storage ---

store = Store(DATA_FILE)
open_by_user = {}      # discord user id -> SupportView
pending_users = set()  # users whose request is being posted right now
last_request = {}      # discord user id -> time.monotonic() of last request
last_signup = {}       # discord user id -> time.monotonic() of last sign-up attempt
background_tasks = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def is_staff(member) -> bool:
    role_ids = {r.id for r in getattr(member, "roles", [])}
    return bool(role_ids & CLOSER_ROLE_IDS)


def can_close(member, author_id: int) -> bool:
    return member.id == author_id or is_staff(member)


# ---------------------------------------------------------------------------
# Roblox lookup
# ---------------------------------------------------------------------------


class AccountError(Exception):
    pass


class NotRecognised(AccountError):
    pass


class NotFound(AccountError):
    pass


class Unavailable(AccountError):
    pass


async def roblox_post(url: str, payload: dict):
    try:
        async with bot.http_session.post(url, json=payload) as resp:
            if resp.status == 400:
                return None
            if resp.status != 200:
                raise Unavailable()
            return await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        raise Unavailable()


async def lookup_id(roblox_id: int):
    body = await roblox_post(ROBLOX_USERS_URL, {"userIds": [roblox_id], "excludeBannedUsers": True})
    data = (body or {}).get("data") or []
    return (int(data[0]["id"]), data[0]["name"]) if data else None


async def lookup_name(name: str):
    body = await roblox_post(ROBLOX_NAMES_URL, {"usernames": [name], "excludeBannedUsers": True})
    data = (body or {}).get("data") or []
    return (int(data[0]["id"]), data[0]["name"]) if data else None


async def resolve_account(text: str):
    """Return (roblox_id, roblox_name_or_None) for a username, user ID or profile link."""
    parsed = parse_account(text)
    if parsed is None:
        raise NotRecognised()
    kind, value = parsed
    try:
        if kind == "id":
            found = await lookup_id(value)
            if found is None and NAME_RE.fullmatch(str(value)):
                found = await lookup_name(str(value))  # an all-number username
        else:
            found = await lookup_name(value)
    except Unavailable:
        if kind == "id":
            return value, None  # still usable: we can build the link from the ID
        raise
    if found is None:
        raise NotFound()
    return found


def account_error_text(exc) -> str:
    if isinstance(exc, NotRecognised):
        return (
            "I couldn't read that. Send your Roblox username, user ID, "
            "or profile link (https://www.roblox.com/users/ID/profile)."
        )
    if isinstance(exc, NotFound):
        return "I couldn't find that Roblox account. Check the spelling, or send your user ID."
    return (
        "Roblox isn't answering right now. Try again, or send your user ID "
        "or profile link instead of a username."
    )


# ---------------------------------------------------------------------------
# Embeds shown outside the request post
# ---------------------------------------------------------------------------


def join_reminder_embed() -> discord.Embed:
    return discord.Embed(
        title="Before you wait: let responders join you",
        description=(
            "Set who can see your current experience to **Everyone**, "
            "or no one can join you from your profile.\n\n"
            "**1.** Open Roblox, then More > Settings > Privacy\n"
            "**2.** Under Visibility, set **Show current experience** to **Everyone**\n"
            "**3.** Stay in your game while you wait\n\n"
            "Older versions call it *Who can join me in experiences?*. "
            "Menu names can differ by app version."
        ),
        color=0xF1C40F,
    )


def guide_embed() -> discord.Embed:
    return discord.Embed(
        title="How to request help",
        color=0x3498DB,
        description=(
            "Need backup? Use **/rfh** and the team gets pinged here.\n\n"
            "**1.** Sign up once with `/rfh-signup`. Enter your Roblox username, user ID "
            "or profile link. We only save that, and we never ask for your password.\n"
            "**2.** Type `/rfh` and pick your type of support.\n"
            "**3.** Optional: say how many players you need and add a short note.\n"
            "**4.** In Roblox, set **Show current experience** to **Everyone** "
            "(older versions: *Who can join me in experiences?*). "
            "If you skip this, responders can't join you from your profile.\n"
            "**5.** Responders tap **Open profile** to join you, then **Responding** "
            "so you know they're coming.\n"
            f"**6.** Tap **{CLOSE_BUTTON_LABEL}** when you're safe. "
            f"Requests also close by themselves after {AUTO_CLOSE_MINUTES} minutes.\n\n"
            "Please don't send fake requests. Staff can block anyone who does."
        ),
    )


# ---------------------------------------------------------------------------
# The request post
# ---------------------------------------------------------------------------


class SupportView(discord.ui.View):
    def __init__(
        self,
        *,
        req_id,
        author_id,
        channel_id,
        kind,
        roblox_id,
        roblox_name,
        note,
        need,
        responders=None,
        created=None,
        reminded=False,
        last_activity=None,
    ):
        super().__init__(timeout=None)
        self.req_id = req_id
        self.author_id = author_id
        self.channel_id = channel_id
        self.kind = kind
        self.roblox_id = roblox_id
        self.roblox_name = roblox_name
        self.note = note
        self.need = need
        self.responders = list(responders or [])
        self.created = created or time.time()
        self.last_activity = last_activity or self.created
        self.reminded = reminded
        self.closed = False
        self.message = None
        self._timer = None
        self.profile_url = profile_url(roblox_id)

        profile = discord.ui.Button(
            style=discord.ButtonStyle.link, label="Open profile", url=self.profile_url
        )
        respond = discord.ui.Button(
            style=discord.ButtonStyle.success, label="Responding", custom_id=f"rfh:r:{req_id}"
        )
        close = discord.ui.Button(
            style=discord.ButtonStyle.danger, label=CLOSE_BUTTON_LABEL, custom_id=f"rfh:c:{req_id}"
        )
        respond.callback = self.on_respond
        close.callback = self.on_close
        for button in (profile, respond, close):
            self.add_item(button)

    # --- saving / loading ---

    def to_dict(self) -> dict:
        return {
            "req_id": self.req_id,
            "author_id": self.author_id,
            "channel_id": self.channel_id,
            "kind": self.kind,
            "roblox_id": self.roblox_id,
            "roblox_name": self.roblox_name,
            "note": self.note,
            "need": self.need,
            "responders": self.responders,
            "created": self.created,
            "last_activity": self.last_activity,
            "reminded": self.reminded,
        }

    @classmethod
    def from_dict(cls, d: dict):
        return cls(
            req_id=d["req_id"],
            author_id=d["author_id"],
            channel_id=d["channel_id"],
            kind=d["kind"],
            roblox_id=d["roblox_id"],
            roblox_name=d.get("roblox_name"),
            note=d.get("note"),
            need=d.get("need"),
            responders=d.get("responders"),
            created=d.get("created"),
            reminded=d.get("reminded", False),
            last_activity=d.get("last_activity"),
        )

    def persist(self):
        if self.message and not self.closed:
            store.data["requests"][str(self.message.id)] = self.to_dict()
            store.save()

    @property
    def expires_at(self) -> float:
        return self.created + AUTO_CLOSE_MINUTES * 60

    @property
    def inactivity_deadline(self) -> float:
        return self.last_activity + INACTIVITY_MINUTES * 60

    # --- the post itself ---

    def responders_text(self) -> str:
        count = len(self.responders)
        head = f"Responding ({count}/{self.need})" if self.need else f"Responding ({count})"
        if not self.responders:
            return f"**{head}**\nNo one yet."
        lines = [f"• <@{uid}>" for uid in self.responders[:15]]
        if count > 15:
            lines.append(f"+{count - 15} more")
        return f"**{head}**\n" + "\n".join(lines)

    def embed(self, closed_by: Optional[str] = None, expired: bool = False) -> discord.Embed:
        t = TYPES[self.kind]
        is_open = not (closed_by or expired)

        rows = [row("Type", f"{t['dot']} {t['label']}")]
        if self.need:
            rows.append(row("Need", f"{self.need} player" + ("" if self.need == 1 else "s")))

        if closed_by:
            title = "Request closed"
            color = 0x95A5A6
            rows.append(row("Status", "🟢 Closed by " + clean(closed_by)[:24]))
        elif expired:
            title = "Request closed"
            color = 0x95A5A6
            rows.append(row("Status", "⚪ Expired"))
        else:
            title = "⚠️ Requesting for help"
            color = t["color"]
            rows.append(row("Status", "🟡 Ongoing"))
            rows.append(row("Timer", f"Auto-closes in {AUTO_CLOSE_MINUTES} min"))

        if self.roblox_name:
            account = f"[Roblox: {self.roblox_name}]({self.profile_url})"
        else:
            account = f"[Roblox profile]({self.profile_url})"

        block = "```\n" + "\n".join(rows) + "\n```"
        description = f"From <@{self.author_id}> · {account}\n{block}\n"
        if self.note:
            description += f"**Note**\n{self.note}\n\n"
        description += self.responders_text()

        e = discord.Embed(title=title, description=description, color=color)
        if is_open:
            e.set_footer(text="Join from the profile, then tap Responding so they know you're coming.")
        return e

    # --- buttons ---

    async def on_respond(self, interaction: discord.Interaction):
        if self.closed:
            await interaction.response.send_message("This request is already closed.", ephemeral=True)
            return
        uid = interaction.user.id
        if uid == self.author_id:
            await interaction.response.send_message("This is your own request.", ephemeral=True)
            return

        if uid in self.responders:
            self.responders.remove(uid)
            joined = False
            reply = "You're no longer responding."
        else:
            if self.need and len(self.responders) >= self.need:
                await interaction.response.send_message(
                    "This request already has all the players it needs.", ephemeral=True
                )
                return
            self.responders.append(uid)
            joined = True
            reply = "You're marked as responding. Open the profile to join them."

        self.last_activity = time.time()
        self.persist()
        await interaction.response.edit_message(embed=self.embed(), view=self)
        await interaction.followup.send(reply, ephemeral=True)
        if joined:
            spawn(self.notify_requester(interaction.user))

    async def on_close(self, interaction: discord.Interaction):
        if not can_close(interaction.user, self.author_id):
            await interaction.response.send_message(
                "Only the person who made this request, or staff, can close it.",
                ephemeral=True,
            )
            return
        if self.closed:
            await interaction.response.send_message("This request is already closed.", ephemeral=True)
            return
        closer = interaction.user
        self.finish_state()
        await interaction.response.edit_message(
            embed=self.embed(closed_by=closer.display_name), view=self
        )
        spawn(self.send_log(closer_id=closer.id, expired=False))
        spawn(self.delete_later())

    # --- closing, timers, notifications ---

    def finish_state(self):
        self.closed = True
        if self._timer and self._timer is not asyncio.current_task():
            self._timer.cancel()
        self.clear_items()
        if open_by_user.get(self.author_id) is self:
            del open_by_user[self.author_id]
        if self.message:
            store.data["requests"].pop(str(self.message.id), None)
            store.save()
        self.stop()

    async def expire(self, reason: str = "expired"):
        if self.closed:
            return
        self.finish_state()
        try:
            await self.message.edit(embed=self.embed(expired=True), view=self)
        except discord.HTTPException:
            pass  # message was deleted or can't be edited
        await self.send_log(closer_id=None, expired=True)
        spawn(self.delete_later())

    async def delete_later(self):
        await asyncio.sleep(CLOSE_DELETE_SECONDS)
        try:
            await self.message.delete()
        except (discord.NotFound, discord.HTTPException):
            pass

    async def notify_requester(self, responder):
        name = discord.utils.escape_markdown(responder.display_name)
        try:
            await self.message.channel.send(
                f"<@{self.author_id}> {name} is responding to your request.",
                reference=self.message,
                allowed_mentions=discord.AllowedMentions(
                    users=[discord.Object(id=self.author_id)], replied_user=False
                ),
                delete_after=60,
            )
        except discord.HTTPException:
            pass

    async def send_reminder(self):
        try:
            await self.message.channel.send(
                f"<@&{PING_ROLE_ID}> This request still has no responders.",
                reference=self.message,
                allowed_mentions=discord.AllowedMentions(roles=True, replied_user=False),
                delete_after=300,
            )
        except discord.HTTPException:
            pass

    async def send_log(self, closer_id, expired: bool):
        if not LOG_CHANNEL_ID:
            return
        try:
            channel = bot.get_channel(LOG_CHANNEL_ID) or await bot.fetch_channel(LOG_CHANNEL_ID)
            if expired:
                outcome = "expired (auto-closed)"
            else:
                outcome = f"closed by <@{closer_id}>"
            responders = ", ".join(f"<@{u}>" for u in self.responders) or "none"
            minutes = int((time.time() - self.created) / 60)
            who = self.roblox_name or self.roblox_id
            text = (
                f"**Request {outcome}** · {TYPES[self.kind]['label']} · "
                f"requester <@{self.author_id}> (Roblox: {who}) · "
                f"responders: {responders} · open for {minutes} min"
            )
            await channel.send(text[:1900], allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    async def run_timers(self):
        # one-shot reminder
        if not self.reminded:
            delay = self.created + REMIND_AFTER_MINUTES * 60 - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
            if self.closed:
                return
            self.reminded = True
            if not self.responders:
                await self.send_reminder()
            self.persist()

        # loop: close on inactivity or the hard cap, whichever comes first
        while not self.closed:
            hard_cap = self.created + AUTO_CLOSE_MINUTES * 60
            target = min(self.inactivity_deadline, hard_cap)
            delay = target - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
            if self.closed:
                return
            now = time.time()
            if now >= self.inactivity_deadline:
                await self.expire(reason="inactivity")
                return
            if now >= hard_cap:
                await self.expire(reason="expired")
                return

    def start_timer(self):
        self._timer = asyncio.create_task(self.run_timers())


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------


class SupportBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.http_session = None

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        await self.tree.sync(guild=GUILD)
        await self.restore_requests()

    async def close(self):
        if self.http_session:
            await self.http_session.close()
        await super().close()

    async def restore_requests(self):
        """Bring back requests that were open when the bot last stopped."""
        for message_id, d in list(store.data["requests"].items()):
            try:
                channel = self.get_channel(d["channel_id"]) or await self.fetch_channel(d["channel_id"])
                message = await channel.fetch_message(int(message_id))
            except discord.NotFound:
                store.data["requests"].pop(message_id, None)
                continue
            except (discord.HTTPException, KeyError):
                print(f"Could not restore request {message_id}, skipping it")
                continue

            view = SupportView.from_dict(d)
            view.message = message
            if time.time() >= view.created + REMIND_AFTER_MINUTES * 60:
                view.reminded = True  # too late for a reminder after downtime
            if time.time() >= view.expires_at or time.time() >= view.inactivity_deadline:
                await view.expire()
                continue
            open_by_user[view.author_id] = view
            self.add_view(view, message_id=int(message_id))
            view.start_timer()
        store.save()

    async def on_raw_message_delete(self, payload):
        for view in list(open_by_user.values()):
            if view.message and view.message.id == payload.message_id:
                view.finish_state()

    async def on_ready(self):
        print(f"Logged in as {self.user}")


bot = SupportBot()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@bot.tree.command(
    name="rfh-signup",
    description="Link your Roblox account once. We never ask for a password.",
    guild=GUILD,
)
@app_commands.describe(roblox_account="Your Roblox username, user ID or profile link. Never your password.")
async def rfh_signup(interaction: discord.Interaction, roblox_account: str):
    uid = interaction.user.id
    now = time.monotonic()
    last = last_signup.get(uid)
    if last is not None and now - last < SIGNUP_COOLDOWN_SECONDS:
        await interaction.response.send_message(
            "Hold on a few seconds, then try again.", ephemeral=True
        )
        return
    last_signup[uid] = now

    await interaction.response.defer(ephemeral=True)
    try:
        roblox_id, roblox_name = await resolve_account(roblox_account)
    except AccountError as exc:
        await interaction.followup.send(account_error_text(exc), ephemeral=True)
        return

    store.data["accounts"][str(uid)] = {"id": roblox_id, "name": roblox_name}
    store.save()

    shown = roblox_name or f"ID {roblox_id}"
    text = (
        f"Signed up as {shown}. You can now use /rfh.\n"
        "We only save your Roblox username and ID. We never ask for your password.\n"
        "Use /rfh-signup again to change it, or /rfh-forget to remove it."
    )
    if roblox_name is None:
        text += (
            "\nRoblox isn't answering right now, so I couldn't check that this account exists. "
            "If /rfh shows the wrong profile, sign up again."
        )
    await interaction.followup.send(text, ephemeral=True)


@bot.tree.command(name="rfh", description="Call for backup from the team", guild=GUILD)
@app_commands.describe(
    support_type="What kind of support do you need?",
    players_needed="How many players do you need? (1-10)",
    note="Anything else responders should know",
)
@app_commands.rename(
    support_type="type_of_support",
    note="extra_note",
)
@app_commands.choices(
    support_type=[
        app_commands.Choice(name="Under attack", value="attack"),
        app_commands.Choice(name="Low economic income", value="income"),
        app_commands.Choice(name="Raid squad", value="raid"),
    ]
)
async def rfh(
    interaction: discord.Interaction,
    support_type: app_commands.Choice[str],
    players_needed: Optional[app_commands.Range[int, 1, 10]] = None,
    note: Optional[str] = None,
):
    uid = interaction.user.id

    if uid in store.data["blocked"]:
        await interaction.response.send_message(
            "You can't send requests right now. Talk to staff if you think this is a mistake.",
            ephemeral=True,
        )
        return

    saved = store.data["accounts"].get(str(uid))
    if not saved:
        await interaction.response.send_message(
            "Sign up first with /rfh-signup. It only needs your Roblox username or ID, "
            "never a password.",
            ephemeral=True,
        )
        return

    existing = open_by_user.get(uid)
    if existing and not existing.closed:
        link = existing.message.jump_url if existing.message else ""
        await interaction.response.send_message(
            f"You already have an open request. Close it first with {CLOSE_BUTTON_LABEL}. {link}",
            ephemeral=True,
        )
        return

    if uid in pending_users:
        await interaction.response.send_message(
            "Your request is already being posted.", ephemeral=True
        )
        return

    now = time.monotonic()
    last = last_request.get(uid)
    if last is not None and now - last < COOLDOWN_SECONDS:
        wait = int(COOLDOWN_SECONDS - (now - last)) + 1
        await interaction.response.send_message(
            f"Hold on. You can send another request in {wait}s.", ephemeral=True
        )
        return

    pending_users.add(uid)
    try:
        await interaction.response.defer(ephemeral=True)

        channel = bot.get_channel(CHANNEL_ID)
        if channel is None:
            try:
                channel = await bot.fetch_channel(CHANNEL_ID)
            except discord.HTTPException:
                await interaction.followup.send(
                    "Can't reach the request channel. Tell an admin.", ephemeral=True
                )
                return

        view = SupportView(
            req_id=secrets.token_hex(6),
            author_id=uid,
            channel_id=channel.id,
            kind=support_type.value,
            roblox_id=saved["id"],
            roblox_name=saved.get("name"),
            note=safe_note(note) if note and note.strip() else None,
            need=players_needed,
        )

        try:
            message = await channel.send(
                content=f"<@&{PING_ROLE_ID}>",
                embed=view.embed(),
                view=view,
                allowed_mentions=discord.AllowedMentions(roles=True),
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "No permission to post in the request channel. Tell an admin.",
                ephemeral=True,
            )
            return

        view.message = message
        open_by_user[uid] = view
        last_request[uid] = now
        view.persist()
        view.start_timer()

        await interaction.followup.send(
            f"Request posted in {channel.mention}.",
            embed=join_reminder_embed(),
            ephemeral=True,
        )
    finally:
        pending_users.discard(uid)


@bot.tree.command(name="rfh-forget", description="Remove your saved Roblox account", guild=GUILD)
async def rfh_forget(interaction: discord.Interaction):
    removed = store.data["accounts"].pop(str(interaction.user.id), None)
    if removed:
        store.save()
        text = "Your saved Roblox account was removed. Sign up again with /rfh-signup to use /rfh."
    else:
        text = "You don't have a saved Roblox account."
    await interaction.response.send_message(text, ephemeral=True)


@bot.tree.command(name="rfh-guide", description="Staff: post the how-to guide here", guild=GUILD)
async def rfh_guide(interaction: discord.Interaction):
    if not is_staff(interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return
    await interaction.response.send_message(embed=guide_embed())


@bot.tree.command(name="rfh-block", description="Staff: stop a player from using /rfh", guild=GUILD)
@app_commands.describe(user="The player to block")
async def rfh_block(interaction: discord.Interaction, user: discord.Member):
    if not is_staff(interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return
    if user.id not in store.data["blocked"]:
        store.data["blocked"].append(user.id)
        store.save()
    await interaction.response.send_message(
        f"{user.display_name} can no longer use /rfh.", ephemeral=True
    )


@bot.tree.command(name="rfh-unblock", description="Staff: let a player use /rfh again", guild=GUILD)
@app_commands.describe(user="The player to unblock")
async def rfh_unblock(interaction: discord.Interaction, user: discord.Member):
    if not is_staff(interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return
    if user.id in store.data["blocked"]:
        store.data["blocked"].remove(user.id)
        store.save()
    await interaction.response.send_message(
        f"{user.display_name} can use /rfh again.", ephemeral=True
    )


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    print(f"Command error: {error!r}")
    text = "Something went wrong. Try again."
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


bot.run(TOKEN)