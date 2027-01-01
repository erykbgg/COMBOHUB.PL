import asyncio
import calendar as pycal
from collections import deque
from contextlib import asynccontextmanager
import datetime
import hashlib
import json
import os
import re
import time
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

import config as cfg
import db
from mod_logs import ModLogsCog
from suggestion_card import fetch_avatar_bytes, render_suggestion_card

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
PL_TZ = db.PL_TZ

PHOTO_EXEMPT_CHANNEL_ID = 1587114420486537368
URL_RE = re.compile(r"https?://[^\s<>]+|www\.[^\s<>]+", re.IGNORECASE)

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents)

_db_lock = asyncio.Lock()
_sync_lock = asyncio.Lock()
_ready_once = False
_role_log_buffer: dict[tuple[int, int], dict] = {}
_channel_rename_cooldown: dict[int, float] = {}
_channel_action_lock: dict[int, asyncio.Lock] = {}
_seen_audit_ids: set[int] = set()
_audit_bootstrapped: set[int] = set()
_msg_log_cooldown: dict[int, float] = {}

_last_stat_hash: dict[int, str] = {}
_last_top_hash: dict[int, str] = {}
_sync_backoff_until: dict[int, float] = {}
_last_midnight_rollover_date: str = ""
_last_weekly_reset_date: str = ""

_log_queue: asyncio.Queue[tuple[int, int, discord.Embed, discord.abc.User | None]] | None = None
_log_worker_task: asyncio.Task | None = None
_log_backoff_until: dict[int, float] = {}


def _get_image_exempt_channels() -> set[int]:
    channels: set[int] = {PHOTO_EXEMPT_CHANNEL_ID}
    configured = getattr(cfg, "IMAGE_EXEMPT_CHANNELS", None)
    if configured:
        for item in configured:
            try:
                channels.add(int(item))
            except (TypeError, ValueError):
                pass
    ch_gif_photos = getattr(cfg, "CH_GIF_PHOTOS", None)
    if ch_gif_photos:
        try:
            channels.add(int(ch_gif_photos))
        except (TypeError, ValueError):
            pass
    return channels


def _is_image_exempt_message(message: discord.Message) -> bool:
    exempt = _get_image_exempt_channels()
    ids = {message.channel.id}
    parent_id = getattr(message.channel, "parent_id", None)
    if parent_id is not None:
        ids.add(parent_id)
    return bool(ids & exempt)


async def _get_ticket_state(channel_id: int) -> tuple[bool, int | None] | None:
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute(
                "SELECT closed, closed_by FROM tickets WHERE channel_id = ?",
                (channel_id,),
            )
            row = await cur.fetchone()
    if not row:
        return None
    return (bool(row[0]), row[1])


async def _is_open_ticket_channel(channel_id: int) -> bool:
    state = await _get_ticket_state(channel_id)
    return bool(state is not None and not state[0])


async def _cleanup_ghost_ticket(channel_id: int) -> None:
    """Usuwa z bazy rekord ticketu, którego kanał nie istnieje już na Discordzie."""
    async with _db_lock:
        async with _open_db() as conn:
            await conn.execute("DELETE FROM ticket_messages WHERE channel_id = ?", (channel_id,))
            await conn.execute("DELETE FROM tickets WHERE channel_id = ?", (channel_id,))
            await conn.commit()


async def _get_user_ticket_counts(guild: discord.Guild | None, user_id: int) -> tuple[int, int, int]:
    """
    Zwraca (total_count, open_count, closed_count) dla użytkownika.
    Liczy WSZYSTKIE tickety w bazie (otwarte + zamknięte czekające na usunięcie po 12h),
    jednocześnie weryfikując czy kanał nadal istnieje na Discordzie (usuwa 'duchy').
    """
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute(
                "SELECT channel_id, closed FROM tickets WHERE author_id = ?",
                (user_id,),
            )
            rows = await cur.fetchall()

    stale_ids: list[int] = []
    open_count = 0
    closed_count = 0

    for ch_id, is_closed in rows:
        exists = True
        if guild is not None:
            ch = guild.get_channel(ch_id)
            if ch is None:
                try:
                    ch = await guild.fetch_channel(ch_id)
                except discord.NotFound:
                    exists = False
                except discord.HTTPException:
                    exists = True
        if not exists:
            stale_ids.append(ch_id)
            continue
        if is_closed:
            closed_count += 1
        else:
            open_count += 1

    if stale_ids:
        async with _db_lock:
            async with _open_db() as conn:
                for ch_id in stale_ids:
                    await conn.execute("DELETE FROM ticket_messages WHERE channel_id = ?", (ch_id,))
                    await conn.execute("DELETE FROM tickets WHERE channel_id = ?", (ch_id,))
                await conn.commit()

    return (open_count + closed_count, open_count, closed_count)


def _format_limit_block_message(total: int, open_cnt: int, closed_cnt: int) -> str:
    limit = cfg.MAX_TICKETS_PER_USER
    return (
        f"❌ Osiągnąłeś limit **{total}/{limit}** ticketów na koncie "
        f"(otwarte: **{open_cnt}**, zamknięte czekające na usunięcie: **{closed_cnt}**).\n"
        f"Nowy ticket możesz utworzyć dopiero wtedy, gdy zamknięty kanał zostanie **całkowicie usunięty** "
        f"(po **{cfg.TICKET_CLOSE_DELAY_HOURS}h** od zamknięcia)."
    )


def _has_gif_attachment_or_link(message: discord.Message) -> bool:
    has_gif_att = any(
        (att.content_type and att.content_type.lower() == "image/gif")
        or att.filename.lower().endswith(".gif")
        for att in message.attachments
    )
    if has_gif_att:
        return True
    content_lower = (message.content or "").lower()
    return any(pat in content_lower for pat in cfg.GIF_LINK_PATTERNS)


def _has_image_or_gif_link(message: discord.Message) -> bool:
    has_attachment = any(
        (att.content_type and att.content_type.startswith("image/"))
        or att.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))
        for att in message.attachments
    )
    if has_attachment:
        return True
    return _has_gif_attachment_or_link(message)


def _has_disallowed_ticket_link(content: str) -> bool:
    lower = (content or "").lower()
    urls = URL_RE.findall(lower)
    allowed_domains = getattr(cfg, "TICKET_ALLOWED_LINK_DOMAINS", ())
    for raw_url in urls:
        cleaned = raw_url.removeprefix("https://").removeprefix("http://").removeprefix("www.")
        host = cleaned.split("/", 1)[0].split("?", 1)[0]
        if any(host == d or host.endswith("." + d) for d in allowed_domains):
            continue
        return True
    if not urls and any(inv in lower for inv in ("discord.gg/", "discord.com/invite/", "discordapp.com/invite/")):
        return True
    return False


