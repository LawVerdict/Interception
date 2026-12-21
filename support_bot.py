"""
Project Intercept request-for-help bot (discord.py 2.x)

/rfh  ->  posts a "Requesting for help" message in one fixed channel,
          pings one role, and shows two buttons:
            - Open profile (grey link button, opens the requester's Roblox profile)
            - All clear (red, closes the request)

Who can close a request: the requester, plus staff / owner / co-owner roles.
Requests auto-close after AUTO_CLOSE_MINUTES.
Open requests live in memory only, so a bot restart stops their auto-close.

Setup:
  pip install discord.py
  export DISCORD_TOKEN="your-bot-token"      (keep this private)
  (or put DISCORD_TOKEN=your-bot-token in a .env file next to this script)
  python support_bot.py
"""

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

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

CLOSE_BUTTON_LABEL = "All clear"
AUTO_CLOSE_MINUTES = 30
COOLDOWN_SECONDS = 60  # per person, between requests

TYPES = {
    "attack": {"label": "Under attack", "dot": "🔴", "color": 0xE74C3C},
    "income": {"label": "Low economic income", "dot": "🟠", "color": 0xF39C12},
}

ALLOWED_LINK_HOSTS = ("roblox.com", "ro.blox.com")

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
last_request = {}  # user id -> time of last successful request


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


# --- end text helpers ---


def valid_roblox_url(url: str) -> bool:
    url = url.strip()
    if len(url) > 500:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        return False
    return any(host == h or host.endswith("." + h) for h in ALLOWED_LINK_HOSTS)


def can_close(member, author_id: int) -> bool:
    if member.id == author_id:
        return True
    role_ids = {r.id for r in getattr(member, "roles", [])}
    return bool(role_ids & CLOSER_ROLE_IDS)


class SupportView(discord.ui.View):
    def __init__(self, author, kind, profile_link, note):
        super().__init__(timeout=None)
        self.author = author
        self.kind = kind
        self.profile_link = profile_link
        self.note = note
        self.closed = False
        self.message = None
        self._timer = None

        profile = discord.ui.Button(
            style=discord.ButtonStyle.link, label="Open profile", url=profile_link
        )
        close = discord.ui.Button(style=discord.ButtonStyle.danger, label=CLOSE_BUTTON_LABEL)
        close.callback = self.on_close
        self.add_item(profile)
        self.add_item(close)

    def embed(self, closed_by: Optional[str] = None, expired: bool = False) -> discord.Embed:
        t = TYPES[self.kind]
        rows = [row("Type", f"{t['dot']} {t['label']}")]
        is_open = not (closed_by or expired)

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

        block = "```\n" + "\n".join(rows) + "\n```"
        parts = [f"From {self.author.mention} · [Roblox profile]({self.profile_link})", block]
        if self.note:
            parts.append(f"**Note**\n{self.note}")

        e = discord.Embed(title=title, description="\n\n".join(parts), color=color)
        if is_open:
            e.set_footer(text='Tap "Open profile" to join.')
        return e

    async def on_close(self, interaction: discord.Interaction):
        if not can_close(interaction.user, self.author.id):
            await interaction.response.send_message(
                "Only the person who made this request, or staff, can close it.",
                ephemeral=True,
            )
            return
        if self.closed:
            await interaction.response.send_message("This request is already closed.", ephemeral=True)
            return
        self.closed = True
        if self._timer:
            self._timer.cancel()
        self.clear_items()
        await interaction.response.edit_message(
            embed=self.embed(closed_by=interaction.user.display_name), view=self
        )
        self.stop()

    async def auto_close(self):
        await asyncio.sleep(AUTO_CLOSE_MINUTES * 60)
        if self.closed:
            return
        self.closed = True
        self.clear_items()
        try:
            await self.message.edit(embed=self.embed(expired=True), view=self)
        except discord.HTTPException:
            pass  # message was deleted or can't be edited
        self.stop()

    def start_timer(self):
        self._timer = asyncio.create_task(self.auto_close())


class SupportBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await self.tree.sync(guild=GUILD)

    async def on_ready(self):
        print(f"Logged in as {self.user}")


bot = SupportBot()


@bot.tree.command(name="rfh", description="Call for backup from the team", guild=GUILD)
@app_commands.describe(
    support_type="What kind of support do you need?",
    roblox_profile="Your Roblox profile link. Set who can join your experience to Public/All first.",
    note="How many players do you need? Add any details.",
)
@app_commands.rename(
    support_type="type_of_support",
    roblox_profile="roblox_profile_link",
    note="extra_note",
)
@app_commands.choices(
    support_type=[
        app_commands.Choice(name="Under attack", value="attack"),
        app_commands.Choice(name="Low economic income", value="income"),
    ]
)
async def rfh(
    interaction: discord.Interaction,
    support_type: app_commands.Choice[str],
    roblox_profile: str,
    note: Optional[str] = None,
):
    if not valid_roblox_url(roblox_profile):
        await interaction.response.send_message(
            "Invalid link. Use your Roblox profile link (https://www.roblox.com/...).",
            ephemeral=True,
        )
        return

    now = time.monotonic()
    last = last_request.get(interaction.user.id)
    if last is not None and now - last < COOLDOWN_SECONDS:
        wait = int(COOLDOWN_SECONDS - (now - last)) + 1
        await interaction.response.send_message(
            f"Hold on. You can send another request in {wait}s.", ephemeral=True
        )
        return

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

    cleaned_note = safe_note(note) if note and note.strip() else None
    view = SupportView(
        interaction.user,
        support_type.value,
        roblox_profile.strip(),
        cleaned_note,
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
    view.start_timer()
    last_request[interaction.user.id] = now
    await interaction.followup.send(f"Request posted in {channel.mention}.", ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    print(f"Command error: {error!r}")
    text = "Something went wrong. Try again."
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


bot.run(TOKEN)