def _embed_signature(embed: discord.Embed) -> str:
    payload = json.dumps(
        {
            "title": embed.title or "",
            "description": embed.description or "",
            "color": embed.color.value if embed.color else 0,
            "footer": embed.footer.text if embed.footer else "",
            "thumb": embed.thumbnail.url if embed.thumbnail else "",
        },
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _get_channel_lock(channel_id: int) -> asyncio.Lock:
    lock = _channel_action_lock.get(channel_id)
    if lock is None:
        lock = asyncio.Lock()
        _channel_action_lock[channel_id] = lock
    return lock


@asynccontextmanager
async def _open_db():
    conn = await db.aiosqlite.connect(db.DB_PATH, timeout=60.0)
    try:
        await conn.execute("PRAGMA busy_timeout=60000;")
        yield conn
    finally:
        await conn.close()


def now_pl() -> datetime.datetime:
    return datetime.datetime.now(PL_TZ)


def days_in_month(year: int, month: int) -> int:
    return pycal.monthrange(year, month)[1]


def ym_key(dt: datetime.datetime | datetime.date) -> str:
    return f"{dt.year:04d}-{dt.month:02d}"


def _format_duration(td: datetime.timedelta) -> str:
    total_sec = max(0, int(td.total_seconds()))
    days, rem = divmod(total_sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds and not days:
        parts.append(f"{seconds}s")
    return " ".join(parts) or "0s"


def _ticket_cat_meta(cat_key: str) -> tuple[str, str, str, int]:
    meta = cfg.TICKET_CATEGORIES.get(cat_key)
    if not meta:
        return ("Inne", "Inna sprawa wymagająca pomocy administratora", "💬", 0)
    if len(meta) == 4:
        return meta
    name, desc, cat_id = meta
    return (name, desc, "🎫", cat_id)


def _format_ticket_quote_block(text: str) -> str:
    """Formatuje opis sprawy jako czytelny blok cytatu, żeby nie zlewał się ze sobą."""
    cleaned = (text or "Brak opisu").strip()
    if len(cleaned) > 950:
        cleaned = cleaned[:947] + "..."
    lines = [f"> {line}" if line.strip() else ">" for line in cleaned.splitlines()]
    return "\n".join(lines)[:1024]


def build_asset_files(
    embed: discord.Embed,
    *,
    use_logo: bool = True,
    use_banner: bool = False,
    avatar_user: discord.abc.User | None = None,
) -> list[discord.File]:
    files: list[discord.File] = []
    if avatar_user is not None:
        embed.set_thumbnail(url=avatar_user.display_avatar.url)
    elif use_logo and os.path.isfile(cfg.LOGO_FILE):
        files.append(discord.File(cfg.LOGO_FILE, filename="logo.jpg"))
        embed.set_thumbnail(url="attachment://logo.jpg")

    if use_banner and os.path.isfile(cfg.BANNER_FILE):
        files.append(discord.File(cfg.BANNER_FILE, filename="baner.jpg"))
        embed.set_image(url="attachment://baner.jpg")
    return files


async def _safe_defer(interaction: discord.Interaction, *, ephemeral: bool = True) -> bool:
    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=ephemeral)
        return True
    except (discord.NotFound, discord.HTTPException):
        return False


async def _safe_reply(interaction: discord.Interaction, content: str, *, ephemeral: bool = True) -> None:
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(content, ephemeral=ephemeral)
        else:
            await interaction.followup.send(content, ephemeral=ephemeral)
    except (discord.NotFound, discord.HTTPException):
        pass


async def _safe_followup(interaction: discord.Interaction, content: str, *, ephemeral: bool = True) -> None:
    try:
        await interaction.followup.send(content, ephemeral=ephemeral)
    except (discord.NotFound, discord.HTTPException):
        pass


async def _safe_send_modal(interaction: discord.Interaction, modal: discord.ui.Modal) -> bool:
    try:
        if not interaction.response.is_done():
            await interaction.response.send_modal(modal)
            return True
    except (discord.NotFound, discord.HTTPException):
        return False
    return False


async def _safe_edit_panel(
    interaction: discord.Interaction,
    embed: discord.Embed,
    view: discord.ui.View,
) -> None:
    try:
        if not interaction.response.is_done():
            await interaction.response.edit_message(embed=embed, view=view)
        else:
            await interaction.edit_original_response(embed=embed, view=view)
    except (discord.NotFound, discord.HTTPException):
        pass


def style_text(text: str, style: str) -> str:
    s = (style or "normal").lower().strip()
    if s == "bold":
        return f"**{text}**"
    if s == "italic":
        return f"*{text}*"
    if s == "bold_italic":
        return f"***{text}***"
    if s == "mono":
        return f"`{text}`"
    if s == "quote":
        return "\n".join(f"> {line}" for line in text.splitlines())
    return text


def parse_color(color_name: str) -> discord.Color:
    mapping = {
        "purple": discord.Color.purple(),
        "gold": discord.Color.gold(),
        "green": discord.Color.green(),
        "red": discord.Color.red(),
        "blue": discord.Color.blurple(),
        "orange": discord.Color.orange(),
        "dark": discord.Color.from_rgb(24, 24, 28),
        "cyan": discord.Color.teal(),
    }
    return mapping.get((color_name or "purple").lower().strip(), discord.Color.purple())


def highest_staff_role_name(member: discord.Member) -> str:
    order = [
        (cfg.ROLE_CEO, "CEO"),
        (cfg.ROLE_VCEO, "V-CEO"),
        (cfg.ROLE_DEV, "Developer"),
        (cfg.ROLE_HEADADMIN, "HeadAdmin"),
        (cfg.ROLE_ADMIN, "Administrator"),
        (cfg.ROLE_JUNIOR_ADMIN, "Junior Admin"),
        (cfg.ROLE_MEDIA_MANAGER, "MediaManager"),
        (cfg.ROLE_MOD, "Moderator"),
        (cfg.ROLE_JUNIOR_MOD, "Junior Mod"),
        (cfg.ROLE_HELPER, "Helper"),
        (cfg.ROLE_TEST_HELPER, "TestHelper"),
        (cfg.ROLE_STAFF_MAIN, "Administracja serwera"),
    ]
    ids = {r.id for r in member.roles}
    for rid, name in order:
        if rid in ids:
            return name
    return "Brak rangi"


def is_staff_exempt_from_automod(member: discord.abc.User) -> bool:
    if not isinstance(member, discord.Member):
        return False
    return any(r.id == cfg.ROLE_STAFF_MAIN for r in member.roles)


def _normalize_calendar(cal_json: str | None, total_days: int) -> list[str]:
    try:
        raw = json.loads(cal_json or "[]")
    except Exception:
        raw = []
    if not isinstance(raw, list):
        raw = []
    cal = [c if c in {"G", "R", "O", "W"} else "W" for c in raw[:total_days]]
    while len(cal) < total_days:
        cal.append("W")
    return cal


def _day_state_during_day(d_pct: int, current_state: str = "O") -> str:
    if d_pct >= 100 or current_state == "G":
        return "G"
    return "O"


def _day_state_at_midnight(d_pct: int, current_state: str = "O") -> str:
    if d_pct >= 100 or current_state == "G":
        return "G"
    return "R"


def render_calendar_box(cal: list[str], day_of_month: int, total_days: int) -> str:
    mapping = {"G": "🟩", "R": "🟥", "O": "🟧", "W": "⬜"}
    rows: list[str] = []
    week_num = 1
    for start in range(0, total_days, 7):
        end = min(start + 7, total_days)
        cells: list[str] = []
        has_today = False
        for day_num in range(start + 1, end + 1):
            idx = day_num - 1
            state = cal[idx] if idx < len(cal) and cal[idx] in mapping else ("W" if day_num > day_of_month else "O")
            icon = mapping[state]
            if day_num == day_of_month:
                has_today = True
                cells.append(f"[{icon}]")
            else:
                cells.append(icon)
        today_tag = "  ◀ **DZIŚ**" if has_today else ""
        rows.append(f"`T{week_num}`  {' '.join(cells)}{today_tag}")
        week_num += 1
    return (
        f"📦 **Dzień: `{day_of_month}/{total_days}`**\n"
        + "\n".join(rows)
        + "\n-# 🟩 norma ≥100% • 🟧 dziś w toku • 🟥 brak normy • ⬜ przyszłe dni • [ ] = dzisiaj"
    )


def build_top_embed(rows: list[tuple[int, int]], limit: int) -> discord.Embed:
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for idx, (uid, pts) in enumerate(rows[:limit]):
        prefix = medals[idx] if idx < 3 else f"**{idx + 1}.**"
        lines.append(f"{prefix} <@{uid}> — `{pts}` pkt")
    embed = discord.Embed(
        title=f"🏆 TOP {limit} ADMINISTRACJI — {cfg.BRAND_NAME}",
        description="\n".join(lines) or "Brak danych",
        color=discord.Color.gold(),
        timestamp=now_pl(),
    )
    embed.set_footer(text=f"Reset topki w każdą niedzielę o 23:59 | Cel: 100% • {now_pl().strftime('%d.%m.%Y %H:%M')}")
    return embed


def build_stat_embed(
    member: discord.Member,
    d_msgs: int,
    d_closed: int,
    d_pct: int,
    w_pts: int,
    rank_label: str,
    rank_note: str,
    cal: list[str],
    day_of_month: int,
    total_days: int,
) -> discord.Embed:
    now = now_pl()
    embed = discord.Embed(
        title="👑 TWOJE STATYSTYKI 👑",
        description=(
            f"**Nick:** `{member.display_name}`\n"
            f"**Ranga:** `{highest_staff_role_name(member)}`\n"
            f"Dzisiaj wysłałeś **{d_msgs}** wiadomości na ticketach\n"
            f"oraz zamknąłeś **{d_closed}** tickety!\n"
            f"Wyrobiłeś dzisiaj **{d_pct}%** normy!\n\n"
            f"🏆 Posiadasz: **{w_pts}** punktów\n"
            f"📊 Twoje miejsce w topce: **#{rank_label}**{rank_note}\n\n"
            f"📅 Kalendarz normy (reset codziennie o 00:00, topka niedziela 23:59):\n"
            f"{render_calendar_box(cal, day_of_month, total_days)}"
        ),
        color=discord.Color.green() if d_pct >= 100 else discord.Color.orange(),
        timestamp=now,
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(
        text=f"{cfg.BRAND_NAME} • Zaktualizowano: {now.strftime('%d.%m.%Y %H:%M')}",
        icon_url=member.guild.icon.url if member.guild and member.guild.icon else None,
    )
    return embed


def build_ticket_embed(
    guild: discord.Guild | None,
    author: discord.abc.User,
    cat_name: str,
    fields_summary: list[tuple[str, str]],
    claimed_by: int | None = None,
    closed_by: int | None = None,
    close_ts: int | None = None,
    cat_emoji: str = "🎫",
) -> discord.Embed:
    now = now_pl()
    if closed_by:
        color = discord.Color(cfg.TICKET_COLOR_CLOSED)
        status_text = f"🔴 **Zamknięty** przez <@{closed_by}>"
        if close_ts:
            status_text += f" • usunięcie <t:{close_ts}:R>"
    elif claimed_by:
        color = discord.Color(cfg.TICKET_COLOR_CLAIMED)
        status_text = f"🟢 **Przejęty** przez <@{claimed_by}>"
    else:
        color = discord.Color(cfg.TICKET_COLOR_OPEN)
        status_text = "🟣 **Oczekuje na administrację**"

    embed = discord.Embed(
        title=f"{cat_emoji}  {cat_name.upper()}",
        description=(
            f"╭ **Zgłoszenie w centrum pomocy {cfg.BRAND_NAME}**\n"
            f"├ **Autor:** {author.mention} (`{author.id}`)\n"
            f"├ **Status:** {status_text}\n"
            f"╰ **Utworzono:** <t:{int(now.timestamp())}:f>"
        ),
        color=color,
        timestamp=now,
    )
    embed.set_author(
        name=f"{cfg.BRAND_NAME} • SYSTEM TICKETÓW",
        icon_url=guild.icon.url if guild and guild.icon else None,
    )

    short_fields: list[tuple[str, str]] = []
    long_fields: list[tuple[str, str]] = []
    for label, value in fields_summary:
        clean_val = (value or "Brak").strip()
        if len(clean_val) > 60 or any(k in label.lower() for k in ("opis", "wyjaśnienie", "sytuac", "problem", "pytanie", "błąd", "spraw")):
            long_fields.append((label, clean_val))
        else:
            short_fields.append((label, clean_val))

    for label, value in short_fields:
        embed.add_field(name=f"▸ {label}", value=value[:1024], inline=True)

    for label, value in long_fields:
        embed.add_field(
            name=f"📝 {label}",
            value=_format_ticket_quote_block(value),
            inline=False,
        )

    embed.set_footer(
        text=f"{cfg.BRAND_NAME} • Max {cfg.MAX_TICKETS_PER_USER} tickety na osobę (usuwanie po {cfg.TICKET_CLOSE_DELAY_HOURS}h)",
        icon_url=guild.icon.url if guild and guild.icon else None,
    )
    embed.set_thumbnail(url=author.display_avatar.url)
    return embed


async def build_media_changelog_embed(conn, now: datetime.datetime) -> discord.Embed:
    c_cur = await conn.execute("SELECT event_type, COUNT(*) FROM media_changelog GROUP BY event_type")
    ev_counts = dict(await c_cur.fetchall())

    media_guild = bot.get_guild(cfg.MEDIA_GUILD_ID)
    cnt_creator = cnt_main = cnt_mini = 0
    if media_guild:
        r_creator = media_guild.get_role(cfg.ROLE_MEDIA_CREATOR)
        r_main = media_guild.get_role(cfg.ROLE_MEDIA_MAIN)
        r_mini = media_guild.get_role(cfg.ROLE_MEDIA_MINI)
        cnt_creator = len(r_creator.members) if r_creator else 0
        cnt_main = len(r_main.members) if r_main else 0
        cnt_mini = len(r_mini.members) if r_mini else 0

    embed = discord.Embed(
        title="📊 Podsumowanie dobowe — ComboHub.pl Medie",
        description=(
            f"├ Twórcy: `{cnt_creator}` • Media: `{cnt_main}` • Mini Media: `{cnt_mini}`\n"
            f"├ Podania: utworzone `{ev_counts.get('APP_OPEN', 0)}` | zamknięte `{ev_counts.get('APP_CLOSE', 0)}`\n"
            f"├ Awanse (+): `{ev_counts.get('PROMOTE', 0)}`\n"
            f"└ Degradacje (-): `{ev_counts.get('DEMOTE', 0)}`"
        ),
        color=discord.Color.purple(),
        timestamp=now,
    )
    embed.set_footer(text=f"Reset codziennie 00:00 • {now.strftime('%d.%m.%Y')}")
    return embed


async def _finalize_ticket_close(guild: discord.Guild, channel_id: int) -> None:
    lock = _get_channel_lock(channel_id)
    async with lock:
        async with _db_lock:
            async with _open_db() as conn:
                cur = await conn.execute(
                    """SELECT author_id, category_key, claimed_by, closed_by, transcript_sent
                       FROM tickets WHERE channel_id = ?""",
                    (channel_id,),
                )
                row = await cur.fetchone()
                if not row:
                    return
                author_id, cat_key, claimed_by, closed_by, transcript_sent = row

                cur_msgs = await conn.execute(
                    "SELECT username, content, created_at FROM ticket_messages WHERE channel_id = ? ORDER BY id ASC",
                    (channel_id,),
                )
                msgs = await cur_msgs.fetchall()
                cur_cnt = await conn.execute(
                    "SELECT username, COUNT(*) FROM ticket_messages WHERE channel_id = ? GROUP BY user_id",
                    (channel_id,),
                )
                counts = await cur_cnt.fetchall()

        ch = guild.get_channel(channel_id)
        if ch is None:
            try:
                ch = await guild.fetch_channel(channel_id)
            except discord.NotFound:
                ch = None
            except discord.HTTPException:
                return

        ch_name = ch.name if isinstance(ch, discord.TextChannel) else f"ticket-{channel_id}"

        if not transcript_sent:
            cat_name, _, cat_emoji, _ = _ticket_cat_meta(cat_key)
            counts_txt = "\n".join(f"• {u}: {c}" for u, c in counts) or "Brak"
            transcript = "\n".join(f"[{t}] {u}: {c}" for u, c, t in msgs)[-3200:] or "Brak wiadomości"
            author_obj = guild.get_member(author_id)
            closer_obj = guild.get_member(closed_by) if closed_by else None

            embed = discord.Embed(
                title=f"📁 Usunięto ticket (po {cfg.TICKET_CLOSE_DELAY_HOURS}h) — {ch_name}",
                description=(
                    f"**Kategoria:** {cat_emoji} `{cat_name}` (`{cat_key}`)\n"
                    f"**Autor:** <@{author_id}> (`{author_id}`)\n"
                    f"**Przejął:** {f'<@{claimed_by}>' if claimed_by else 'brak'}\n"
                    f"**Zamknął:** {f'<@{closed_by}>' if closed_by else 'brak'}\n\n"
                    f"**Licznik wiadomości:**\n{counts_txt}\n\n"
                    f"**Transkrypcja:**\n```{transcript}```"
                ),
                color=discord.Color.red(),
                timestamp=now_pl(),
            )
            if closer_obj:
                embed.set_author(name=f"Zamknął: {closer_obj.display_name}", icon_url=closer_obj.display_avatar.url)
            await send_ticket_log(guild, embed, avatar_user=author_obj or closer_obj)

            async with _db_lock:
                async with _open_db() as conn:
                    await conn.execute("UPDATE tickets SET transcript_sent = 1 WHERE channel_id = ?", (channel_id,))
                    await conn.commit()

        deleted_ok = False
        if isinstance(ch, discord.TextChannel):
            try:
                await ch.delete(reason=f"Ticket zamknięty po {cfg.TICKET_CLOSE_DELAY_HOURS}h")
                deleted_ok = True
            except discord.NotFound:
                deleted_ok = True
            except discord.Forbidden:
                print(f"[WARN] Brak uprawnień do usunięcia kanału ticketu {channel_id}")
                return
            except discord.HTTPException as exc:
                print(f"[WARN] Błąd HTTP podczas usuwania kanału ticketu {channel_id}: {exc}")
                return
        else:
            deleted_ok = True

        if deleted_ok:
            async with _db_lock:
                async with _open_db() as conn:
                    await conn.execute("DELETE FROM ticket_messages WHERE channel_id = ?", (channel_id,))
                    await conn.execute("DELETE FROM tickets WHERE channel_id = ?", (channel_id,))
                    await conn.commit()


# ---------------- KARTA PROPOZYCJI + GŁOSOWANIE ----------------
async def _handle_suggestion_vote(interaction: discord.Interaction, vote_type: str):
    if not interaction.message:
        return
    await _safe_defer(interaction, ephemeral=True)
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute(
                """SELECT id, author_name, author_avatar_url, content, created_at_str
                   FROM suggestions WHERE message_id = ?""",
                (interaction.message.id,),
            )
            s_row = await cur.fetchone()
            if not s_row:
                await _safe_followup(interaction, "❌ Nie znaleziono tej propozycji w bazie.", ephemeral=True)
                return
            s_id, author_name, avatar_url, content, created_at_str = s_row

            v_cur = await conn.execute(
                "SELECT vote FROM suggestion_votes WHERE suggestion_id = ? AND user_id = ?",
                (s_id, interaction.user.id),
            )
            existing = await v_cur.fetchone()
            if existing and existing[0] == vote_type:
                await conn.execute(
                    "DELETE FROM suggestion_votes WHERE suggestion_id = ? AND user_id = ?",
                    (s_id, interaction.user.id),
                )
                msg_feedback = "↩️ Cofnięto Twój głos."
            else:
                await conn.execute(
                    """INSERT INTO suggestion_votes (suggestion_id, user_id, vote)
                       VALUES (?, ?, ?)
                       ON CONFLICT(suggestion_id, user_id) DO UPDATE SET vote = excluded.vote""",
                    (s_id, interaction.user.id, vote_type),
                )
                msg_feedback = "✅ Zagłosowano na **TAK**!" if vote_type == "YES" else "❌ Zagłosowano na **NIE**!"

            c_cur = await conn.execute(
                """SELECT
                     SUM(CASE WHEN vote = 'YES' THEN 1 ELSE 0 END),
                     SUM(CASE WHEN vote = 'NO' THEN 1 ELSE 0 END)
                   FROM suggestion_votes WHERE suggestion_id = ?""",
                (s_id,),
            )
            counts = await c_cur.fetchone()
            yes_count = int(counts[0] or 0)
            no_count = int(counts[1] or 0)

            await conn.execute(
                "UPDATE suggestions SET yes_count = ?, no_count = ? WHERE id = ?",
                (yes_count, no_count, s_id),
            )
            await conn.commit()

    avatar_bytes = await fetch_avatar_bytes(avatar_url)
    card_buf = render_suggestion_card(
        author_name=author_name,
        content=content,
        created_at_str=created_at_str,
        yes_count=yes_count,
        no_count=no_count,
        avatar_bytes=avatar_bytes,
    )
    try:
        file = discord.File(card_buf, filename="propozycja.png")
        await interaction.message.edit(attachments=[file], view=SuggestionVoteView(yes_count, no_count))
    except discord.HTTPException:
        pass
    await _safe_followup(interaction, msg_feedback, ephemeral=True)


class SuggestionVoteView(discord.ui.View):
    def __init__(self, yes_count: int = 0, no_count: int = 0):
        super().__init__(timeout=None)
        self.yes_btn.label = f"TAK ({yes_count})"
        self.no_btn.label = f"NIE ({no_count})"

    @discord.ui.button(label="TAK (0)", style=discord.ButtonStyle.success, emoji="👍", custom_id="suggestion_vote_yes")
    async def yes_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _handle_suggestion_vote(interaction, "YES")

    @discord.ui.button(label="NIE (0)", style=discord.ButtonStyle.danger, emoji="👎", custom_id="suggestion_vote_no")
    async def no_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _handle_suggestion_vote(interaction, "NO")


async def rebalance_staff_ranks(conn, target_user_id: int, desired_rank: int):
    cur = await conn.execute("SELECT user_id, weekly_points FROM staff_stats ORDER BY weekly_points DESC, user_id ASC")
    rows = list(await cur.fetchall())
    uids = [r[0] for r in rows]
    if target_user_id not in uids:
        uids.append(target_user_id)
    uids.remove(target_user_id)
    pos = max(0, min(len(uids), desired_rank - 1))
    uids.insert(pos, target_user_id)

    pts_map = {r[0]: r[1] for r in rows}
    target_pts = pts_map.get(target_user_id, 0)
    new_pts: dict[int, int] = {}
    prev = None
    for uid in uids:
        base = target_pts if uid == target_user_id else pts_map.get(uid, 0)
        if prev is not None and base >= prev:
            base = max(0, prev - 1)
        new_pts[uid] = base
        prev = base

    for uid, pts in new_pts.items():
        await conn.execute("UPDATE staff_stats SET weekly_points = ? WHERE user_id = ?", (pts, uid))


async def _log_worker():
    assert _log_queue is not None
    recent_by_ch: dict[int, deque[float]] = {}
    while True:
        guild_id, channel_id, embed, avatar_user = await _log_queue.get()
        try:
            now_m = time.monotonic()
            backoff = _log_backoff_until.get(channel_id, 0.0)
            if now_m < backoff:
                await asyncio.sleep(min(backoff - now_m, 5.0))

            guild = bot.get_guild(guild_id)
            ch = guild.get_channel(channel_id) if guild else None
            if not isinstance(ch, discord.TextChannel):
                continue

            dq = recent_by_ch.setdefault(channel_id, deque(maxlen=4))
            if len(dq) == dq.maxlen and (time.monotonic() - dq[0]) < 2.2:
                await asyncio.sleep(2.2 - (time.monotonic() - dq[0]))

            files = build_asset_files(embed, use_logo=False, use_banner=False, avatar_user=avatar_user)
            await ch.send(embed=embed, files=files)
            recent_by_ch[channel_id].append(time.monotonic())
        except discord.HTTPException as exc:
            if exc.status == 429:
                retry_after = float(getattr(exc, "retry_after", 5.0) or 5.0)
                _log_backoff_until[channel_id] = time.monotonic() + min(retry_after + 1.0, 30.0)
        except Exception:
            pass
        finally:
            _log_queue.task_done()


def _enqueue_log(guild: discord.Guild, channel_id: int, embed: discord.Embed, avatar_user: discord.abc.User | None = None):
    global _log_queue, _log_worker_task
    if guild.id != cfg.MAIN_GUILD_ID:
        return
    if _log_queue is None:
        _log_queue = asyncio.Queue(maxsize=400)
    if _log_worker_task is None or _log_worker_task.done():
        _log_worker_task = asyncio.create_task(_log_worker())
    if _log_queue.full():
        try:
            _log_queue.get_nowait()
            _log_queue.task_done()
        except asyncio.QueueEmpty:
            pass
    try:
        _log_queue.put_nowait((guild.id, channel_id, embed, avatar_user))
    except asyncio.QueueFull:
        pass


async def send_general_log(guild: discord.Guild, embed: discord.Embed, *, avatar_user: discord.abc.User | None = None):
    _enqueue_log(guild, cfg.CH_LOGS_GENERAL, embed, avatar_user)


async def send_ticket_log(guild: discord.Guild, embed: discord.Embed, *, avatar_user: discord.abc.User | None = None):
    _enqueue_log(guild, cfg.CH_LOGS_TICKET, embed, avatar_user)


def _safe_audit_target(entry: discord.AuditLogEntry) -> tuple[int | None, str]:
    target_id = getattr(entry, "_target_id", None)
    if target_id is None:
        return (None, "")
    try:
        target = entry.target
        if target is not None:
            label = getattr(target, "mention", None) or f"`{getattr(target, 'name', target_id)}` (`{target_id}`)"
            return (target_id, label)
    except Exception:
        pass
    return (target_id, f"`{target_id}`")


async def _find_audit_entry(
    guild: discord.Guild,
    action: discord.AuditLogAction,
    target_id: int | None = None,
) -> discord.AuditLogEntry | None:
    try:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        async for entry in guild.audit_logs(limit=8, action=action):
            if (now_utc - entry.created_at).total_seconds() > 25:
                continue
            eid, _ = _safe_audit_target(entry)
            if target_id is None or eid == target_id:
                return entry
    except (discord.Forbidden, discord.HTTPException, TypeError):
        return None
    return None


def _extract_pings(message: discord.Message) -> list[str]:
    pings: list[str] = []
    if message.mention_everyone:
        pings.append("@everyone / @here")
    for u in message.mentions:
        if u.id != message.author.id:
            pings.append(f"{u.mention} (`{u.id}`)")
    for r in message.role_mentions:
        pings.append(f"{r.mention} (`{r.id}`)")
    return pings


async def _poll_audit_stream(guild: discord.Guild):
    if not cfg.LOG_AUDIT_STREAM or guild.id != cfg.MAIN_GUILD_ID:
        return
    entries: list[discord.AuditLogEntry] = []
    try:
        it = guild.audit_logs(limit=25).__aiter__()
        while True:
            try:
                entry = await it.__anext__()
                entries.append(entry)
            except StopAsyncIteration:
                break
            except TypeError:
                continue
    except (discord.Forbidden, discord.HTTPException):
        return

    if guild.id not in _audit_bootstrapped:
        for e in entries:
            eid = getattr(e, "id", None)
            if eid is not None:
                _seen_audit_ids.add(eid)
        _audit_bootstrapped.add(guild.id)
        return

    new_entries = [e for e in reversed(entries) if getattr(e, "id", None) not in _seen_audit_ids]
    for entry in new_entries:
        eid = getattr(entry, "id", None)
        if eid is not None:
            _seen_audit_ids.add(eid)
        if len(_seen_audit_ids) > 5000:
            _seen_audit_ids.clear()

        try:
            action_name = entry.action.name.lower()
            if action_name in {
                "member_role_update", "member_kick", "member_ban_add", "member_ban_remove",
                "member_move", "member_disconnect", "channel_create", "channel_delete",
                "channel_update", "overwrite_create", "overwrite_update", "overwrite_delete",
                "role_create", "role_delete", "role_update", "guild_update", "message_delete",
                "invite_create", "invite_delete",
            }:
                continue

            actor = entry.user
            _, target_txt = _safe_audit_target(entry)

            details: list[str] = []
            if entry.reason:
                details.append(f"**Powód:** `{entry.reason}`")
            if entry.changes:
                try:
                    for attr in dir(entry.changes.before):
                        if attr.startswith("_"):
                            continue
                        bv = getattr(entry.changes.before, attr, None)
                        av = getattr(entry.changes.after, attr, None)
                        if bv != av and not callable(bv):
                            details.append(f"• `{attr}`: `{bv}` → `{av}`")
                except Exception:
                    pass

            desc = (
                f"**Akcja (Dziennik zdarzeń):** `{entry.action.name}`\n"
                f"**Kto:** {actor.mention if actor else 'nieznany'}\n"
                + (f"**Cel:** {target_txt}\n" if target_txt else "")
                + ("\n".join(details[:10]) if details else "")
            )
            embed = discord.Embed(
                title=f"📒 Dziennik zdarzeń — {entry.action.name.replace('_', ' ').title()}",
                description=desc[:4000],
                color=discord.Color.dark_teal(),
                timestamp=now_pl(),
            )
            if actor:
                embed.set_author(name=f"Wykonawca: {actor.display_name}", icon_url=actor.display_avatar.url)
            await send_general_log(guild, embed)
        except Exception as exc:
            print(f"[WARN] Pominięto wpis audytu id={eid}: {exc}")


# ---------------- WERYFIKACJA ----------------
class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Zweryfikuj się", style=discord.ButtonStyle.success, custom_id="verify_btn")
    async def verify_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        role_msg = ""
        if cfg.ROLE_PLAYER:
            role = interaction.guild.get_role(cfg.ROLE_PLAYER)
            if role:
                try:
                    await interaction.user.add_roles(role, reason="Weryfikacja na serwerze")
                    role_msg = f" Otrzymałeś rangę {role.mention}."
                except discord.Forbidden:
                    role_msg = " (Nie udało się nadać rangi — sprawdź hierarchię ról bota.)"
        await _safe_reply(interaction, f"✅ Zweryfikowano na rangę **Gracz**!{role_msg}", ephemeral=True)


# ---------------- TICKETY ----------------
class BaseTicketModal(discord.ui.Modal):
    cat_key: str = "other"
    cat_name: str = "Inne"
    cat_emoji: str = "💬"

    async def create_ticket(self, interaction: discord.Interaction, fields_summary: list[tuple[str, str]]):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return
        await _safe_defer(interaction, ephemeral=True)

        total, open_cnt, closed_cnt = await _get_user_ticket_counts(guild, interaction.user.id)
        if total >= cfg.MAX_TICKETS_PER_USER:
            await _safe_followup(
                interaction,
                _format_limit_block_message(total, open_cnt, closed_cnt),
                ephemeral=True,
            )
            return

        cat_name, _, cat_emoji, cat_id = _ticket_cat_meta(self.cat_key)
        category = guild.get_channel(cat_id)

        overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_roles=True),
        }
        staff_role = guild.get_role(cfg.ROLE_STAFF_MAIN)
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        channel = await guild.create_text_channel(
            name=f"ticket-{interaction.user.name[:12]}",
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites,
        )

        async with _db_lock:
            async with _open_db() as conn:
                await conn.execute(
                    """INSERT OR REPLACE INTO tickets
                       (channel_id, author_id, category_key, claimed_by, closed, closed_by, close_at, transcript_sent)
                       VALUES (?, ?, ?, NULL, 0, NULL, NULL, 0)""",
                    (channel.id, interaction.user.id, self.cat_key),
                )
                await conn.commit()

        embed = build_ticket_embed(guild, interaction.user, cat_name, fields_summary, claimed_by=None, cat_emoji=cat_emoji)
        mention_txt = f"{interaction.user.mention} {staff_role.mention}" if staff_role else interaction.user.mention
        await channel.send(content=mention_txt, embed=embed, view=TicketControlsView())

        log_embed = discord.Embed(
            title=f"🆕 Otwarto ticket — {channel.name}",
            description=(
                f"**Kategoria:** {cat_emoji} `{cat_name}` (`{self.cat_key}`)\n"
                f"**Autor:** {interaction.user.mention} (`{interaction.user.id}`)\n"
                f"**Kanał:** {channel.mention} (`{channel.id}`)\n"
                f"**Limit autora:** `{total + 1}/{cfg.MAX_TICKETS_PER_USER}` (otwarte: `{open_cnt + 1}`, zamknięte: `{closed_cnt}`)"
            ),
            color=discord.Color.green(),
            timestamp=now_pl(),
        )
        await send_ticket_log(guild, log_embed, avatar_user=interaction.user)
        await _safe_followup(interaction, f"✅ Utworzono ticket: {channel.mention}", ephemeral=True)


class UnbanModal(BaseTicketModal, title="Niesłuszny ban"):
    cat_key, cat_name, cat_emoji = "unban", "Niesłuszny ban", "⚖️"
    nick = discord.ui.TextInput(label="Nazwa gracza", required=True, max_length=32)
    reason = discord.ui.TextInput(label="Wyjaśnij sytuację", style=discord.TextStyle.paragraph, required=True, max_length=1000)

    async def on_submit(self, interaction: discord.Interaction):
        await self.create_ticket(interaction, [("Nazwa gracza", f"`{self.nick.value}`"), ("Wyjaśnienie sytuacji", self.reason.value)])


class ReportPlayerModal(BaseTicketModal, title="Zgłoś gracza"):
    cat_key, cat_name, cat_emoji = "report", "Zgłoś gracza", "🚨"
    reporter_nick = discord.ui.TextInput(label="Twój nick (osoba zgłaszająca)", required=True, max_length=32)
    target_nick = discord.ui.TextInput(label="Nick osoby, którą zgłaszasz", required=True, max_length=32)
    situation = discord.ui.TextInput(label="Opisz sytuację", style=discord.TextStyle.paragraph, required=True, max_length=1000)
    proof = discord.ui.TextInput(label="Czy posiadasz dowód łamania regulaminu?", required=True, max_length=300)

    async def on_submit(self, interaction: discord.Interaction):
        await self.create_ticket(interaction, [
            ("Zgłaszający", f"`{self.reporter_nick.value}`"),
            ("Zgłaszany", f"`{self.target_nick.value}`"),
            ("Dowód", self.proof.value),
            ("Opis sytuacji", self.situation.value),
        ])


class BackupModal(BaseTicketModal, title="Backup"):
    cat_key, cat_name, cat_emoji = "backup", "Backup", "📦"
    nick = discord.ui.TextInput(label="Twój nick w Minecraft", required=True, max_length=32)
    recording = discord.ui.TextInput(label="Czy posiadasz nagranie?", required=True, max_length=300)
    situation = discord.ui.TextInput(label="Opisz sytuację", style=discord.TextStyle.paragraph, required=True, max_length=1000)

    async def on_submit(self, interaction: discord.Interaction):
        await self.create_ticket(interaction, [
            ("Nick", f"`{self.nick.value}`"),
            ("Nagranie", self.recording.value),
            ("Opis sytuacji", self.situation.value),
        ])


class RecruitmentModal(BaseTicketModal, title="Rekrutacja"):
    cat_key, cat_name, cat_emoji = "recruitment", "Rekrutacja", "📋"
    nick = discord.ui.TextInput(label="Twój nick w Minecraft", required=True, max_length=32)
    details = discord.ui.TextInput(label="Opisz sprawę", style=discord.TextStyle.paragraph, required=True, max_length=1000)

    async def on_submit(self, interaction: discord.Interaction):
        await self.create_ticket(interaction, [("Nick", f"`{self.nick.value}`"), ("Opis sprawy", self.details.value)])


class PasswordModal(BaseTicketModal, title="Problem z hasłem / logowaniem"):
    cat_key, cat_name, cat_emoji = "password", "Problem z hasłem / logowaniem", "🔑"
    nick = discord.ui.TextInput(label="Twój nick w Minecraft", required=True, max_length=32)
    premium = discord.ui.TextInput(label="Czy posiadasz konto premium Minecraft?", required=True, max_length=100)
    details = discord.ui.TextInput(label="Opisz problem", style=discord.TextStyle.paragraph, required=True, max_length=1000)

    async def on_submit(self, interaction: discord.Interaction):
        await self.create_ticket(interaction, [
            ("Nick", f"`{self.nick.value}`"),
            ("Premium MC", self.premium.value),
            ("Opis problemu", self.details.value),
        ])


class PaymentModal(BaseTicketModal, title="Problem z zakupem / płatnością"):
    cat_key, cat_name, cat_emoji = "payment", "Problem z zakupem / płatnością", "💳"
    nick = discord.ui.TextInput(label="Twój nick w Minecraft", required=True, max_length=32)
    details = discord.ui.TextInput(label="Opisz problem z płatnością", style=discord.TextStyle.paragraph, required=True, max_length=1000)

    async def on_submit(self, interaction: discord.Interaction):
        await self.create_ticket(interaction, [("Nick", f"`{self.nick.value}`"), ("Opis problemu", self.details.value)])


class BugModal(BaseTicketModal, title="Pytanie / Błąd"):
    cat_key, cat_name, cat_emoji = "bug", "Pytanie / Błąd", "🐛"
    nick = discord.ui.TextInput(label="Twój nick w Minecraft", required=True, max_length=32)
    details = discord.ui.TextInput(label="Zadaj pytanie lub opisz błąd", style=discord.TextStyle.paragraph, required=True, max_length=1000)
    proof = discord.ui.TextInput(label="Czy masz dowód, że błąd występuje?", required=True, max_length=300)

    async def on_submit(self, interaction: discord.Interaction):
        await self.create_ticket(interaction, [
            ("Nick", f"`{self.nick.value}`"),
            ("Dowód", self.proof.value),
            ("Pytanie / Błąd", self.details.value),
        ])


class OtherTicketModal(BaseTicketModal, title="Inne"):
    cat_key, cat_name, cat_emoji = "other", "Inne", "💬"
    nick = discord.ui.TextInput(label="Twój nick w Minecraft", required=True, max_length=32)
    details = discord.ui.TextInput(label="Opisz sprawę", style=discord.TextStyle.paragraph, required=True, max_length=1000)

    async def on_submit(self, interaction: discord.Interaction):
        await self.create_ticket(interaction, [("Nick", f"`{self.nick.value}`"), ("Opis sprawy", self.details.value)])


TICKET_MODALS = {
    "unban": UnbanModal,
    "report": ReportPlayerModal,
    "backup": BackupModal,
    "recruitment": RecruitmentModal,
    "password": PasswordModal,
    "payment": PaymentModal,
    "bug": BugModal,
    "other": OtherTicketModal,
}


class TicketControlsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def is_staff(self, member: discord.Member) -> bool:
        return any(r.id in cfg.STAFF_TICKET_CLAIMERS for r in member.roles)

    @discord.ui.button(label="Przejmij ticket", style=discord.ButtonStyle.primary, emoji="📌", custom_id="ticket_claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.user, discord.Member) or not self.is_staff(interaction.user):
            await _safe_reply(interaction, "❌ Tylko administracja może przejąć ticket.", ephemeral=True)
            return
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return

        async with _db_lock:
            async with _open_db() as conn:
                cur = await conn.execute(
                    "SELECT claimed_by, closed, author_id, category_key FROM tickets WHERE channel_id = ?",
                    (interaction.channel.id,),
                )
                row = await cur.fetchone()
                if not row or row[1]:
                    await _safe_reply(interaction, "❌ Ticket jest już zamknięty.", ephemeral=True)
                    return
                if row[0] is not None:
                    await _safe_reply(interaction, f"❌ Ticket już przejął <@{row[0]}>.", ephemeral=True)
                    return
                await conn.execute(
                    "UPDATE tickets SET claimed_by = ? WHERE channel_id = ?",
                    (interaction.user.id, interaction.channel.id),
                )
                await conn.commit()

        _, _, author_id, cat_key = row
        author_member = interaction.guild.get_member(author_id)

        overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
            interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            interaction.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_roles=True),
        }
        if author_member:
            overwrites[author_member] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        staff_role = interaction.guild.get_role(cfg.ROLE_STAFF_MAIN)
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=False)
        ticket_star = interaction.guild.get_role(cfg.ROLE_TICKET_STAR)
        if ticket_star:
            overwrites[ticket_star] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        try:
            await interaction.channel.edit(overwrites=overwrites, reason=f"Ticket przejęty przez {interaction.user}")
        except discord.HTTPException:
            pass

        button.disabled = True
        cat_name, _, cat_emoji, _ = _ticket_cat_meta(cat_key)
        if interaction.message and interaction.message.embeds:
            old_embed = interaction.message.embeds[0]
            fields = [
                (f.name.removeprefix("▸ ").removeprefix("📝 ").strip(), f.value.replace("\n> ", "\n").removeprefix("> "))
                for f in old_embed.fields
            ]
            new_embed = build_ticket_embed(
                interaction.guild,
                author_member or interaction.user,
                cat_name,
                fields,
                claimed_by=interaction.user.id,
                cat_emoji=cat_emoji,
            )
            try:
                await interaction.message.edit(embed=new_embed, view=self)
            except discord.HTTPException:
                pass
        elif interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.HTTPException:
                pass

        star_txt = f" oraz {ticket_star.mention}" if ticket_star else ""
        await _safe_reply(
            interaction,
            f"📌 Ticket przejęty przez {interaction.user.mention}. Dostęp ma autor ticketu, osoba przejmująca{star_txt}.",
            ephemeral=False,
        )

        claim_log = discord.Embed(
            title=f"📌 Przejęto ticket — {interaction.channel.name}",
            description=(
                f"**Kategoria:** {cat_emoji} `{cat_name}` (`{cat_key}`)\n"
                f"**Autor:** <@{author_id}> (`{author_id}`)\n"
                f"**Przejął:** {interaction.user.mention} (`{interaction.user.id}`)\n"
                f"**Kanał:** {interaction.channel.mention} (`{interaction.channel.id}`)\n"
                f"**Dostęp:** autor, przejmujący{f', {ticket_star.mention}' if ticket_star else ''}"
            ),
            color=discord.Color.blurple(),
            timestamp=now_pl(),
        )
        await send_ticket_log(interaction.guild, claim_log, avatar_user=author_member or interaction.user)

    @discord.ui.button(label="Zamknij ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ticket_close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.user, discord.Member) or not self.is_staff(interaction.user):
            await _safe_reply(interaction, "❌ Tylko administracja może zamknąć ticket.", ephemeral=True)
            return
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return

        if not await _safe_defer(interaction, ephemeral=False):
            return

        now = now_pl()
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        today_str = now.strftime("%Y-%m-%d")
        cur_ym = ym_key(now)
        close_dt_utc = now_utc + datetime.timedelta(hours=cfg.TICKET_CLOSE_DELAY_HOURS)
        close_ts = int(close_dt_utc.timestamp())

        async with _db_lock:
            async with _open_db() as conn:
                cur = await conn.execute(
                    "SELECT closed, author_id, category_key, claimed_by FROM tickets WHERE channel_id = ?",
                    (interaction.channel.id,),
                )
                row = await cur.fetchone()
                if not row or row[0]:
                    await _safe_followup(interaction, "ℹ️ Ten ticket jest już w trakcie zamykania lub zamknięty.", ephemeral=True)
                    return
                _, author_id, cat_key, claimed_by = row
                await conn.execute(
                    """UPDATE tickets
                       SET closed = 1, closed_by = ?, close_at = ?, transcript_sent = 0
                       WHERE channel_id = ?""",
                    (interaction.user.id, close_ts, interaction.channel.id),
                )
                await conn.execute(
                    "INSERT OR IGNORE INTO staff_stats (user_id, calendar_ym, last_reset_date, is_active) VALUES (?, ?, ?, 1)",
                    (interaction.user.id, cur_ym, today_str),
                )
                await conn.execute(
                    """UPDATE staff_stats
                       SET daily_closed = daily_closed + 1,
                           daily_norm_pct = daily_norm_pct + ?,
                           weekly_points = weekly_points + ?,
                           calendar_ym = COALESCE(NULLIF(calendar_ym, ''), ?),
                           last_reset_date = COALESCE(NULLIF(last_reset_date, ''), ?),
                           is_active = 1
                       WHERE user_id = ?""",
                    (cfg.RULES.close_norm_pct, cfg.RULES.close_points, cur_ym, today_str, interaction.user.id),
                )
                await conn.commit()

        _last_stat_hash.pop(interaction.user.id, None)
        _last_top_hash.pop(interaction.guild.id, None)
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

        cat_name, _, cat_emoji, _ = _ticket_cat_meta(cat_key)
        author_member = interaction.guild.get_member(author_id)
        if interaction.message and interaction.message.embeds:
            old_embed = interaction.message.embeds[0]
            fields = [
                (f.name.removeprefix("▸ ").removeprefix("📝 ").strip(), f.value.replace("\n> ", "\n").removeprefix("> "))
                for f in old_embed.fields
            ]
            closed_main_embed = build_ticket_embed(
                interaction.guild,
                author_member or interaction.user,
                cat_name,
                fields,
                claimed_by=claimed_by,
                closed_by=interaction.user.id,
                close_ts=close_ts,
                cat_emoji=cat_emoji,
            )
            try:
                await interaction.message.edit(embed=closed_main_embed, view=self)
            except discord.HTTPException:
                pass
        elif interaction.message:
            try:
                await interaction.message.edit(view=self)
            except discord.HTTPException:
                pass

        closed_cat = interaction.guild.get_channel(cfg.CAT_CLOSED_TICKETS)
        new_overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {}
        for target, ow in interaction.channel.overwrites.items():
            copied = discord.PermissionOverwrite(
                view_channel=ow.view_channel,
                read_message_history=True if ow.read_message_history is not False else True,
                send_messages=False,
                send_messages_in_threads=False,
                create_public_threads=False,
                create_private_threads=False,
                add_reactions=False,
            )
            new_overwrites[target] = copied
        new_overwrites[interaction.guild.default_role] = discord.PermissionOverwrite(
            view_channel=False,
            send_messages=False,
            read_message_history=True,
        )
        for role_id in cfg.STAFF_TICKET_CLAIMERS:
            role = interaction.guild.get_role(role_id)
            if role:
                existing = new_overwrites.get(role)
                new_overwrites[role] = discord.PermissionOverwrite(
                    view_channel=existing.view_channel if existing else True,
                    read_message_history=True,
                    send_messages=False,
                    send_messages_in_threads=False,
                )
        if interaction.guild.me:
            new_overwrites[interaction.guild.me] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True,
                manage_roles=True,
            )

        try:
            await interaction.channel.edit(
                category=closed_cat if isinstance(closed_cat, discord.CategoryChannel) else interaction.channel.category,
                overwrites=new_overwrites,
                sync_permissions=False,
                reason=f"Ticket zamknięty przez {interaction.user} — auto-usunięcie za {cfg.TICKET_CLOSE_DELAY_HOURS}h",
            )
        except discord.HTTPException:
            pass

        close_embed = discord.Embed(
            title=f"🔒 Ticket zamknięty przez {interaction.user.display_name}",
            description=(
                f"Ten kanał zostanie **automatycznie usunięty** <t:{close_ts}:R> (<t:{close_ts}:f>).\n"
                f"Do tego czasu ten ticket **nadal wlicza się do Twojego limitu** ({cfg.MAX_TICKETS_PER_USER} tickety)."
            ),
            color=discord.Color(cfg.TICKET_COLOR_CLOSED),
            timestamp=now,
        )
        close_embed.set_footer(text=f"{cfg.BRAND_NAME} • Auto-usuwanie po {cfg.TICKET_CLOSE_DELAY_HOURS}h")
        await interaction.channel.send(embed=close_embed)

        close_log = discord.Embed(
            title=f"🔒 Zamknięto ticket — {interaction.channel.name}",
            description=(
                f"**Zamknął:** {interaction.user.mention} (`{interaction.user.id}`)\n"
                f"**Autor:** <@{author_id}> (`{author_id}`)\n"
                f"**Kanał:** {interaction.channel.mention} (`{interaction.channel.id}`)\n"
                f"**Usunięcie:** za **{cfg.TICKET_CLOSE_DELAY_HOURS}h** (<t:{close_ts}:R>)"
            ),
            color=discord.Color.orange(),
            timestamp=now,
        )
        await send_ticket_log(interaction.guild, close_log, avatar_user=interaction.user)
        await _safe_followup(
            interaction,
            f"🔒 Ticket zamknięty. Kanał zostanie całkowicie usunięty <t:{close_ts}:R>.",
            ephemeral=True,
        )
        asyncio.create_task(_sync_guild_stats_and_top(interaction.guild, run_day_rollover=False))


class TicketSelect(discord.ui.Select):
    def __init__(self):
        options = []
        for key, meta in cfg.TICKET_CATEGORIES.items():
            if len(meta) == 4:
                name, desc, emoji, _ = meta
            else:
                name, desc, _ = meta
                emoji = "🎫"
            options.append(
                discord.SelectOption(label=name, description=desc[:95], emoji=emoji, value=key)
            )
        super().__init__(placeholder="🎫 | Wybierz kategorię ticketu...", options=options, custom_id="ticket_select")

    async def callback(self, interaction: discord.Interaction):
        if interaction.user:
            total, open_cnt, closed_cnt = await _get_user_ticket_counts(interaction.guild, interaction.user.id)
            if total >= cfg.MAX_TICKETS_PER_USER:
                await _safe_reply(
                    interaction,
                    _format_limit_block_message(total, open_cnt, closed_cnt),
                    ephemeral=True,
                )
                return
        key = self.values[0]
        modal_cls = TICKET_MODALS.get(key, OtherTicketModal)
        await _safe_send_modal(interaction, modal_cls())


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TicketSelect())


# ---------------- PODANIA NA RANGĘ ----------------
def build_media_embed(
    user: discord.abc.User,
    stage_name: str,
    mc_nick: str,
    social_link: str,
    frequency: str,
    extra_info: str,
) -> discord.Embed:
    embed = discord.Embed(
        title=f"🎬 Podanie na rangę medialną — {user.display_name}",
        description=(
            f"**Etap:** `{stage_name}`\n\n"
            f"1️⃣ **Link do kanału:** {social_link}\n"
            f"2️⃣ **Jakie masz statystyki?** {frequency}\n"
            f"3️⃣ **Nick w Minecraft:** `{mc_nick}`\n"
            f"4️⃣ **Częstotliwość filmów/shortsów oraz live/streamów:**\n{extra_info}"
        ),
        color=discord.Color.purple(),
        timestamp=now_pl(),
    )
    embed.set_thumbnail(url=user.display_avatar.url)
    return embed


async def _resolve_media_message(interaction: discord.Interaction, message_id: int | None) -> discord.Message | None:
    if interaction.message:
        return interaction.message
    if message_id and isinstance(interaction.channel, discord.TextChannel):
        try:
            return await interaction.channel.fetch_message(message_id)
        except discord.HTTPException:
            return None
    return None


class MediaAppModal(discord.ui.Modal, title="Podanie na rangę medialną"):
    mc_nick = discord.ui.TextInput(label="Nick w Minecraft", required=True, max_length=32)
    social_link = discord.ui.TextInput(label="Link do kanału (YT / TikTok / Twitch)", required=True, max_length=200)
    frequency = discord.ui.TextInput(label="Jakie masz statystyki?", required=True, max_length=200)
    about = discord.ui.TextInput(
        label="Jak często filmy/shortsy oraz live/streamy?",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=1000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return
        if not await _safe_defer(interaction, ephemeral=True):
            return

        stage_name, cat_id, _ = cfg.MEDIA_STAGES[0]
        cat = guild.get_channel(cat_id)
        safe_nick = "".join(c for c in self.mc_nick.value.lower() if c.isalnum() or c in "_-")[:18] or interaction.user.name[:12]

        overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_roles=True),
        }
        media_staff = guild.get_role(cfg.ROLE_MEDIA_STAFF)
        if media_staff:
            overwrites[media_staff] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        ch = await guild.create_text_channel(
            name=f"podanie-{safe_nick}",
            category=cat if isinstance(cat, discord.CategoryChannel) else None,
            overwrites=overwrites,
        )
        embed = build_media_embed(interaction.user, stage_name, self.mc_nick.value, self.social_link.value, self.frequency.value, self.about.value)
        msg = await ch.send(content=interaction.user.mention, embed=embed, view=MediaAppView())

        async with _db_lock:
            async with _open_db() as conn:
                await conn.execute(
                    """INSERT INTO media_applications
                       (user_id, channel_id, message_id, stage_index, mc_nick, social_link, frequency, extra_info, status)
                       VALUES (?, ?, ?, 0, ?, ?, ?, ?, 'OPEN')""",
                    (interaction.user.id, ch.id, msg.id, self.mc_nick.value, self.social_link.value, self.frequency.value, self.about.value),
                )
                await conn.execute("INSERT INTO media_changelog (event_type, detail) VALUES ('APP_OPEN', ?)", (interaction.user.name,))
                await conn.commit()

        await _safe_followup(interaction, f"✅ Złożono podanie na rangę medialną: {ch.mention}", ephemeral=True)


class MediaEditModal(discord.ui.Modal, title="Edytuj podanie na rangę medialną"):
    def __init__(self, message_id: int | None, mc_nick: str, social_link: str, frequency: str, extra_info: str):
        super().__init__()
        self.message_id = message_id
        self.mc_nick = discord.ui.TextInput(label="Nick w Minecraft", default=mc_nick, required=True, max_length=32)
        self.social_link = discord.ui.TextInput(label="Link do kanału", default=social_link, required=True, max_length=200)
        self.frequency = discord.ui.TextInput(label="Jakie masz statystyki?", default=frequency, required=True, max_length=200)
        self.extra_info = discord.ui.TextInput(
            label="Jak często filmy/shortsy oraz live/streamy?",
            style=discord.TextStyle.paragraph,
            default=extra_info,
            required=True,
            max_length=1000,
        )
        for item in (self.mc_nick, self.social_link, self.frequency, self.extra_info):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.channel:
            return
        if not await _safe_defer(interaction, ephemeral=True):
            return
        async with _db_lock:
            async with _open_db() as conn:
                cur = await conn.execute(
                    "SELECT user_id, stage_index FROM media_applications WHERE channel_id = ?",
                    (interaction.channel.id,),
                )
                row = await cur.fetchone()
                if not row:
                    await _safe_followup(interaction, "❌ Nie znaleziono podania w bazie.", ephemeral=True)
                    return
                user_id, stage_idx = row
                await conn.execute(
                    """UPDATE media_applications
                       SET mc_nick = ?, social_link = ?, frequency = ?, extra_info = ?
                       WHERE channel_id = ?""",
                    (self.mc_nick.value, self.social_link.value, self.frequency.value, self.extra_info.value, interaction.channel.id),
                )
                await conn.commit()

        applicant = interaction.guild.get_member(user_id) if interaction.guild else None
        target_user = applicant or interaction.user
        embed = build_media_embed(
            target_user,
            cfg.MEDIA_STAGES[stage_idx][0],
            self.mc_nick.value,
            self.social_link.value,
            self.frequency.value,
            self.extra_info.value,
        )
        msg = await _resolve_media_message(interaction, self.message_id)
        if msg:
            try:
                await msg.edit(embed=embed, view=MediaAppView())
            except discord.HTTPException:
                pass
        await _safe_followup(interaction, "✅ Zaktualizowano podanie.", ephemeral=True)


class MediaAppView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def is_media_staff(self, member: discord.Member) -> bool:
        return any(r.id == cfg.ROLE_MEDIA_STAFF for r in member.roles)

    @discord.ui.button(label="Edytuj", style=discord.ButtonStyle.secondary, custom_id="media_edit")
    async def edit_app(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.channel:
            return
        async with _db_lock:
            async with _open_db() as conn:
                cur = await conn.execute(
                    "SELECT user_id, message_id, mc_nick, social_link, frequency, extra_info FROM media_applications WHERE channel_id = ?",
                    (interaction.channel.id,),
                )
                row = await cur.fetchone()
        if not row:
            await _safe_reply(interaction, "❌ Nie znaleziono podania.", ephemeral=True)
            return
        uid, msg_id, nick, link, freq, info = row
        is_staff = isinstance(interaction.user, discord.Member) and self.is_media_staff(interaction.user)
        if interaction.user.id != uid and not is_staff:
            await _safe_reply(interaction, "❌ Możesz edytować tylko własne podanie.", ephemeral=True)
            return
        await _safe_send_modal(interaction, MediaEditModal(msg_id, nick, link, freq, info))

    async def _shift_stage(self, interaction: discord.Interaction, delta: int):
        if not isinstance(interaction.user, discord.Member) or not self.is_media_staff(interaction.user):
            await _safe_reply(interaction, "❌ Tylko Administracja Media może zarządzać podaniami.", ephemeral=True)
            return
        if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
            return
        if not await _safe_defer(interaction, ephemeral=False):
            return

        lock = _get_channel_lock(interaction.channel.id)
        async with lock:
            async with _db_lock:
                async with _open_db() as conn:
                    cur = await conn.execute(
                        "SELECT user_id, message_id, stage_index, mc_nick, social_link, frequency, extra_info FROM media_applications WHERE channel_id = ?",
                        (interaction.channel.id,),
                    )
                    row = await cur.fetchone()
                    if not row:
                        await _safe_followup(interaction, "❌ Nie znaleziono podania w bazie.", ephemeral=False)
                        return
                    user_id, msg_id, stage_idx, nick, link, freq, info = row
                    new_idx = max(0, min(len(cfg.MEDIA_STAGES) - 1, stage_idx + delta))
                    stage_name, cat_id, role_id = cfg.MEDIA_STAGES[new_idx]

                    role_warn = ""
                    member = interaction.guild.get_member(user_id)
                    if member is None:
                        try:
                            member = await interaction.guild.fetch_member(user_id)
                        except discord.HTTPException:
                            member = None

                    if member:
                        try:
                            member_role_ids = {r.id for r in member.roles}
                            to_remove = [
                                interaction.guild.get_role(r_id)
                                for _, _, r_id in cfg.MEDIA_STAGES
                                if r_id and r_id != role_id and r_id in member_role_ids
                            ]
                            if to_remove:
                                await member.remove_roles(*[r for r in to_remove if r], reason="Zmiana etapu podania")
                            if role_id:
                                target_role = interaction.guild.get_role(role_id)
                                if target_role and target_role.id not in member_role_ids:
                                    await member.add_roles(target_role, reason="Zmiana etapu podania")
                        except discord.Forbidden:
                            role_warn = " (Brak uprawnień do zmiany ról — przesuń rolę bota wyżej w ustawieniach serwera.)"

                    safe_nick = "".join(c for c in nick.lower() if c.isalnum() or c in "_-")[:18] or (member.name[:12] if member else "gracz")
                    new_name = f"podanie-{safe_nick}" if new_idx == 0 else f"{stage_name.lower().replace(' ', '-')}-{safe_nick}"

                    cat = interaction.guild.get_channel(cat_id)
                    ch_warn = ""
                    now_ts = time.monotonic()
                    cooldown_until = _channel_rename_cooldown.get(interaction.channel.id, 0.0)

                    try:
                        if isinstance(cat, discord.CategoryChannel) and interaction.channel.category_id != cat.id:
                            await interaction.channel.edit(category=cat, sync_permissions=False, reason="Zmiana kategorii podania")
                        if (
                            new_idx > 0
                            and interaction.channel.name.startswith("podanie-")
                            and interaction.channel.name != new_name
                            and now_ts >= cooldown_until
                        ):
                            _channel_rename_cooldown[interaction.channel.id] = now_ts + 610.0
                            await interaction.channel.edit(name=new_name, reason="Zmiana nazwy etapu podania")
                    except discord.HTTPException as exc:
                        if exc.status == 429:
                            _channel_rename_cooldown[interaction.channel.id] = now_ts + 610.0
                            ch_warn = " (Discord rate-limit na kanał — odczekaj chwilę przed kolejną zmianą.)"
                        elif exc.status == 403:
                            ch_warn = " (Brak uprawnień do przenoszenia kanałów.)"
                        else:
                            ch_warn = f" (Błąd Discord API: {exc.status}.)"

                    await conn.execute("UPDATE media_applications SET stage_index = ? WHERE channel_id = ?", (new_idx, interaction.channel.id))
                    ev = "PROMOTE" if delta > 0 else "DEMOTE"
                    await conn.execute("INSERT INTO media_changelog (event_type, detail) VALUES (?, ?)", (ev, stage_name))
                    await conn.commit()

        target_user = member or interaction.user
        embed = build_media_embed(target_user, stage_name, nick, link, freq, info)
        msg = await _resolve_media_message(interaction, msg_id)
        if msg:
            try:
                await msg.edit(embed=embed, view=MediaAppView())
            except discord.HTTPException:
                pass
        await _safe_followup(interaction, f"✅ Zmieniono etap na **{stage_name}**.{role_warn}{ch_warn}", ephemeral=False)

    @discord.ui.button(label="Awans", style=discord.ButtonStyle.success, custom_id="media_promote")
    async def promote(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._shift_stage(interaction, 1)

    @discord.ui.button(label="Degrad", style=discord.ButtonStyle.secondary, custom_id="media_demote")
    async def demote(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._shift_stage(interaction, -1)

    @discord.ui.button(label="Zamknij", style=discord.ButtonStyle.danger, custom_id="media_close")
    async def close_app(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.user, discord.Member) or not self.is_media_staff(interaction.user):
            await _safe_reply(interaction, "❌ Tylko Administracja Media może zamknąć podanie.", ephemeral=True)
            return
        if not isinstance(interaction.channel, discord.TextChannel):
            return
        await _safe_reply(interaction, "🔒 Zamykam podanie...", ephemeral=False)
        async with _db_lock:
            async with _open_db() as conn:
                await conn.execute("UPDATE media_applications SET status = 'CLOSED' WHERE channel_id = ?", (interaction.channel.id,))
                await conn.execute("INSERT INTO media_changelog (event_type, detail) VALUES ('APP_CLOSE', ?)", (interaction.channel.name,))
                await conn.commit()
        await asyncio.sleep(3)
        try:
            await interaction.channel.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass


class MediaPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Złóż podanie na rangę medialną",
        style=discord.ButtonStyle.primary,
        custom_id="media_apply_btn",
    )
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _safe_send_modal(interaction, MediaAppModal())


# ---------------- MODALE DO /OGLOSZENIA I /ZMIANY ----------------
class OgloszenieModal(discord.ui.Modal, title="Nowe ogłoszenie — ComboHub.pl"):
    tytul = discord.ui.TextInput(label="Tytuł ogłoszenia", required=True, max_length=120)
    tresc = discord.ui.TextInput(label="Treść główna", style=discord.TextStyle.paragraph, required=True, max_length=1500)
    punkty = discord.ui.TextInput(label="Punkty / wymagania (rozdzielone ;)", required=False, max_length=900)
    podpunkty = discord.ui.TextInput(label="Zasady / uwagi (rozdzielone ;)", required=False, max_length=900)
    opcje = discord.ui.TextInput(
        label="kolor|czcionka|baner|ping(@everyone/brak)",
        default="purple|normal|tak|brak",
        required=False,
        max_length=80,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not isinstance(interaction.channel, discord.TextChannel):
            return
        meta = [p.strip() for p in (self.opcje.value or "").split("|")]
        kolor = meta[0] if len(meta) > 0 and meta[0] else "purple"
        czcionka = meta[1] if len(meta) > 1 and meta[1] else "normal"
        baner = (meta[2].lower() in ("tak", "true", "1", "yes")) if len(meta) > 2 else True
        ping = meta[3] if len(meta) > 3 and meta[3].lower() not in ("brak", "none", "") else ""

        parts = [style_text(self.tresc.value.strip(), czcionka)]
        if self.punkty.value.strip():
            pts = "\n".join(f"→ {style_text(p.strip(), czcionka)}" for p in self.punkty.value.split(";") if p.strip())
            parts.append(f"\n**Wymagania / punkty:**\n{pts}")
        if self.podpunkty.value.strip():
            sub = "\n".join(f"• {style_text(p.strip(), czcionka)}" for p in self.podpunkty.value.split(";") if p.strip())
            parts.append(f"\n**Ważne zasady:**\n{sub}")

        embed = discord.Embed(
            title=self.tytul.value.strip(),
            description="\n".join(parts),
            color=parse_color(kolor),
            timestamp=now_pl(),
        )
        embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
        embed.set_footer(text=f"{cfg.BRAND_NAME} • {now_pl().strftime('%d.%m.%Y %H:%M')}")
        files = build_asset_files(embed, use_logo=True, use_banner=baner)
        allowed = discord.AllowedMentions(everyone=True, roles=True, users=True)
        await interaction.channel.send(content=ping or None, embed=embed, files=files, allowed_mentions=allowed)
        await _safe_reply(interaction, "✅ Opublikowano ogłoszenie.", ephemeral=True)


class ZmianyModal(discord.ui.Modal, title="Nowe zmiany na serwerze"):
    lista = discord.ui.TextInput(
        label="Lista zmian (każda w nowej linii)",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=2000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        ch = (interaction.guild.get_channel(cfg.CH_CHANGES) if interaction.guild else None) or interaction.channel
        if not isinstance(ch, discord.TextChannel):
            return
        formatted = "\n".join(f"• {line.strip()}" for line in self.lista.value.splitlines() if line.strip())
        embed = discord.Embed(
            title="🛠️ Zmiany na serwerze",
            description=formatted or "Brak zmian",
            color=discord.Color.purple(),
            timestamp=now_pl(),
        )
        embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
        embed.set_footer(text=f"{cfg.BRAND_NAME} • {now_pl().strftime('%d.%m.%y %H:%M')}")
        files = build_asset_files(embed, use_logo=True, use_banner=False)
        await ch.send(embed=embed, files=files)
        await _safe_reply(interaction, "✅ Wysłano zmiany.", ephemeral=True)


# ---------------- GUI EDYCJI STATYSTYK ----------------
async def _fetch_staff_stat_row(user_id: int):
    now = now_pl()
    today_str = now.strftime("%Y-%m-%d")
    cur_ym = ym_key(now)
    total_days = days_in_month(now.year, now.month)
    async with _db_lock:
        async with _open_db() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO staff_stats (user_id, calendar_ym, last_reset_date, is_active) VALUES (?, ?, ?, 1)",
                (user_id, cur_ym, today_str),
            )
            cur = await conn.execute(
                """SELECT channel_id, message_id, daily_msgs, daily_closed, daily_norm_pct, weekly_points, calendar_json, calendar_ym, last_reset_date
                   FROM staff_stats WHERE user_id = ?""",
                (user_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
    if not row:
        cal = ["W"] * total_days
        cal[now.day - 1] = "O"
        return {
            "channel_id": None,
            "message_id": None,
            "daily_msgs": 0,
            "daily_closed": 0,
            "daily_norm_pct": 0,
            "weekly_points": 0,
            "calendar": cal,
            "total_days": total_days,
            "last_reset_date": today_str,
        }
    ch_id, msg_id, d_msgs, d_closed, d_pct, w_pts, cal_json, cal_ym, last_reset = row
    if cal_ym != cur_ym:
        cal = ["W"] * total_days
        cal[now.day - 1] = "O"
    else:
        cal = _normalize_calendar(cal_json, total_days)
    return {
        "channel_id": ch_id,
        "message_id": msg_id,
        "daily_msgs": d_msgs,
        "daily_closed": d_closed,
        "daily_norm_pct": d_pct,
        "weekly_points": w_pts,
        "calendar": cal,
        "total_days": total_days,
        "last_reset_date": last_reset or today_str,
    }


async def _get_staff_rank(user_id: int) -> tuple[int, int]:
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute("SELECT user_id FROM staff_stats WHERE is_active = 1 ORDER BY weekly_points DESC, user_id ASC")
            rows = [r[0] for r in await cur.fetchall()]
    if user_id not in rows:
        return (len(rows) + 1, max(1, len(rows) + 1))
    return (rows.index(user_id) + 1, len(rows))


def build_staty_gui_embed(guild: discord.Guild | None, target: discord.Member, data: dict, rank: int, total: int) -> discord.Embed:
    now = now_pl()
    total_days = data.get("total_days", days_in_month(now.year, now.month))
    day_idx = max(0, min(total_days - 1, now.day - 1))
    today_state = data["calendar"][day_idx]
    embed = discord.Embed(
        title=f"🎛️ Panel edycji statystyk — {target.display_name}",
        description=(
            f"**Administrator:** {target.mention} (`{target.id}`)\n"
            f"**Ranga:** `{highest_staff_role_name(target)}`\n"
            f"**Pozycja w topce:** `#{rank}` / `{total}`\n\n"
            f"• Wiadomości dzisiaj: **`{data['daily_msgs']}`**\n"
            f"• Zamknięte tickety dzisiaj: **`{data['daily_closed']}`**\n"
            f"• Norma dzisiaj: **`{data['daily_norm_pct']}%`**\n"
            f"• Punkty tygodniowe: **`{data['weekly_points']}`**\n"
            f"• Dzisiejszy dzień (`{now.day}/{total_days}`): **`{today_state}`**\n\n"
            f"{render_calendar_box(data['calendar'], now.day, total_days)}"
        ),
        color=discord.Color.blurple(),
        timestamp=now,
    )
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.set_footer(text="Każda zmiana automatycznie przelicza normę, punkty i topkę")
    return embed


class StatyFieldValueModal(discord.ui.Modal):
    def __init__(self, panel_view: "StatyEditorView", field: str, mode: str, label: str, current_val: str):
        super().__init__(title=f"{mode.upper()} — {label}"[:45])
        self.panel_view = panel_view
        self.field = field
        self.mode = mode
        self.value_input = discord.ui.TextInput(
            label=label[:45],
            default=current_val[:100],
            required=True,
            max_length=100,
        )
        self.add_item(self.value_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.value_input.value.strip()
        target_id = self.panel_view.target.id
        now = now_pl()
        today_str = now.strftime("%Y-%m-%d")
        cur_ym = ym_key(now)
        total_days = days_in_month(now.year, now.month)

        if self.field == "calendar":
            async with _db_lock:
                async with _open_db() as conn:
                    cur = await conn.execute("SELECT calendar_json, calendar_ym FROM staff_stats WHERE user_id = ?", (target_id,))
                    row = await cur.fetchone()
                    cal = ["W"] * total_days if (not row or row[1] != cur_ym) else _normalize_calendar(row[0], total_days)
                    up = raw.upper()
                    if ":" in up:
                        d_s, st_s = [x.strip() for x in up.split(":", 1)]
                        if not d_s.isdigit() or st_s not in {"G", "R", "O", "W"}:
                            await _safe_reply(interaction, "❌ Format: `dzien:stan` (np. `27:G`).", ephemeral=True)
                            return
                        cal[max(0, min(total_days - 1, int(d_s) - 1))] = st_s
                    elif len(up) == total_days and set(up) <= {"G", "R", "O", "W"}:
                        cal = list(up)
                    else:
                        await _safe_reply(interaction, f"❌ Podaj `dzien:stan` lub {total_days} znaków G/R/O/W.", ephemeral=True)
                        return
                    await conn.execute(
                        "UPDATE staff_stats SET calendar_json = ?, calendar_ym = ? WHERE user_id = ?",
                        (json.dumps(cal), cur_ym, target_id),
                    )
                    await conn.commit()
            _last_stat_hash.pop(target_id, None)
            _last_top_hash.pop(interaction.guild.id if interaction.guild else 0, None)
            if interaction.guild:
                await _sync_guild_stats_and_top(interaction.guild, run_day_rollover=False)
            await self.panel_view.refresh_panel(interaction)
            return

        try:
            num = int(raw)
        except ValueError:
            await _safe_reply(interaction, "❌ Podaj poprawną liczbę całkowitą.", ephemeral=True)
            return

        async with _db_lock:
            async with _open_db() as conn:
                await conn.execute(
                    "INSERT OR IGNORE INTO staff_stats (user_id, calendar_ym, last_reset_date, is_active) VALUES (?, ?, ?, 1)",
                    (target_id, cur_ym, today_str),
                )
                if self.field == "rank":
                    await rebalance_staff_ranks(conn, target_id, max(1, num))
                else:
                    cur = await conn.execute(
                        "SELECT daily_msgs, daily_closed, daily_norm_pct, weekly_points FROM staff_stats WHERE user_id = ?",
                        (target_id,),
                    )
                    row = await cur.fetchone()
                    d_msgs, d_closed, d_pct, w_pts = row if row else (0, 0, 0, 0)

                    if self.field == "daily_msgs":
                        new_msgs = max(0, d_msgs + num if self.mode == "add" else num)
                        delta_msgs = new_msgs - d_msgs
                        new_pct = max(0, d_pct + delta_msgs * cfg.RULES.msg_norm_pct)
                        new_pts = max(0, w_pts + delta_msgs * cfg.RULES.msg_points)
                        await conn.execute(
                            "UPDATE staff_stats SET daily_msgs = ?, daily_norm_pct = ?, weekly_points = ? WHERE user_id = ?",
                            (new_msgs, new_pct, new_pts, target_id),
                        )
                    elif self.field == "daily_closed":
                        new_closed = max(0, d_closed + num if self.mode == "add" else num)
                        delta_closed = new_closed - d_closed
                        new_pct = max(0, d_pct + delta_closed * cfg.RULES.close_norm_pct)
                        new_pts = max(0, w_pts + delta_closed * cfg.RULES.close_points)
                        await conn.execute(
                            "UPDATE staff_stats SET daily_closed = ?, daily_norm_pct = ?, weekly_points = ? WHERE user_id = ?",
                            (new_closed, new_pct, new_pts, target_id),
                        )
                    elif self.field == "daily_norm_pct":
                        new_pct = max(0, d_pct + num if self.mode == "add" else num)
                        await conn.execute("UPDATE staff_stats SET daily_norm_pct = ? WHERE user_id = ?", (new_pct, target_id))
                    elif self.field == "weekly_points":
                        new_pts = max(0, w_pts + num if self.mode == "add" else num)
                        await conn.execute("UPDATE staff_stats SET weekly_points = ? WHERE user_id = ?", (new_pts, target_id))
                await conn.commit()

        _last_stat_hash.pop(target_id, None)
        if interaction.guild:
            _last_top_hash.pop(interaction.guild.id, None)
            await _sync_guild_stats_and_top(interaction.guild, run_day_rollover=False)
        await self.panel_view.refresh_panel(interaction)


class StatyActionSelect(discord.ui.Select):
    def __init__(self, panel_view: "StatyEditorView"):
        self.panel_view = panel_view
        options = [
            discord.SelectOption(label="Ustaw wiadomości (auto % i pkt)", value="set:daily_msgs", emoji="💬"),
            discord.SelectOption(label="Dodaj wiadomości (auto % i pkt)", value="add:daily_msgs", emoji="➕"),
            discord.SelectOption(label="Ustaw zamknięte tickety (auto % i pkt)", value="set:daily_closed", emoji="🎫"),
            discord.SelectOption(label="Dodaj tickety (auto % i pkt)", value="add:daily_closed", emoji="🎟️"),
            discord.SelectOption(label="Ustaw normę %", value="set:daily_norm_pct", emoji="📈"),
            discord.SelectOption(label="Dodaj normę %", value="add:daily_norm_pct", emoji="📊"),
            discord.SelectOption(label="Ustaw punkty tygodniowe", value="set:weekly_points", emoji="🏆"),
            discord.SelectOption(label="Dodaj punkty", value="add:weekly_points", emoji="⭐"),
            discord.SelectOption(label="Zmień miejsce w topce", value="set:rank", emoji="🥇"),
            discord.SelectOption(label="Edytuj kalendarz (dzień:stan/miesiąc)", value="set:calendar", emoji="📅"),
        ]
        super().__init__(placeholder="Wybierz parametr do zmiany...", options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        mode, field = self.values[0].split(":", 1)
        data = await _fetch_staff_stat_row(self.panel_view.target.id)
        rank, _ = await _get_staff_rank(self.panel_view.target.id)
        now = now_pl()
        total_days = data.get("total_days", days_in_month(now.year, now.month))
        day_idx = max(0, min(total_days - 1, now.day - 1))

        labels = {
            "daily_msgs": ("Wiadomości dzisiaj", str(data["daily_msgs"])),
            "daily_closed": ("Zamknięte tickety dzisiaj", str(data["daily_closed"])),
            "daily_norm_pct": ("Norma % dzisiaj", str(data["daily_norm_pct"])),
            "weekly_points": ("Punkty tygodniowe", str(data["weekly_points"])),
            "rank": ("Miejsce w topce (1, 2, 3...)", str(rank)),
            "calendar": (f"Kalendarz (27:G lub {total_days} znaków)", f"{now.day}:{data['calendar'][day_idx]}"),
        }
        lbl, default_val = labels[field]
        if mode == "add":
            default_val = "10" if field != "weekly_points" else "20"
        await _safe_send_modal(interaction, StatyFieldValueModal(self.panel_view, field, mode, lbl, default_val))


class StatyEditorView(discord.ui.View):
    def __init__(self, target: discord.Member):
        super().__init__(timeout=300)
        self.target = target
        self.add_item(StatyActionSelect(self))

    async def refresh_panel(self, interaction: discord.Interaction):
        data = await _fetch_staff_stat_row(self.target.id)
        rank, total = await _get_staff_rank(self.target.id)
        embed = build_staty_gui_embed(interaction.guild, self.target, data, rank, total)
        await _safe_edit_panel(interaction, embed, self)

    async def _set_day_cal(self, interaction: discord.Interaction, day_offset: int, state: str):
        now = now_pl()
        total_days = days_in_month(now.year, now.month)
        cur_ym = ym_key(now)
        day_idx = max(0, min(total_days - 1, (now.day - 1) + day_offset))
        async with _db_lock:
            async with _open_db() as conn:
                cur = await conn.execute("SELECT calendar_json, calendar_ym FROM staff_stats WHERE user_id = ?", (self.target.id,))
                row = await cur.fetchone()
                cal = ["W"] * total_days if (not row or row[1] != cur_ym) else _normalize_calendar(row[0], total_days)
                cal[day_idx] = state
                await conn.execute(
                    "UPDATE staff_stats SET calendar_json = ?, calendar_ym = ? WHERE user_id = ?",
                    (json.dumps(cal), cur_ym, self.target.id),
                )
                await conn.commit()
        _last_stat_hash.pop(self.target.id, None)
        if interaction.guild:
            _last_top_hash.pop(interaction.guild.id, None)
            await _sync_guild_stats_and_top(interaction.guild, run_day_rollover=False)
        await self.refresh_panel(interaction)

    @discord.ui.button(label="Dziś 🟩", style=discord.ButtonStyle.success, row=1)
    async def cal_g(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_day_cal(interaction, 0, "G")

    @discord.ui.button(label="Dziś 🟧", style=discord.ButtonStyle.secondary, row=1)
    async def cal_o(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_day_cal(interaction, 0, "O")

    @discord.ui.button(label="Dziś 🟥", style=discord.ButtonStyle.danger, row=1)
    async def cal_r(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_day_cal(interaction, 0, "R")

    @discord.ui.button(label="Wczoraj 🟩", style=discord.ButtonStyle.success, row=2)
    async def prev_g(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_day_cal(interaction, -1, "G")

    @discord.ui.button(label="Wczoraj 🟥", style=discord.ButtonStyle.danger, row=2)
    async def prev_r(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_day_cal(interaction, -1, "R")

    @discord.ui.button(label="Wyzeruj dzień", style=discord.ButtonStyle.secondary, row=3)
    async def reset_day(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with _db_lock:
            async with _open_db() as conn:
                await conn.execute(
                    "UPDATE staff_stats SET daily_msgs = 0, daily_closed = 0, daily_norm_pct = 0 WHERE user_id = ?",
                    (self.target.id,),
                )
                await conn.commit()
        _last_stat_hash.pop(self.target.id, None)
        if interaction.guild:
            _last_top_hash.pop(interaction.guild.id, None)
            await _sync_guild_stats_and_top(interaction.guild, run_day_rollover=False)
        await self.refresh_panel(interaction)

    @discord.ui.button(label="Wyzeruj pkt tyg.", style=discord.ButtonStyle.secondary, row=3)
    async def reset_week(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with _db_lock:
            async with _open_db() as conn:
                await conn.execute("UPDATE staff_stats SET weekly_points = 0 WHERE user_id = ?", (self.target.id,))
                await conn.commit()
        _last_stat_hash.pop(self.target.id, None)
        if interaction.guild:
            _last_top_hash.pop(interaction.guild.id, None)
            await _sync_guild_stats_and_top(interaction.guild, run_day_rollover=False)
        await self.refresh_panel(interaction)

    @discord.ui.button(label="Sync topki i staty", style=discord.ButtonStyle.primary, row=3)
    async def force_sync(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _safe_defer(interaction, ephemeral=True)
        _last_stat_hash.clear()
        _last_top_hash.clear()
        await _run_sync_once()
        await self.refresh_panel(interaction)


# ---------------- STATYSTYKI ADMINISTRACJI ----------------
async def _send_initial_staff_stat_embed(guild: discord.Guild, member: discord.Member, ch: discord.TextChannel):
    now = now_pl()
    today_str = now.strftime("%Y-%m-%d")
    cur_ym = ym_key(now)
    total_days = days_in_month(now.year, now.month)
    day_idx = max(0, min(total_days - 1, now.day - 1))

    async with _db_lock:
        async with _open_db() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO staff_stats (user_id, calendar_ym, last_reset_date, is_active) VALUES (?, ?, ?, 1)",
                (member.id, cur_ym, today_str),
            )
            cur = await conn.execute(
                """SELECT daily_msgs, daily_closed, daily_norm_pct, weekly_points, calendar_json, calendar_ym
                   FROM staff_stats WHERE user_id = ?""",
                (member.id,),
            )
            row = await cur.fetchone()
            d_msgs, d_closed, d_pct, w_pts, cal_json, cal_ym = row or (0, 0, 0, 0, None, cur_ym)
            cal = ["W"] * total_days if (cal_ym and cal_ym != cur_ym) else _normalize_calendar(cal_json, total_days)
            cal[day_idx] = _day_state_during_day(d_pct, cal[day_idx])

            rank_cur = await conn.execute("SELECT user_id FROM staff_stats WHERE is_active = 1 ORDER BY weekly_points DESC, user_id ASC")
            order_ids = [r[0] for r in await rank_cur.fetchall()]
            rank_pos = order_ids.index(member.id) + 1 if member.id in order_ids else len(order_ids) + 1

            embed = build_stat_embed(
                member, d_msgs, d_closed, d_pct, w_pts,
                str(rank_pos), "", cal, now.day, total_days,
            )
            msg = await ch.send(embed=embed)
            _last_stat_hash[member.id] = _embed_signature(embed)
            await conn.execute(
                """UPDATE staff_stats
                   SET channel_id = ?, message_id = ?, calendar_json = ?, calendar_ym = ?, last_reset_date = ?, is_active = 1
                   WHERE user_id = ?""",
                (ch.id, msg.id, json.dumps(cal), cur_ym, today_str, member.id),
            )
            await conn.commit()


async def ensure_staff_stat_channel(member: discord.Member):
    guild = member.guild
    cat = guild.get_channel(cfg.CAT_ADMIN_STATS)
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, manage_channels=True, send_messages=True),
    }
    for rid in cfg.STAFF_STAT_VIEWERS:
        role = guild.get_role(rid)
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, read_message_history=True)

    now = now_pl()
    created_new = False
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute("SELECT channel_id FROM staff_stats WHERE user_id = ?", (member.id,))
            row = await cur.fetchone()
            ch = guild.get_channel(row[0]) if row and row[0] else None
            if not isinstance(ch, discord.TextChannel):
                ch = await guild.create_text_channel(
                    name=f"staty-{member.name[:16]}",
                    category=cat if isinstance(cat, discord.CategoryChannel) else None,
                    overwrites=overwrites,
                )
                await conn.execute(
                    "INSERT OR IGNORE INTO staff_stats (user_id, calendar_ym, last_reset_date, is_active) VALUES (?, ?, ?, 1)",
                    (member.id, ym_key(now), now.strftime("%Y-%m-%d")),
                )
                await conn.execute(
                    "UPDATE staff_stats SET channel_id = ?, message_id = NULL, is_active = 1 WHERE user_id = ?",
                    (ch.id, member.id),
                )
                await conn.commit()
                created_new = True
            else:
                await conn.execute("UPDATE staff_stats SET is_active = 1 WHERE user_id = ?", (member.id,))
                await conn.commit()

    if isinstance(ch, discord.TextChannel):
        if created_new:
            await _send_initial_staff_stat_embed(guild, member, ch)
        else:
            _last_stat_hash.pop(member.id, None)
    return ch


async def remove_staff_stat_channel(member: discord.Member):
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute("SELECT channel_id FROM staff_stats WHERE user_id = ?", (member.id,))
            row = await cur.fetchone()
            if row and row[0]:
                ch = member.guild.get_channel(row[0])
                if isinstance(ch, discord.TextChannel):
                    try:
                        await ch.delete(reason="Utrata rangi Administracja serwera")
                    except discord.HTTPException:
                        pass
            await conn.execute(
                "UPDATE staff_stats SET channel_id = NULL, message_id = NULL, is_active = 0 WHERE user_id = ?",
                (member.id,),
            )
            await conn.commit()
    _last_stat_hash.pop(member.id, None)
    _last_top_hash.pop(member.guild.id, None)


async def sync_all_staff_stat_channels(guild: discord.Guild) -> int:
    staff_role = guild.get_role(cfg.ROLE_STAFF_MAIN)
    if not staff_role:
        return 0
    staff_ids = {m.id for m in staff_role.members if not m.bot}
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute("SELECT user_id, channel_id FROM staff_stats")
            rows = list(await cur.fetchall())
            for uid, ch_id in rows:
                if uid not in staff_ids:
                    if ch_id:
                        ch = guild.get_channel(ch_id)
                        if isinstance(ch, discord.TextChannel):
                            try:
                                await ch.delete(reason="Brak rangi Administracja serwera")
                            except discord.HTTPException:
                                pass
                    await conn.execute(
                        "UPDATE staff_stats SET channel_id = NULL, message_id = NULL, is_active = 0 WHERE user_id = ?",
                        (uid,),
                    )
                    _last_stat_hash.pop(uid, None)
            await conn.commit()

    created = 0
    for member in staff_role.members:
        if member.bot:
            continue
        await ensure_staff_stat_channel(member)
        created += 1
    return created


async def _flush_role_log(guild: discord.Guild, user_id: int):
    await asyncio.sleep(1.5)
    key = (guild.id, user_id)
    data = _role_log_buffer.pop(key, None)
    if not data:
        return

    member = guild.get_member(user_id)
    added_ids = sorted(data["added"])
    removed_ids = sorted(data["removed"])
    if not added_ids and not removed_ids:
        return

    entry = await _find_audit_entry(guild, discord.AuditLogAction.member_role_update, user_id)
    actor = entry.user if entry else None
    reason_line = f"\n**Powód:** `{entry.reason}`" if entry and entry.reason else ""

    lines = [
        f"**Użytkownik:** {member.mention if member else f'<@{user_id}>'} (`{user_id}`)",
        f"**Zmienił:** {actor.mention if actor else 'nieznany / bot'}{reason_line}",
    ]
    if added_ids:
        added_list = "\n".join(f"• <@&{rid}>" for rid in added_ids)
        lines.append(f"**Dodano rangi ({len(added_ids)}):**\n{added_list}")
    if removed_ids:
        removed_list = "\n".join(f"• <@&{rid}>" for rid in removed_ids)
        lines.append(f"**Zabrano rangi ({len(removed_ids)}):**\n{removed_list}")

    embed = discord.Embed(
        title="🛡️ Zmiana ról (zbiorczo)",
        description="\n".join(lines)[:4000],
        color=discord.Color.blurple(),
        timestamp=now_pl(),
    )
    if actor:
        embed.set_author(name=f"Zmienił: {actor.display_name}", icon_url=actor.display_avatar.url)
    await send_general_log(guild, embed, avatar_user=member)


# ---------------- EVENTY ----------------
@bot.event
async def on_ready():
    global _ready_once, _log_queue, _log_worker_task
    await db.init_db()
    if _log_queue is None:
        _log_queue = asyncio.Queue(maxsize=400)
    if _log_worker_task is None or _log_worker_task.done():
        _log_worker_task = asyncio.create_task(_log_worker())

    if not _ready_once:
        _ready_once = True
        bot.add_view(VerifyView())
        bot.add_view(TicketPanelView())
        bot.add_view(TicketControlsView())
        bot.add_view(MediaPanelView())
        bot.add_view(MediaAppView())
        bot.add_view(SuggestionVoteView())
        await bot.add_cog(ModLogsCog(bot, send_general_log))

        try:
            await bot.tree.sync()
        except discord.HTTPException as exc:
            print(f"[WARN] Błąd synchronizacji globalnej: {exc}")

        for gid in (cfg.MAIN_GUILD_ID, cfg.MEDIA_GUILD_ID):
            guild_obj = discord.Object(id=gid)
            if bot.get_guild(gid) is None:
                print(f"[WARN] Bot nie jest na serwerze guild={gid} — sprawdź ID i dodaj go przez OAuth2.")
                continue
            bot.tree.copy_global_to(guild=guild_obj)
            try:
                await bot.tree.sync(guild=guild_obj)
                print(f"[OK] Zsynchronizowano komendy dla guild={gid}")
            except discord.Forbidden:
                print(f"[WARN] Brak dostępu (403 Missing Access) do guild={gid}")

    main_guild = bot.get_guild(cfg.MAIN_GUILD_ID)
    if main_guild:
        await sync_all_staff_stat_channels(main_guild)
        await _run_sync_once()

    if not sync_loop.is_running():
        sync_loop.change_interval(minutes=max(1, cfg.SYNC_INTERVAL_MINUTES))
        sync_loop.start()
    if not pending_ticket_close_loop.is_running():
        pending_ticket_close_loop.start()
    if not weekly_reset_loop.is_running():
        weekly_reset_loop.start()
    print(f"[OK] IMAGE_EXEMPT_CHANNELS={sorted(_get_image_exempt_channels())}")
    print(f"[OK] CH_SUGGESTIONS={cfg.CH_SUGGESTIONS} | CAT_CLOSED_TICKETS={cfg.CAT_CLOSED_TICKETS}")
    print(f"[OK] MAX_TICKETS_PER_USER={cfg.MAX_TICKETS_PER_USER} | TICKET_CLOSE_DELAY_HOURS={cfg.TICKET_CLOSE_DELAY_HOURS}")
    print(f"Zalogowano jako {bot.user} (CLIENT_ID={cfg.CLIENT_ID})")


@bot.event
async def on_guild_channel_delete(channel: discord.abc.GuildChannel):
    """Jeśli ktoś ręcznie skasuje kanał ticketu, od razu czyścimy go z bazy (brak duchów)."""
    if channel.guild.id == cfg.MAIN_GUILD_ID:
        await _cleanup_ghost_ticket(channel.id)


@bot.event
async def on_member_join(member: discord.Member):
    if member.guild.id == cfg.MEDIA_GUILD_ID:
        role_id = getattr(cfg, "ROLE_MEDIA_PLAYER", 1583779858331340840)
        role = member.guild.get_role(role_id)
        if role:
            try:
                await member.add_roles(role, reason="Automatyczna ranga Gracz na Discord Media")
            except discord.Forbidden:
                pass
        return

    if member.guild.id != cfg.MAIN_GUILD_ID:
        return

    member_count = member.guild.member_count or 0
    ch = member.guild.get_channel(cfg.CH_WELCOME)
    if isinstance(ch, discord.TextChannel):
        embed = discord.Embed(
            title=f"👋 {member.display_name}",
            description=(
                f"Witamy **{member_count}** gracza na naszym serwerze **{cfg.BRAND_NAME}**!\n"
                "Rozgość się — ekipa i społeczność czekają na Ciebie."
            ),
            color=discord.Color.purple(),
            timestamp=now_pl(),
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        files = build_asset_files(embed, use_logo=False, use_banner=True)
        embed.set_footer(text=cfg.BRAND_NAME)
        await ch.send(content=member.mention, embed=embed, files=files)

    created_pl = member.created_at.astimezone(PL_TZ)
    account_age = _format_duration(datetime.datetime.now(datetime.timezone.utc) - member.created_at)
    join_embed = discord.Embed(
        title="📥 Nowy członek na serwerze",
        description=(
            f"**Użytkownik:** {member.mention} (`{member.id}`)\n"
            f"**Typ konta:** `{'Bot' if member.bot else 'Gracz'}`\n"
            f"**Konto utworzone:** `{created_pl.strftime('%d.%m.%Y %H:%M')}` (`{account_age}`)\n"
            f"**Liczba osób:** `{member_count}`"
        ),
        color=discord.Color.green(),
        timestamp=now_pl(),
    )
    await send_general_log(member.guild, join_embed, avatar_user=member)

    if member.bot:
        entry = await _find_audit_entry(member.guild, discord.AuditLogAction.bot_add, member.id)
        actor = entry.user if entry else None
        bot_embed = discord.Embed(
            title="🤖 Dodano bota na serwer",
            description=(
                f"**Bot:** {member.mention} (`{member.id}`)\n"
                f"**Dodał:** {actor.mention if actor else 'nieznany'}"
                + (f"\n**Powód:** `{entry.reason}`" if entry and entry.reason else "")
            ),
            color=discord.Color.blurple(),
            timestamp=now_pl(),
        )
        await send_general_log(member.guild, bot_embed, avatar_user=member)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if after.guild.id != cfg.MAIN_GUILD_ID:
        return

    before_ids = {r.id for r in before.roles}
    after_ids = {r.id for r in after.roles}

    added = [r for r in after.roles if r.id not in before_ids]
    removed = [r for r in before.roles if r.id not in after_ids]
    if added or removed:
        key = (after.guild.id, after.id)
        entry = _role_log_buffer.setdefault(key, {"added": set(), "removed": set(), "task": None})
        for r in added:
            entry["removed"].discard(r.id)
            entry["added"].add(r.id)
        for r in removed:
            entry["added"].discard(r.id)
            entry["removed"].add(r.id)
        if entry["task"] and not entry["task"].done():
            entry["task"].cancel()
        entry["task"] = asyncio.create_task(_flush_role_log(after.guild, after.id))

    had_staff = cfg.ROLE_STAFF_MAIN in before_ids
    has_staff = cfg.ROLE_STAFF_MAIN in after_ids
    if not had_staff and has_staff:
        await ensure_staff_stat_channel(after)
        _last_stat_hash.pop(after.id, None)
        _last_top_hash.pop(after.guild.id, None)
        asyncio.create_task(_sync_guild_stats_and_top(after.guild, run_day_rollover=False))
    elif had_staff and not has_staff:
        await remove_staff_stat_channel(after)
        asyncio.create_task(_sync_guild_stats_and_top(after.guild, run_day_rollover=False))


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    is_main_guild = message.guild.id == cfg.MAIN_GUILD_ID
    is_image_exempt_channel = _is_image_exempt_message(message)
    ticket_state = await _get_ticket_state(message.channel.id) if is_main_guild else None
    is_closed_ticket = bool(ticket_state is not None and ticket_state[0])
    is_open_ticket = bool(ticket_state is not None and not ticket_state[0])

    if is_main_guild and is_closed_ticket:
        can_bypass = isinstance(message.author, discord.Member) and message.author.guild_permissions.manage_messages
        if not can_bypass:
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            return

    if is_main_guild and not is_staff_exempt_from_automod(message.author):
        content_lower = (message.content or "").lower()

        if any(w in content_lower for w in cfg.BANNED_WORDS):
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            timeout_applied = False
            try:
                if isinstance(message.author, discord.Member):
                    await message.author.timeout(datetime.timedelta(minutes=10), reason="Auto-mute: wulgaryzmy")
                    timeout_applied = True
            except discord.Forbidden:
                pass
            embed = discord.Embed(
                title="🔇 Auto-mute — wulgaryzmy",
                description=(
                    f"**Użytkownik:** {message.author.mention} (`{message.author.id}`)\n"
                    f"**Kanał:** {message.channel.mention}\n"
                    f"**Kara:** `10 min` {'(nadano)' if timeout_applied else '(brak uprawnień)'}\n"
                    f"**Treść:**\n{message.content[:1000] or '*brak*'}"
                ),
                color=discord.Color.red(),
                timestamp=now_pl(),
            )
            await send_general_log(message.guild, embed, avatar_user=message.author)
            return

        if is_open_ticket:
            if _has_gif_attachment_or_link(message):
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
                timeout_applied = False
                try:
                    if isinstance(message.author, discord.Member):
                        await message.author.timeout(datetime.timedelta(minutes=10), reason="Auto-mute: GIF na tickecie")
                        timeout_applied = True
                except discord.Forbidden:
                    pass
                embed = discord.Embed(
                    title="🎞️ Auto-mute — GIF na tickecie",
                    description=(
                        f"**Użytkownik:** {message.author.mention} (`{message.author.id}`)\n"
                        f"**Kanał:** {message.channel.mention}\n"
                        f"**Kara:** `10 min` {'(nadano)' if timeout_applied else '(brak uprawnień)'}\n"
                        f"**Treść:**\n{message.content[:1000] or '*brak*'}"
                    ),
                    color=discord.Color.orange(),
                    timestamp=now_pl(),
                )
                await send_general_log(message.guild, embed, avatar_user=message.author)
                return

            if _has_disallowed_ticket_link(message.content or ""):
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
                timeout_applied = False
                try:
                    if isinstance(message.author, discord.Member):
                        await message.author.timeout(datetime.timedelta(hours=1), reason="Auto-mute: niedozwolony link na tickecie")
                        timeout_applied = True
                except discord.Forbidden:
                    pass
                embed = discord.Embed(
                    title="🔗 Auto-mute — niedozwolony link na tickecie",
                    description=(
                        f"**Użytkownik:** {message.author.mention} (`{message.author.id}`)\n"
                        f"**Kanał:** {message.channel.mention}\n"
                        f"**Kara:** `1h` {'(nadano)' if timeout_applied else '(brak uprawnień)'}\n"
                        f"**Treść:**\n{message.content[:1000] or '*brak*'}"
                    ),
                    color=discord.Color.orange(),
                    timestamp=now_pl(),
                )
                await send_general_log(message.guild, embed, avatar_user=message.author)
                return

        elif not is_image_exempt_channel:
            has_media = _has_image_or_gif_link(message)
            if has_media:
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
                timeout_applied = False
                try:
                    if isinstance(message.author, discord.Member):
                        await message.author.timeout(datetime.timedelta(minutes=10), reason="Auto-mute: zdjęcia / GIF-y")
                        timeout_applied = True
                except discord.Forbidden:
                    pass
                embed = discord.Embed(
                    title="🖼️ Auto-mute — zdjęcia / GIF-y",
                    description=(
                        f"**Użytkownik:** {message.author.mention} (`{message.author.id}`)\n"
                        f"**Kanał:** {message.channel.mention}\n"
                        f"**Kara:** `10 min` {'(nadano)' if timeout_applied else '(brak uprawnień)'}\n"
                        f"**Treść:**\n{message.content[:1000] or '*brak*'}"
                    ),
                    color=discord.Color.orange(),
                    timestamp=now_pl(),
                )
                await send_general_log(message.guild, embed, avatar_user=message.author)
                return

            if any(d in content_lower for d in cfg.BANNED_DOMAINS):
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
                timeout_applied = False
                try:
                    if isinstance(message.author, discord.Member):
                        await message.author.timeout(datetime.timedelta(hours=1), reason="Auto-mute: linki / domeny")
                        timeout_applied = True
                except discord.Forbidden:
                    pass
                embed = discord.Embed(
                    title="🔗 Auto-mute — link / domena",
                    description=(
                        f"**Użytkownik:** {message.author.mention} (`{message.author.id}`)\n"
                        f"**Kanał:** {message.channel.mention}\n"
                        f"**Kara:** `1h` {'(nadano)' if timeout_applied else '(brak uprawnień)'}\n"
                        f"**Treść:**\n{message.content[:1000] or '*brak*'}"
                    ),
                    color=discord.Color.orange(),
                    timestamp=now_pl(),
                )
                await send_general_log(message.guild, embed, avatar_user=message.author)
                return

    if is_main_guild and message.channel.id != cfg.CH_LOGS_GENERAL:
        pings = _extract_pings(message)
        if pings and cfg.LOG_PING_EVENTS:
            ping_embed = discord.Embed(
                title="📣 Ping / wzmianka",
                description=(
                    f"**Kto spingował:** {message.author.mention} (`{message.author.id}`)\n"
                    f"**Kanał:** {message.channel.mention} (`{message.channel.id}`)\n"
                    f"**Na kogo / co:** {', '.join(pings[:15])}\n"
                    f"**Treść:**\n{message.content[:900] or '*brak*'}"
                ),
                color=discord.Color.gold(),
                timestamp=now_pl(),
            )
            await send_general_log(message.guild, ping_embed, avatar_user=message.author)

        if cfg.LOG_MESSAGE_CREATE and message.channel.id != cfg.CH_SUGGESTIONS:
            now_m = time.monotonic()
            if now_m - _msg_log_cooldown.get(message.author.id, 0.0) >= 2.0:
                _msg_log_cooldown[message.author.id] = now_m
                att_txt = ", ".join(a.filename for a in message.attachments) if message.attachments else ""
                msg_embed = discord.Embed(
                    title="💬 Wysłano wiadomość",
                    description=(
                        f"**Autor:** {message.author.mention} (`{message.author.id}`)\n"
                        f"**Kanał:** {message.channel.mention} (`{message.channel.id}`)\n"
                        f"**Treść:**\n{message.content[:1000] or '*brak*'}"
                        + (f"\n**Załączniki:** `{att_txt}`" if att_txt else "")
                    ),
                    color=discord.Color.light_grey(),
                    timestamp=now_pl(),
                )
                await send_general_log(message.guild, msg_embed, avatar_user=message.author)

    if message.channel.id == cfg.CH_SUGGESTIONS:
        content_clean = (message.content or "").strip()
        if not content_clean:
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            return

        author = message.author
        avatar_url = author.display_avatar.url
        created_at_str = now_pl().strftime("%d.%m.%Y %H:%M")

        try:
            await message.delete()
        except discord.HTTPException:
            pass

        avatar_bytes = await fetch_avatar_bytes(avatar_url)
        card_buf = render_suggestion_card(
            author_name=author.display_name,
            content=content_clean,
            created_at_str=created_at_str,
            yes_count=0,
            no_count=0,
            avatar_bytes=avatar_bytes,
        )

        if isinstance(message.channel, discord.TextChannel):
            file = discord.File(card_buf, filename="propozycja.png")
            sent = await message.channel.send(
                file=file,
                view=SuggestionVoteView(0, 0),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            async with _db_lock:
                async with _open_db() as conn:
                    await conn.execute(
                        """INSERT INTO suggestions
                           (channel_id, message_id, author_id, author_name, author_avatar_url, content, created_at_str, yes_count, no_count)
                           VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0)""",
                        (
                            message.channel.id,
                            sent.id,
                            author.id,
                            author.display_name,
                            avatar_url,
                            content_clean,
                            created_at_str,
                        ),
                    )
                    await conn.commit()
        return

    now = now_pl()
    today_str = now.strftime("%Y-%m-%d")
    cur_ym = ym_key(now)
    transcript_content = message.content.strip() or (
        "[załącznik: " + ", ".join(a.filename for a in message.attachments) + "]"
        if message.attachments
        else ""
    )
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute("SELECT closed FROM tickets WHERE channel_id = ?", (message.channel.id,))
            t_row = await cur.fetchone()
            if t_row and not t_row[0]:
                if transcript_content:
                    await conn.execute(
                        "INSERT INTO ticket_messages (channel_id, user_id, username, content, created_at) VALUES (?, ?, ?, ?, ?)",
                        (message.channel.id, message.author.id, str(message.author), transcript_content, now.strftime("%H:%M")),
                    )
                if isinstance(message.author, discord.Member) and any(r.id in cfg.STAFF_TICKET_CLAIMERS for r in message.author.roles):
                    await conn.execute(
                        "INSERT OR IGNORE INTO staff_stats (user_id, calendar_ym, last_reset_date, is_active) VALUES (?, ?, ?, 1)",
                        (message.author.id, cur_ym, today_str),
                    )
                    await conn.execute(
                        """UPDATE staff_stats
                           SET daily_msgs = daily_msgs + 1,
                               daily_norm_pct = daily_norm_pct + ?,
                               weekly_points = weekly_points + ?,
                               calendar_ym = COALESCE(NULLIF(calendar_ym, ''), ?),
                               last_reset_date = COALESCE(NULLIF(last_reset_date, ''), ?),
                               is_active = 1
                           WHERE user_id = ?""",
                        (cfg.RULES.msg_norm_pct, cfg.RULES.msg_points, cur_ym, today_str, message.author.id),
                    )
                    _last_stat_hash.pop(message.author.id, None)
                    _last_top_hash.pop(message.guild.id, None)
                await conn.commit()

    await bot.process_commands(message)


@bot.event
async def on_message_delete(message: discord.Message):
    if not message.guild or message.author.bot or message.guild.id != cfg.MAIN_GUILD_ID:
        return
    entry = await _find_audit_entry(message.guild, discord.AuditLogAction.message_delete, message.author.id)
    actor = entry.user if entry else None
    attachments_txt = ", ".join(att.filename for att in message.attachments) if message.attachments else ""
    desc = (
        f"**Autor:** {message.author.mention} (`{message.author.id}`)\n"
        f"**Kanał:** {message.channel.mention} (`{message.channel.id}`)\n"
        f"**Usunął:** {actor.mention if actor else 'autor / nieznany'}\n"
        f"**Treść:**\n{message.content or '*brak*'}"
    )
    if attachments_txt:
        desc += f"\n**Załączniki:** `{attachments_txt}`"
    embed = discord.Embed(
        title="🗑️ Usunięto wiadomość",
        description=desc[:4000],
        color=discord.Color.orange(),
        timestamp=now_pl(),
    )
    await send_general_log(message.guild, embed, avatar_user=message.author)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if not after.guild or after.author.bot or before.content == after.content or after.guild.id != cfg.MAIN_GUILD_ID:
        return
    pings_after = _extract_pings(after)
    embed = discord.Embed(
        title="✏️ Edytowano wiadomość",
        description=(
            f"**Autor:** {after.author.mention} (`{after.author.id}`)\n"
            f"**Kanał:** {after.channel.mention} (`{after.channel.id}`)\n"
            + (f"**Pingi po edycji:** {', '.join(pings_after[:10])}\n" if pings_after else "")
            + f"**Przed:**\n{before.content or '*brak*'}\n**Po:**\n{after.content or '*brak*'}"
        ),
        color=discord.Color.yellow(),
        timestamp=now_pl(),
    )
    await send_general_log(after.guild, embed, avatar_user=after.author)


async def _edit_or_send_embed(
    ch: discord.TextChannel,
    msg_id: int | None,
    embed: discord.Embed,
    *,
    use_logo: bool,
    cache: dict[int, str],
    cache_key: int,
) -> int | None:
    now_m = time.monotonic()
    if now_m < _sync_backoff_until.get(ch.id, 0.0):
        return msg_id

    sig = _embed_signature(embed)
    if msg_id and cache.get(cache_key) == sig:
        return msg_id

    try:
        if msg_id:
            msg = await ch.fetch_message(msg_id)
            await msg.edit(embed=embed)
            cache[cache_key] = sig
            return msg.id
    except discord.NotFound:
        msg_id = None
    except discord.HTTPException as exc:
        if exc.status == 429:
            retry_after = float(getattr(exc, "retry_after", 5.0) or 5.0)
            _sync_backoff_until[ch.id] = now_m + min(retry_after + 1.0, 30.0)
        return msg_id

    try:
        files = build_asset_files(embed, use_logo=use_logo, use_banner=False)
        msg = await ch.send(embed=embed, files=files)
        cache[cache_key] = sig
        return msg.id
    except discord.HTTPException as exc:
        if exc.status == 429:
            retry_after = float(getattr(exc, "retry_after", 5.0) or 5.0)
            _sync_backoff_until[ch.id] = now_m + min(retry_after + 1.0, 30.0)
        return msg_id


async def _sync_guild_stats_and_top(guild: discord.Guild, *, run_day_rollover: bool = True):
    global _last_midnight_rollover_date, _last_weekly_reset_date
    now = now_pl()
    today_str = now.strftime("%Y-%m-%d")
    cur_ym = ym_key(now)
    total_days = days_in_month(now.year, now.month)
    day_idx = max(0, min(total_days - 1, now.day - 1))

    staff_role = guild.get_role(cfg.ROLE_STAFF_MAIN)
    staff_ids = {m.id for m in staff_role.members if not m.bot} if staff_role else set()

    async with _db_lock:
        async with _open_db() as conn:
            cur_all = await conn.execute(
                """SELECT user_id, channel_id, message_id, daily_msgs, daily_closed, daily_norm_pct, weekly_points, calendar_json, calendar_ym, last_reset_date, is_active
                   FROM staff_stats ORDER BY weekly_points DESC, user_id ASC"""
            )
            all_rows = list(await cur_all.fetchall())

            if run_day_rollover:
                for idx, (user_id, ch_id, msg_id, d_msgs, d_closed, d_pct, w_pts, cal_json, cal_ym, last_reset, is_active) in enumerate(all_rows):
                    month_changed = bool(cal_ym and cal_ym != cur_ym)
                    cal = ["W"] * total_days if month_changed else _normalize_calendar(cal_json, total_days)

                    if last_reset and last_reset != today_str and not month_changed:
                        try:
                            prev_date = datetime.date.fromisoformat(last_reset)
                            if ym_key(prev_date) == cur_ym:
                                prev_idx = max(0, min(total_days - 1, prev_date.day - 1))
                                cal[prev_idx] = _day_state_at_midnight(d_pct, cal[prev_idx])
                        except ValueError:
                            pass

                    if (last_reset and last_reset != today_str) or month_changed:
                        cal[day_idx] = "O"
                        cal_s = json.dumps(cal)
                        await conn.execute(
                            """UPDATE staff_stats
                               SET daily_msgs = 0, daily_closed = 0, daily_norm_pct = 0,
                                   calendar_json = ?, calendar_ym = ?, last_reset_date = ?
                               WHERE user_id = ?""",
                            (cal_s, cur_ym, today_str, user_id),
                        )
                        all_rows[idx] = (user_id, ch_id, msg_id, 0, 0, 0, w_pts, cal_s, cur_ym, today_str, is_active)
                        _last_stat_hash.pop(user_id, None)
                    elif not cal_ym or not last_reset:
                        cal[day_idx] = _day_state_during_day(d_pct, cal[day_idx])
                        cal_s = json.dumps(cal)
                        await conn.execute(
                            "UPDATE staff_stats SET calendar_json = ?, calendar_ym = ?, last_reset_date = ? WHERE user_id = ?",
                            (cal_s, cur_ym, today_str, user_id),
                        )
                        all_rows[idx] = (user_id, ch_id, msg_id, d_msgs, d_closed, d_pct, w_pts, cal_s, cur_ym, today_str, is_active)

                if now.weekday() == 6 and (now.hour, now.minute) >= (23, 59) and _last_weekly_reset_date != today_str:
                    _last_weekly_reset_date = today_str
                    await conn.execute("UPDATE staff_stats SET weekly_points = 0")
                    all_rows = [(r[0], r[1], r[2], r[3], r[4], r[5], 0, r[7], r[8], r[9], r[10]) for r in all_rows]
                    _last_stat_hash.clear()
                    _last_top_hash.clear()
                    print(f"[OK] Reset tygodniowy topki i punktów (Niedziela 23:59, {today_str}).")

            rows = [r[:10] for r in all_rows if r[10] == 1 and r[0] in staff_ids]
            ranked = sorted(rows, key=lambda r: (-r[6], r[0]))
            rank_map = {r[0]: idx + 1 for idx, r in enumerate(ranked)}
            first_uid = ranked[0][0] if ranked else None
            last_uid = ranked[-1][0] if len(ranked) > 1 else None

            for user_id, ch_id, msg_id, d_msgs, d_closed, d_pct, w_pts, cal_json, cal_ym, _ in ranked:
                member = guild.get_member(user_id)
                if not member or cfg.ROLE_STAFF_MAIN not in {r.id for r in member.roles}:
                    continue
                ch = guild.get_channel(ch_id) if ch_id else None
                if not isinstance(ch, discord.TextChannel):
                    ch = await ensure_staff_stat_channel(member)
                    msg_id = None

                cal = ["W"] * total_days if (cal_ym and cal_ym != cur_ym) else _normalize_calendar(cal_json, total_days)
                cal[day_idx] = _day_state_during_day(d_pct, cal[day_idx])
                cal_s = json.dumps(cal)

                rank_note = ""
                if user_id == first_uid:
                    rank_note = "\n🏅 *Jesteś najlepszym administratorem*"
                elif user_id == last_uid:
                    rank_note = "\n⚠️ *Jesteś najgorszym — weź się do roboty!*"

                embed = build_stat_embed(
                    member,
                    d_msgs,
                    d_closed,
                    d_pct,
                    w_pts,
                    str(rank_map.get(user_id, "-")),
                    rank_note,
                    cal,
                    now.day,
                    total_days,
                )
                new_msg_id = await _edit_or_send_embed(
                    ch,
                    msg_id,
                    embed,
                    use_logo=False,
                    cache=_last_stat_hash,
                    cache_key=user_id,
                )
                if new_msg_id != msg_id or cal_s != cal_json:
                    await conn.execute(
                        "UPDATE staff_stats SET message_id = ?, calendar_json = ?, calendar_ym = ? WHERE user_id = ?",
                        (new_msg_id, cal_s, cur_ym, user_id),
                    )
                await asyncio.sleep(0.1)

            t_cur = await conn.execute("SELECT channel_id, message_id, limit_count FROM top_board WHERE guild_id = ?", (guild.id,))
            t_row = await t_cur.fetchone()
            if t_row:
                t_ch_id, t_msg_id, t_limit = t_row
                t_ch = guild.get_channel(t_ch_id)
                if isinstance(t_ch, discord.TextChannel):
                    top_rows = [(r[0], r[6]) for r in ranked]
                    t_embed = build_top_embed(top_rows, t_limit)
                    new_t_msg_id = await _edit_or_send_embed(
                        t_ch,
                        t_msg_id,
                        t_embed,
                        use_logo=True,
                        cache=_last_top_hash,
                        cache_key=guild.id,
                    )
                    if new_t_msg_id != t_msg_id:
                        await conn.execute("UPDATE top_board SET message_id = ? WHERE guild_id = ?", (new_t_msg_id, guild.id))

            if run_day_rollover and now.hour == 0 and now.minute == 0 and _last_midnight_rollover_date != today_str:
                _last_midnight_rollover_date = today_str
                media_guild = bot.get_guild(cfg.MEDIA_GUILD_ID)
                if media_guild:
                    ch_mc = media_guild.get_channel(cfg.CH_MEDIA_CHANGELOG)
                    if isinstance(ch_mc, discord.TextChannel):
                        embed_mc = await build_media_changelog_embed(conn, now)
                        files_mc = build_asset_files(embed_mc, use_logo=True, use_banner=False)
                        await ch_mc.send(embed=embed_mc, files=files_mc)
                        await conn.execute("DELETE FROM media_changelog")

            await conn.commit()


async def _run_sync_once():
    if _sync_lock.locked():
        return
    async with _sync_lock:
        guild = bot.get_guild(cfg.MAIN_GUILD_ID)
        if not guild:
            return
        try:
            await _poll_audit_stream(guild)
        except Exception as exc:
            print(f"[WARN] _poll_audit_stream error: {exc}")
        try:
            await _sync_guild_stats_and_top(guild, run_day_rollover=True)
        except Exception as exc:
            print(f"[WARN] _sync_guild_stats_and_top error: {exc}")


@tasks.loop(minutes=1)
async def sync_loop():
    await _run_sync_once()


@tasks.loop(seconds=60)
async def pending_ticket_close_loop():
    guild = bot.get_guild(cfg.MAIN_GUILD_ID)
    if not guild:
        return
    now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute(
                """SELECT channel_id FROM tickets
                   WHERE closed = 1 AND close_at IS NOT NULL AND close_at <= ?""",
                (now_ts,),
            )
            due_ids = [r[0] for r in await cur.fetchall()]
    for ch_id in due_ids:
        await _finalize_ticket_close(guild, ch_id)


@tasks.loop(seconds=30)
async def weekly_reset_loop():
    global _last_weekly_reset_date
    now = now_pl()
    today_str = now.strftime("%Y-%m-%d")
    if now.weekday() == 6 and (now.hour, now.minute) >= (23, 59) and _last_weekly_reset_date != today_str:
        _last_weekly_reset_date = today_str
        async with _db_lock:
            async with _open_db() as conn:
                await conn.execute("UPDATE staff_stats SET weekly_points = 0")
                await conn.commit()
        _last_stat_hash.clear()
        _last_top_hash.clear()
        guild = bot.get_guild(cfg.MAIN_GUILD_ID)
        if guild:
            await _sync_guild_stats_and_top(guild, run_day_rollover=False)
        print(f"[OK] Reset tygodniowy topki i punktów (Niedziela 23:59, {today_str}).")


# ---------------- KOMENDY SLASH ----------------
@bot.tree.command(name="usun", description="Usuwa podaną liczbę ostatnich wiadomości na tym kanale")
@app_commands.describe(ilosc="Ile ostatnich wiadomości usunąć (1-100)")
async def usun(interaction: discord.Interaction, ilosc: int):
    if not isinstance(interaction.channel, discord.TextChannel) or not interaction.guild:
        await _safe_reply(interaction, "❌ Tej komendy można użyć tylko na kanale tekstowym.", ephemeral=True)
        return
    if not isinstance(interaction.user, discord.Member) or not (
        interaction.user.guild_permissions.manage_messages
        or any(r.id in cfg.STAFF_STAT_VIEWERS for r in interaction.user.roles)
    ):
        await _safe_reply(interaction, "❌ Brak uprawnień do usuwania wiadomości.", ephemeral=True)
        return
    if ilosc < 1 or ilosc > 100:
        await _safe_reply(interaction, "❌ Podaj liczbę z zakresu **1–100**.", ephemeral=True)
        return
    if not await _safe_defer(interaction, ephemeral=True):
        return
    try:
        deleted = await interaction.channel.purge(limit=ilosc)
        await _safe_followup(interaction, f"🗑️ Usunięto **{len(deleted)}** ostatnich wiadomości.", ephemeral=True)
    except discord.Forbidden:
        await _safe_followup(interaction, "❌ Bot nie ma uprawnień `Manage Messages` na tym kanale.", ephemeral=True)
    except discord.HTTPException as exc:
        await _safe_followup(interaction, f"❌ Błąd podczas usuwania: `{exc.status}`.", ephemeral=True)


@bot.tree.command(name="panel", description="Wysyła panel (weryfikacja / tickety / media)")
@app_commands.describe(typ="weryfikacja, tickety lub media")
async def panel(interaction: discord.Interaction, typ: str):
    if not isinstance(interaction.channel, discord.TextChannel):
        await _safe_reply(interaction, "To nie jest kanał tekstowy.", ephemeral=True)
        return

    if not await _safe_defer(interaction, ephemeral=True):
        return
    t = typ.lower().strip()
    if t == "weryfikacja":
        embed = discord.Embed(
            title=f"🛡️ WERYFIKACJA — {cfg.BRAND_NAME}",
            description=(
                "Kliknij przycisk poniżej, aby zweryfikować się na rangę **Gracz** i odblokować kanały serwera.\n\n"
                "• dostęp do kanałów społecznościowych i ogłoszeń,\n"
                "• możliwość otwierania ticketów oraz rekrutacji,\n"
                "• udział w wydarzeniach i konkursach."
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text=cfg.BRAND_NAME)
        files = build_asset_files(embed, use_logo=True, use_banner=True)
        await interaction.channel.send(embed=embed, files=files, view=VerifyView())
        await _safe_followup(interaction, "Wysłano panel weryfikacji.", ephemeral=True)
    elif t == "tickety":
        cat_lines = []
        for key in cfg.TICKET_CATEGORIES:
            name, desc, emoji, _ = _ticket_cat_meta(key)
            cat_lines.append(f"{emoji} **{name}** — {desc}")
        embed = discord.Embed(
            title=f"🎫 CENTRUM POMOCY — {cfg.BRAND_NAME}",
            description=(
                "Wybierz kategorię z listy poniżej, aby utworzyć prywatne zgłoszenie do administracji.\n\n"
                + "\n".join(cat_lines)
                + f"\n\n> 🔒 **Limit:** max **{cfg.MAX_TICKETS_PER_USER}** tickety na osobę (otwarte + zamknięte).\n"
                f"> ⏳ Zamknięty ticket usuwa się automatycznie po **{cfg.TICKET_CLOSE_DELAY_HOURS}h** — dopiero wtedy zwalnia się slot."
            ),
            color=discord.Color(cfg.TICKET_COLOR_OPEN),
        )
        embed.set_footer(
            text=f"{cfg.BRAND_NAME} • System Ticketów",
            icon_url=interaction.guild.icon.url if interaction.guild and interaction.guild.icon else None,
        )
        files = build_asset_files(embed, use_logo=True, use_banner=True)
        await interaction.channel.send(embed=embed, files=files, view=TicketPanelView())
        await _safe_followup(interaction, "Wysłano panel ticketów.", ephemeral=True)
    elif t == "media":
        embed = discord.Embed(
            title=f"🎬 Złóż podanie na rangę medialną — {cfg.BRAND_NAME}",
            description=cfg.MEDIA_REQUIREMENTS_TEXT,
            color=discord.Color.purple(),
        )
        files = build_asset_files(embed, use_logo=True, use_banner=True)
        await interaction.channel.send(embed=embed, files=files, view=MediaPanelView())
        await _safe_followup(interaction, "Wysłano panel rekrutacji.", ephemeral=True)
    else:
        await _safe_followup(interaction, "Użyj: `weryfikacja`, `tickety` lub `media`.", ephemeral=True)


@bot.tree.command(name="ogloszenia", description="Otwiera okno HUD/GUI do tworzenia ogłoszenia")
async def ogloszenia(interaction: discord.Interaction):
    await _safe_send_modal(interaction, OgloszenieModal())


@bot.tree.command(name="zmiany", description="Otwiera okno HUD/GUI do publikacji zmian")
async def zmiany(interaction: discord.Interaction):
    await _safe_send_modal(interaction, ZmianyModal())


@bot.tree.command(name="media_changelog", description="Wysyła podsumowanie changelog Media na kanał")
@app_commands.describe(wyczysc="Czy wyczyścić licznik po wysłaniu (domyślnie nie)")
async def media_changelog(interaction: discord.Interaction, wyczysc: bool = False):
    media_guild = bot.get_guild(cfg.MEDIA_GUILD_ID)
    ch_mc = media_guild.get_channel(cfg.CH_MEDIA_CHANGELOG) if media_guild else None
    if not isinstance(ch_mc, discord.TextChannel):
        await _safe_reply(interaction, "❌ Nie znaleziono kanału `CH_MEDIA_CHANGELOG`.", ephemeral=True)
        return

    if not await _safe_defer(interaction, ephemeral=True):
        return
    now = now_pl()
    async with _db_lock:
        async with _open_db() as conn:
            embed_mc = await build_media_changelog_embed(conn, now)
            files_mc = build_asset_files(embed_mc, use_logo=True, use_banner=False)
            await ch_mc.send(embed=embed_mc, files=files_mc)
            if wyczysc:
                await conn.execute("DELETE FROM media_changelog")
                await conn.commit()

    await _safe_followup(
        interaction,
        f"✅ Wysłano changelog Media na {ch_mc.mention}" + (" (wyczyszczono licznik)." if wyczysc else "."),
        ephemeral=True,
    )


@bot.tree.command(name="topka", description="Tworzy i podpina auto-aktualizowaną topkę administracji")
@app_commands.describe(ile="Ile osób pokazać (np. 3, 5, 10)")
async def topka(interaction: discord.Interaction, ile: int = 3):
    if not interaction.guild:
        return
    ile = max(1, min(15, ile))
    ch = interaction.guild.get_channel(cfg.CH_TOP_ADMIN) or interaction.channel
    if not isinstance(ch, discord.TextChannel):
        return
    if not await _safe_defer(interaction, ephemeral=True):
        return
    async with _db_lock:
        async with _open_db() as conn:
            cur = await conn.execute(
                "SELECT user_id, weekly_points FROM staff_stats WHERE is_active = 1 ORDER BY weekly_points DESC LIMIT ?",
                (ile,),
            )
            rows = await cur.fetchall()
            embed = build_top_embed(rows, ile)
            files = build_asset_files(embed, use_logo=True, use_banner=False)
            msg = await ch.send(embed=embed, files=files)
            _last_top_hash[interaction.guild.id] = _embed_signature(embed)
            await conn.execute(
                "INSERT OR REPLACE INTO top_board (guild_id, channel_id, message_id, limit_count) VALUES (?, ?, ?, ?)",
                (interaction.guild.id, ch.id, msg.id, ile),
            )
            await conn.commit()
    await _safe_followup(interaction, "✅ Utworzono i podpięto auto-aktualizowaną topkę.", ephemeral=True)


@bot.tree.command(name="staty_sync", description="Tworzy i synchronizuje kanały statystyk dla całej administracji")
async def staty_sync(interaction: discord.Interaction):
    if not interaction.guild:
        return
    if not await _safe_defer(interaction, ephemeral=True):
        return
    count = await sync_all_staff_stat_channels(interaction.guild)
    _last_stat_hash.clear()
    _last_top_hash.clear()
    await _sync_guild_stats_and_top(interaction.guild, run_day_rollover=False)
    await _safe_followup(interaction, f"✅ Zsynchronizowano kanały statystyk dla **{count}** osób z administracji.", ephemeral=True)


@bot.tree.command(name="staty_edytuj", description="Otwiera interaktywne GUI pełnej edycji statystyk administratora")
@app_commands.describe(admin="Administrator do edycji", miejsce="Opcjonalne miejsce w topce (np. 1, 2, 3)")
async def staty_edytuj(interaction: discord.Interaction, admin: discord.Member, miejsce: int | None = None):
    if not interaction.guild:
        return
    if not isinstance(interaction.user, discord.Member) or not any(r.id in cfg.STAFF_STAT_VIEWERS for r in interaction.user.roles):
        await _safe_reply(interaction, "❌ Brak uprawnień do edycji statystyk.", ephemeral=True)
        return

    now = now_pl()
    if miejsce is not None:
        async with _db_lock:
            async with _open_db() as conn:
                await conn.execute(
                    "INSERT OR IGNORE INTO staff_stats (user_id, calendar_ym, last_reset_date, is_active) VALUES (?, ?, ?, 1)",
                    (admin.id, ym_key(now), now.strftime("%Y-%m-%d")),
                )
                await rebalance_staff_ranks(conn, admin.id, max(1, miejsce))
                await conn.commit()
        _last_stat_hash.clear()
        _last_top_hash.clear()
        await _sync_guild_stats_and_top(interaction.guild, run_day_rollover=False)

    data = await _fetch_staff_stat_row(admin.id)
    rank, total = await _get_staff_rank(admin.id)
    embed = build_staty_gui_embed(interaction.guild, admin, data, rank, total)
    try:
        await interaction.response.send_message(embed=embed, view=StatyEditorView(admin), ephemeral=True)
    except (discord.NotFound, discord.HTTPException):
        pass


@bot.tree.command(name="wyniki", description="Wysyła wynik rekrutacji / II etapu")
@app_commands.describe(
    gracz="Osoba, której dotyczy wynik",
    status="zaakceptowane / odrzucone / etap2_tak / etap2_nie",
    uwagi="Uwagi do podania",
)
async def wyniki(interaction: discord.Interaction, gracz: discord.Member, status: str, uwagi: str = "Brak"):
    st = status.lower().strip()
    ch = (interaction.guild.get_channel(cfg.CH_RESULTS) if interaction.guild else None) or interaction.channel
    if not isinstance(ch, discord.TextChannel):
        return
    if st in ("etap2_tak", "zaakceptowane"):
        desc = (
            "Gratulacje! Przeszedłeś dalej.\n"
            "Aby przejść **2 etap**, utwórz ticket w kategorii **Rekrutacja**.\n"
            f"**Uwagi:** {uwagi}"
        )
        color = discord.Color.green()
    else:
        desc = (
            "Podanie na 2 etap zostało **odrzucone**.\n"
            "Powodzenia następnym razem!\n"
            "Kolejne podanie możesz złożyć **za tydzień**.\n"
            f"**Uwagi:** {uwagi}"
        )
        color = discord.Color.red()

    embed = discord.Embed(title="📋 Wyniki rekrutacji", description=desc, color=color, timestamp=now_pl())
    embed.set_thumbnail(url=gracz.display_avatar.url)
    files = build_asset_files(embed, use_logo=False, use_banner=True)
    await ch.send(content=gracz.mention, embed=embed, files=files)
    await _safe_reply(interaction, "✅ Wysłano wynik.", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Brak DISCORD_TOKEN w .env")
    bot.run(TOKEN)
```[cite: 13, 14, 15]

Po podmianie plików zrestartuj bota i wyślij nowy panel przez `/panel tickety`, żeby odświeżył się opis i motyw.
