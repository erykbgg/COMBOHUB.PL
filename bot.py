import asyncio
import datetime
import json
import os
import random
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

import config as cfg
import db

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents)


def now_pl() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=1)))


def build_asset_files(embed: discord.Embed, *, use_logo: bool = True, use_banner: bool = False) -> list[discord.File]:
    """Dołącza logo.jpg i/lub baner.jpg jako załączniki do embeda, jeśli pliki istnieją."""
    files: list[discord.File] = []
    if use_logo and os.path.isfile(cfg.LOGO_FILE):
        files.append(discord.File(cfg.LOGO_FILE, filename="logo.jpg"))
        embed.set_thumbnail(url="attachment://logo.jpg")
    if use_banner and os.path.isfile(cfg.BANNER_FILE):
        files.append(discord.File(cfg.BANNER_FILE, filename="baner.jpg"))
        embed.set_image(url="attachment://baner.jpg")
    return files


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


def render_calendar_squares(cal: list[str], day_of_month: int) -> str:
    mapping = {"G": "🟩", "R": "🟥", "O": "🟧", "W": "⬜"}
    squares = []
    for i in range(31):
        day_num = i + 1
        if day_num < day_of_month:
            state = cal[i] if i < len(cal) else "R"
        elif day_num == day_of_month:
            state = cal[i] if i < len(cal) else "O"
        else:
            state = "W"
        squares.append(mapping.get(state, "⬜"))
    rows = ["".join(squares[i:i + 8]) for i in range(0, 31, 8)]
    return "\n".join(rows)


# ---------------- WERYFIKACJA ----------------
class VerifyModal(discord.ui.Modal, title="Weryfikacja — Zadanie"):
    def __init__(self, expected: int):
        super().__init__()
        self.expected = expected
        self.answer = discord.ui.TextInput(
            label="Ile to jest? (wpisz wynik)",
            placeholder="Wpisz liczbę...",
            required=True,
            max_length=10,
        )
        self.add_item(self.answer)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            val = int(self.answer.value.strip())
        except ValueError:
            await interaction.response.send_message("❌ Podaj poprawną liczbę.", ephemeral=True)
            return
        if val != self.expected:
            await interaction.response.send_message("❌ Błędna odpowiedź. Kliknij przycisk ponownie.", ephemeral=True)
            return

        role_msg = ""
        if cfg.ROLE_PLAYER and interaction.guild and isinstance(interaction.user, discord.Member):
            role = interaction.guild.get_role(cfg.ROLE_PLAYER)
            if role:
                await interaction.user.add_roles(role, reason="Weryfikacja matematyczna")
                role_msg = f" Nadano rangę {role.mention}."

        await interaction.response.send_message(f"✅ Zweryfikowano!{role_msg}", ephemeral=True)


class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Zweryfikuj się", style=discord.ButtonStyle.success, custom_id="verify_btn")
    async def verify_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        a, b = random.randint(2, 15), random.randint(2, 15)
        await interaction.response.send_modal(VerifyModal(a + b))


# ---------------- TICKETY ----------------
class TicketModal(discord.ui.Modal):
    def __init__(self, cat_key: str, cat_name: str):
        super().__init__(title=f"Ticket: {cat_name}")
        self.cat_key = cat_key
        self.cat_name = cat_name
        self.nick = discord.ui.TextInput(label="Twój nick w Minecraft", required=True, max_length=32)
        self.details = discord.ui.TextInput(
            label="Szczegóły / dowód / opis",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=1000,
        )
        self.add_item(self.nick)
        self.add_item(self.details)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        _, cat_id = cfg.TICKET_CATEGORIES[self.cat_key]
        category = guild.get_channel(cat_id)

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        }
        ticket_star = guild.get_role(cfg.ROLE_TICKET_STAR)
        if ticket_star:
            overwrites[ticket_star] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        channel = await guild.create_text_channel(
            name=f"ticket-{interaction.user.name[:12]}",
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites,
        )

        async with db.aiosqlite.connect(db.DB_PATH) as conn:
            await conn.execute(
                "INSERT OR REPLACE INTO tickets (channel_id, author_id, category_key, claimed_by, closed) VALUES (?, ?, ?, NULL, 0)",
                (channel.id, interaction.user.id, self.cat_key),
            )
            await conn.commit()

        embed = discord.Embed(
            title=f"🎫 Ticket — {self.cat_name}",
            description=f"**Autor:** {interaction.user.mention}\n**Nick MC:** `{self.nick.value}`\n**Opis:**\n{self.details.value}",
            color=discord.Color.purple(),
        )
        files = build_asset_files(embed, use_logo=True, use_banner=False)
        await channel.send(content=interaction.user.mention, embed=embed, files=files, view=TicketControlsView())
        await interaction.response.send_message(f"✅ Utworzono ticket: {channel.mention}", ephemeral=True)


class TicketControlsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def is_staff(self, member: discord.Member) -> bool:
        return any(r.id in cfg.STAFF_TICKET_CLAIMERS for r in member.roles)

    @discord.ui.button(label="Przejmij ticket", style=discord.ButtonStyle.primary, custom_id="ticket_claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.is_staff(interaction.user):
            await interaction.response.send_message("❌ Tylko administracja może przejąć ticket.", ephemeral=True)
            return

        async with db.aiosqlite.connect(db.DB_PATH) as conn:
            cur = await conn.execute("SELECT claimed_by, closed FROM tickets WHERE channel_id = ?", (interaction.channel.id,))
            row = await cur.fetchone()
            if not row or row[1]:
                await interaction.response.send_message("❌ Ticket jest zamknięty.", ephemeral=True)
                return
            if row[0] is not None:
                await interaction.response.send_message(f"❌ Ticket już przejął <@{row[0]}>.", ephemeral=True)
                return
            await conn.execute("UPDATE tickets SET claimed_by = ? WHERE channel_id = ?", (interaction.user.id, interaction.channel.id))
            await conn.commit()

        await interaction.channel.set_permissions(interaction.user, view_channel=True, send_messages=True, read_message_history=True)
        button.disabled = True
        await interaction.message.edit(view=self)
        await interaction.response.send_message(f"📌 Ticket przejęty przez {interaction.user.mention}.")

    @discord.ui.button(label="Zamknij ticket", style=discord.ButtonStyle.danger, custom_id="ticket_close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.is_staff(interaction.user):
            await interaction.response.send_message("❌ Tylko administracja może zamknąć ticket.", ephemeral=True)
            return

        async with db.aiosqlite.connect(db.DB_PATH) as conn:
            cur = await conn.execute("SELECT closed FROM tickets WHERE channel_id = ?", (interaction.channel.id,))
            row = await cur.fetchone()
            if row and row[0]:
                return
            await conn.execute("UPDATE tickets SET closed = 1 WHERE channel_id = ?", (interaction.channel.id,))
            cur_msgs = await conn.execute(
                "SELECT username, content, created_at FROM ticket_messages WHERE channel_id = ? ORDER BY id ASC",
                (interaction.channel.id,),
            )
            msgs = await cur_msgs.fetchall()
            cur_cnt = await conn.execute(
                "SELECT username, COUNT(*) FROM ticket_messages WHERE channel_id = ? GROUP BY user_id",
                (interaction.channel.id,),
            )
            counts = await cur_cnt.fetchall()
            await conn.execute(
                "UPDATE staff_stats SET daily_closed = daily_closed + 1, daily_norm_pct = daily_norm_pct + ?, weekly_points = weekly_points + ? WHERE user_id = ?",
                (cfg.RULES.close_norm_pct, cfg.RULES.close_points, interaction.user.id),
            )
            await conn.commit()

        for item in self.children:
            item.disabled = True
        await interaction.message.edit(view=self)
        await interaction.response.send_message("🔒 Ticket zamknie się za 5 sekund...")

        log_ch = interaction.guild.get_channel(cfg.CH_LOGS_TICKET)
        if isinstance(log_ch, discord.TextChannel):
            counts_txt = "\n".join(f"• {u}: {c}" for u, c in counts) or "Brak"
            transcript = "\n".join(f"[{t}] {u}: {c}" for u, c, t in msgs)[-3500:] or "Brak wiadomości"
            embed = discord.Embed(
                title=f"📁 Zamknięto ticket — {interaction.channel.name}",
                description=f"**Zamknął:** {interaction.user.mention}\n\n**Licznik wiadomości:**\n{counts_txt}\n\n**Zapis:**\n```{transcript}```",
                color=discord.Color.red(),
            )
            await log_ch.send(embed=embed)

        await asyncio.sleep(5)
        await interaction.channel.delete(reason=f"Ticket zamknięty przez {interaction.user}")


class TicketSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label=name, value=key)
            for key, (name, _) in cfg.TICKET_CATEGORIES.items()
        ]
        super().__init__(placeholder="❌ | Nie wybrałeś/aś żadnej kategorii.", options=options, custom_id="ticket_select")

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        name, _ = cfg.TICKET_CATEGORIES[key]
        await interaction.response.send_modal(TicketModal(key, name))


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TicketSelect())


# ---------------- MEDIA PODANIA ----------------
class MediaAppModal(discord.ui.Modal, title="Podanie na rangę medialną"):
    mc_nick = discord.ui.TextInput(label="Nick w Minecraft", required=True, max_length=32)
    social_link = discord.ui.TextInput(label="Link do YouTube lub TikTok", required=True, max_length=200)
    frequency = discord.ui.TextInput(label="Jak często będziesz publikować?", required=True, max_length=150)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        stage_name, cat_id, _ = cfg.MEDIA_STAGES[0]
        cat = guild.get_channel(cat_id)
        ch = await guild.create_text_channel(
            name=f"podanie-{interaction.user.name[:12]}",
            category=cat if isinstance(cat, discord.CategoryChannel) else None,
        )
        async with db.aiosqlite.connect(db.DB_PATH) as conn:
            await conn.execute(
                "INSERT INTO media_applications (user_id, channel_id, stage_index, mc_nick, social_link, frequency) VALUES (?, ?, 0, ?, ?, ?)",
                (interaction.user.id, ch.id, self.mc_nick.value, self.social_link.value, self.frequency.value),
            )
            await conn.execute("INSERT INTO media_changelog (event_type, detail) VALUES ('APP_OPEN', ?)", (interaction.user.name,))
            await conn.commit()

        embed = discord.Embed(
            title=f"🎬 Podanie — {interaction.user}",
            description=f"**Etap:** {stage_name}\n**Nick MC:** `{self.mc_nick.value}`\n**Kanał:** {self.social_link.value}\n**Częstotliwość:** {self.frequency.value}",
            color=discord.Color.purple(),
        )
        files = build_asset_files(embed, use_logo=True, use_banner=False)
        await ch.send(content=interaction.user.mention, embed=embed, files=files, view=MediaAppView())
        await interaction.response.send_message(f"✅ Złożono podanie: {ch.mention}", ephemeral=True)


class MediaAppView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def is_media_staff(self, member: discord.Member) -> bool:
        return any(r.id == cfg.ROLE_MEDIA_STAFF for r in member.roles)

    async def _shift_stage(self, interaction: discord.Interaction, delta: int):
        if not self.is_media_staff(interaction.user):
            await interaction.response.send_message("❌ Tylko Administracja Media może zarządzać podaniami.", ephemeral=True)
            return
        async with db.aiosqlite.connect(db.DB_PATH) as conn:
            cur = await conn.execute("SELECT user_id, stage_index FROM media_applications WHERE channel_id = ?", (interaction.channel.id,))
            row = await cur.fetchone()
            if not row:
                return
            user_id, stage_idx = row
            new_idx = max(0, min(len(cfg.MEDIA_STAGES) - 1, stage_idx + delta))
            stage_name, cat_id, role_id = cfg.MEDIA_STAGES[new_idx]

            member = interaction.guild.get_member(user_id)
            if member:
                for _, _, r_id in cfg.MEDIA_STAGES:
                    if r_id:
                        role_obj = interaction.guild.get_role(r_id)
                        if role_obj and role_obj in member.roles:
                            await member.remove_roles(role_obj)
                if role_id:
                    target_role = interaction.guild.get_role(role_id)
                    if target_role:
                        await member.add_roles(target_role)

            cat = interaction.guild.get_channel(cat_id)
            if isinstance(cat, discord.CategoryChannel):
                await interaction.channel.edit(category=cat)

            await conn.execute("UPDATE media_applications SET stage_index = ? WHERE channel_id = ?", (new_idx, interaction.channel.id))
            ev = "PROMOTE" if delta > 0 else "DEMOTE"
            await conn.execute("INSERT INTO media_changelog (event_type, detail) VALUES (?, ?)", (ev, stage_name))
            await conn.commit()

        await interaction.response.send_message(f"✅ Zmieniono etap na **{stage_name}**.")

    @discord.ui.button(label="Awans", style=discord.ButtonStyle.success, custom_id="media_promote")
    async def promote(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._shift_stage(interaction, 1)

    @discord.ui.button(label="Degrad", style=discord.ButtonStyle.secondary, custom_id="media_demote")
    async def demote(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._shift_stage(interaction, -1)

    @discord.ui.button(label="Zamknij podanie", style=discord.ButtonStyle.danger, custom_id="media_close")
    async def close_app(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.is_media_staff(interaction.user):
            await interaction.response.send_message("❌ Tylko Administracja Media może zamknąć podanie.", ephemeral=True)
            return
        async with db.aiosqlite.connect(db.DB_PATH) as conn:
            await conn.execute("UPDATE media_applications SET status = 'CLOSED' WHERE channel_id = ?", (interaction.channel.id,))
            await conn.execute("INSERT INTO media_changelog (event_type, detail) VALUES ('APP_CLOSE', ?)", (interaction.channel.name,))
            await conn.commit()
        await interaction.response.send_message("🔒 Zamykam podanie...")
        await asyncio.sleep(3)
        await interaction.channel.delete()


class MediaPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Złóż podanie", style=discord.ButtonStyle.primary, custom_id="media_apply_btn")
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(MediaAppModal())


# ---------------- EVENTY ----------------
@bot.event
async def on_ready():
    await db.init_db()
    bot.add_view(VerifyView())
    bot.add_view(TicketPanelView())
    bot.add_view(TicketControlsView())
    bot.add_view(MediaPanelView())
    bot.add_view(MediaAppView())

    await bot.tree.sync()
    for gid in (cfg.MAIN_GUILD_ID, cfg.MEDIA_GUILD_ID):
        guild_obj = discord.Object(id=gid)
        bot.tree.copy_global_to(guild=guild_obj)
        await bot.tree.sync(guild=guild_obj)

    if not sync_loop.is_running():
        sync_loop.start()
    print(f"Zalogowano jako {bot.user} (CLIENT_ID={cfg.CLIENT_ID})")


@bot.event
async def on_member_join(member: discord.Member):
    if member.guild.id != cfg.MAIN_GUILD_ID:
        return
    async with db.aiosqlite.connect(db.DB_PATH) as conn:
        await conn.execute("INSERT OR IGNORE INTO guild_counters (guild_id, join_count) VALUES (?, 0)", (member.guild.id,))
        await conn.execute("UPDATE guild_counters SET join_count = join_count + 1 WHERE guild_id = ?", (member.guild.id,))
        cur = await conn.execute("SELECT join_count FROM guild_counters WHERE guild_id = ?", (member.guild.id,))
        count = (await cur.fetchone())[0]
        await conn.commit()

    ch = member.guild.get_channel(cfg.CH_WELCOME)
    if isinstance(ch, discord.TextChannel):
        embed = discord.Embed(
            title=f"👋 {member.display_name}",
            description=f"Witamy **{count}** gracza na naszym serwerze **COMBOHUB.PL**!\nRozgość się — ekipa i społeczność czekają na Ciebie.",
            color=discord.Color.purple(),
            timestamp=now_pl(),
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        files = build_asset_files(embed, use_logo=False, use_banner=True)
        embed.set_footer(text="ComboHub.pl")
        await ch.send(content=member.mention, embed=embed, files=files)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if after.guild.id != cfg.MAIN_GUILD_ID:
        return
    before_ids = {r.id for r in before.roles}
    after_ids = {r.id for r in after.roles}

    added = [r for r in after.roles if r.id not in before_ids]
    removed = [r for r in before.roles if r.id not in after_ids]
    if added or removed:
        log_ch = after.guild.get_channel(cfg.CH_LOGS_GENERAL)
        if isinstance(log_ch, discord.TextChannel):
            embed = discord.Embed(
                title="🛡️ Zmiana ról",
                description=(
                    f"**Użytkownik:** {after.mention}\n"
                    f"**Dodano ({len(added)}):** {', '.join(r.mention for r in added) or 'brak'}\n"
                    f"**Usunięto ({len(removed)}):** {', '.join(r.mention for r in removed) or 'brak'}"
                ),
                color=discord.Color.blurple(),
                timestamp=now_pl(),
            )
            await log_ch.send(embed=embed)

    had_staff = cfg.ROLE_STAFF_MAIN in before_ids
    has_staff = cfg.ROLE_STAFF_MAIN in after_ids
    if not had_staff and has_staff:
        await ensure_staff_stat_channel(after)
    elif had_staff and not has_staff:
        await remove_staff_stat_channel(after)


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

    async with db.aiosqlite.connect(db.DB_PATH) as conn:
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
                "INSERT OR REPLACE INTO staff_stats (user_id, channel_id) VALUES (?, ?)",
                (member.id, ch.id),
            )
            await conn.commit()


async def remove_staff_stat_channel(member: discord.Member):
    async with db.aiosqlite.connect(db.DB_PATH) as conn:
        cur = await conn.execute("SELECT channel_id FROM staff_stats WHERE user_id = ?", (member.id,))
        row = await cur.fetchone()
        if row and row[0]:
            ch = member.guild.get_channel(row[0])
            if isinstance(ch, discord.TextChannel):
                await ch.delete(reason="Utrata rangi Administracja serwera")
        await conn.execute("DELETE FROM staff_stats WHERE user_id = ?", (member.id,))
        await conn.commit()


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    content_lower = message.content.lower()
    if any(w in content_lower for w in cfg.BANNED_WORDS):
        await message.delete()
        try:
            await message.author.timeout(datetime.timedelta(minutes=5), reason="Wulgaryzmy")
        except discord.Forbidden:
            pass
        return

    if any(d in content_lower for d in cfg.BANNED_DOMAINS):
        await message.delete()
        try:
            await message.author.timeout(datetime.timedelta(hours=1), reason="Linki / domeny")
        except discord.Forbidden:
            pass
        return

    if message.channel.id == cfg.CH_SUGGESTIONS:
        await message.delete()
        embed = discord.Embed(
            title="🔍 Propozycja gracza",
            description=message.content,
            color=discord.Color.blue(),
            timestamp=now_pl(),
        )
        embed.set_footer(text=f"Autor: {message.author}")
        msg = await message.channel.send(content=message.author.mention, embed=embed)
        await msg.add_reaction("👍")
        await msg.add_reaction("👎")
        return

    async with db.aiosqlite.connect(db.DB_PATH) as conn:
        cur = await conn.execute("SELECT closed FROM tickets WHERE channel_id = ?", (message.channel.id,))
        t_row = await cur.fetchone()
        if t_row and not t_row[0]:
            await conn.execute(
                "INSERT INTO ticket_messages (channel_id, user_id, username, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (message.channel.id, message.author.id, str(message.author), message.content, now_pl().strftime("%H:%M")),
            )
            if any(r.id in cfg.STAFF_TICKET_CLAIMERS for r in message.author.roles):
                await conn.execute(
                    "UPDATE staff_stats SET daily_msgs = daily_msgs + 1, daily_norm_pct = daily_norm_pct + ?, weekly_points = weekly_points + ? WHERE user_id = ?",
                    (cfg.RULES.msg_norm_pct, cfg.RULES.msg_points, message.author.id),
                )
            await conn.commit()

    await bot.process_commands(message)


@bot.event
async def on_message_delete(message: discord.Message):
    if not message.guild or message.author.bot:
        return
    ch = message.guild.get_channel(cfg.CH_LOGS_GENERAL)
    if isinstance(ch, discord.TextChannel):
        embed = discord.Embed(
            title="🗑️ Usunięto wiadomość",
            description=f"**Autor:** {message.author.mention}\n**Kanał:** {message.channel.mention}\n**Treść:**\n{message.content or '*brak*'}",
            color=discord.Color.orange(),
            timestamp=now_pl(),
        )
        await ch.send(embed=embed)


# ---------------- PĘTLA CO 1 MINUTĘ + 00:00 ----------------
@tasks.loop(minutes=1)
async def sync_loop():
    guild = bot.get_guild(cfg.MAIN_GUILD_ID)
    if not guild:
        return
    now = now_pl()
    day_idx = now.day - 1

    async with db.aiosqlite.connect(db.DB_PATH) as conn:
        cur = await conn.execute(
            "SELECT user_id, channel_id, message_id, daily_msgs, daily_closed, daily_norm_pct, weekly_points, calendar_json FROM staff_stats"
        )
        rows = await cur.fetchall()

        ranked = sorted(rows, key=lambda r: r[6], reverse=True)
        rank_map = {r[0]: idx + 1 for idx, r in enumerate(ranked)}

        for user_id, ch_id, msg_id, d_msgs, d_closed, d_pct, w_pts, cal_json in rows:
            member = guild.get_member(user_id)
            if not member or cfg.ROLE_STAFF_MAIN not in {r.id for r in member.roles}:
                continue
            ch = guild.get_channel(ch_id)
            if not isinstance(ch, discord.TextChannel):
                continue

            cal = json.loads(cal_json or "[]")
            while len(cal) < 31:
                cal.append("W")
            cal[day_idx] = "G" if d_pct >= 100 else "O"

            embed = discord.Embed(
                title="👑 TWOJE STATYSTYKI 👑",
                description=(
                    f"**Nick:** {member.display_name} | **Ranga:** `{highest_staff_role_name(member)}`\n\n"
                    f"Dzisiaj wysłałeś **{d_msgs}** wiadomości na ticketach\n"
                    f"oraz zamknąłeś **{d_closed}** tickety!\n"
                    f"Wyrobiłeś dzisiaj **{d_pct}%** normy!\n\n"
                    f"🏆 Posiadasz: **{w_pts}** punktów\n"
                    f"📊 Twoje miejsce w topce: **#{rank_map.get(user_id, '-')}**\n\n"
                    f"📅 Kalendarz normy ({now.day} / 31 dni):\n"
                    f"{render_calendar_squares(cal, now.day)}"
                ),
                color=discord.Color.orange(),
                timestamp=now,
            )
            embed.set_thumbnail(url=member.display_avatar.url)
            embed.set_footer(text="ComboHub.pl")

            try:
                if msg_id:
                    msg = await ch.fetch_message(msg_id)
                    await msg.edit(embed=embed)
                else:
                    files = build_asset_files(embed, use_logo=False, use_banner=True)
                    msg = await ch.send(embed=embed, files=files)
                    await conn.execute(
                        "UPDATE staff_stats SET message_id = ?, calendar_json = ? WHERE user_id = ?",
                        (msg.id, json.dumps(cal), user_id),
                    )
            except discord.NotFound:
                files = build_asset_files(embed, use_logo=False, use_banner=True)
                msg = await ch.send(embed=embed, files=files)
                await conn.execute(
                    "UPDATE staff_stats SET message_id = ?, calendar_json = ? WHERE user_id = ?",
                    (msg.id, json.dumps(cal), user_id),
                )

        if now.hour == 0 and now.minute == 0:
            for user_id, _, _, _, _, d_pct, _, cal_json in rows:
                cal = json.loads(cal_json or "[]")
                while len(cal) < 31:
                    cal.append("W")
                cal[day_idx] = "G" if d_pct >= 100 else "R"
                await conn.execute(
                    "UPDATE staff_stats SET daily_msgs = 0, daily_closed = 0, daily_norm_pct = 0, calendar_json = ? WHERE user_id = ?",
                    (json.dumps(cal), user_id),
                )

            if now.weekday() == 6:
                await conn.execute("UPDATE staff_stats SET weekly_points = 0")

            media_guild = bot.get_guild(cfg.MEDIA_GUILD_ID)
            if media_guild:
                ch_mc = media_guild.get_channel(cfg.CH_MEDIA_CHANGELOG)
                if isinstance(ch_mc, discord.TextChannel):
                    c_cur = await conn.execute("SELECT event_type, COUNT(*) FROM media_changelog GROUP BY event_type")
                    ev_counts = dict(await c_cur.fetchall())
                    embed_mc = discord.Embed(
                        title="📊 Podsumowanie dobowe — ComboHub.pl Medie",
                        description=(
                            f"├ Podania: utworzone `{ev_counts.get('APP_OPEN', 0)}` | zamknięte `{ev_counts.get('APP_CLOSE', 0)}`\n"
                            f"├ Awanse (+): `{ev_counts.get('PROMOTE', 0)}`\n"
                            f"└ Degradacje (-): `{ev_counts.get('DEMOTE', 0)}`"
                        ),
                        color=discord.Color.purple(),
                        timestamp=now,
                    )
                    files_mc = build_asset_files(embed_mc, use_logo=True, use_banner=False)
                    await ch_mc.send(embed=embed_mc, files=files_mc)
                    await conn.execute("DELETE FROM media_changelog")

        await conn.commit()


# ---------------- KOMENDY SLASH ----------------
@bot.tree.command(name="panel", description="Wysyła panel (weryfikacja / tickety / media)")
@app_commands.describe(typ="weryfikacja, tickety lub media")
async def panel(interaction: discord.Interaction, typ: str):
    t = typ.lower().strip()
    if t == "weryfikacja":
        embed = discord.Embed(title="✅ Weryfikacja", description="Kliknij przycisk, aby rozwiązać zadanie i odebrać rangę.", color=discord.Color.green())
        files = build_asset_files(embed, use_logo=True, use_banner=True)
        await interaction.channel.send(embed=embed, files=files, view=VerifyView())
        await interaction.response.send_message("Wysłano panel weryfikacji.", ephemeral=True)
    elif t == "tickety":
        embed = discord.Embed(
            title="TICKETY — CENTRUM POMOCY",
            description="Wybierz kategorię z listy poniżej, aby utworzyć zgłoszenie.",
            color=discord.Color.purple(),
        )
        files = build_asset_files(embed, use_logo=True, use_banner=True)
        await interaction.channel.send(embed=embed, files=files, view=TicketPanelView())
        await interaction.response.send_message("Wysłano panel ticketów.", ephemeral=True)
    elif t == "media":
        embed = discord.Embed(
            title="🎬 Rekrutacja Media — ComboHub.pl",
            description=cfg.MEDIA_REQUIREMENTS_TEXT,
            color=discord.Color.purple(),
        )
        files = build_asset_files(embed, use_logo=True, use_banner=True)
        await interaction.channel.send(embed=embed, files=files, view=MediaPanelView())
        await interaction.response.send_message("Wysłano panel media.", ephemeral=True)
    else:
        await interaction.response.send_message("Użyj: `weryfikacja`, `tickety` lub `media`.", ephemeral=True)


@bot.tree.command(name="ogloszenia", description="Publikuje ogłoszenie")
@app_commands.describe(tytul="Tytuł", tresc="Treść (obsługuje formatowanie Discorda)")
async def ogloszenia(interaction: discord.Interaction, tytul: str, tresc: str):
    embed = discord.Embed(title=tytul, description=tresc, color=discord.Color.purple(), timestamp=now_pl())
    embed.set_footer(text="ComboHub.pl")
    files = build_asset_files(embed, use_logo=True, use_banner=True)
    await interaction.channel.send(embed=embed, files=files)
    await interaction.response.send_message("✅ Opublikowano.", ephemeral=True)


@bot.tree.command(name="zmiany", description="Publikuje zmiany na serwerze")
@app_commands.describe(lista_zmian="Wpisz zmiany (każda w nowej linii)")
async def zmiany(interaction: discord.Interaction, lista_zmian: str):
    ch = interaction.guild.get_channel(cfg.CH_CHANGES) or interaction.channel
    formatted = "\n".join(f"• {line.strip()}" for line in lista_zmian.splitlines() if line.strip())
    embed = discord.Embed(
        title="🛠️ Zmiany na serwerze",
        description=formatted,
        color=discord.Color.purple(),
        timestamp=now_pl(),
    )
    embed.set_footer(text=f"ComboHub.pl • {now_pl().strftime('%d.%m.%y %H:%M')}")
    files = build_asset_files(embed, use_logo=True, use_banner=False)
    await ch.send(embed=embed, files=files)
    await interaction.response.send_message("✅ Wysłano zmiany.", ephemeral=True)


@bot.tree.command(name="topka", description="Generuje topkę administracji")
@app_commands.describe(ile="Ile osób pokazać (np. 3, 5, 10)")
async def topka(interaction: discord.Interaction, ile: int = 3):
    ile = max(1, min(15, ile))
    async with db.aiosqlite.connect(db.DB_PATH) as conn:
        cur = await conn.execute("SELECT user_id, weekly_points FROM staff_stats ORDER BY weekly_points DESC LIMIT ?", (ile,))
        rows = await cur.fetchall()
    lines = [f"**{i + 1}.** <@{uid}> — `{pts}` pkt" for i, (uid, pts) in enumerate(rows)] or ["Brak danych"]
    embed = discord.Embed(
        title=f"🏆 TOP {ile} ADMINISTRACJI — COMBOHUB.PL",
        description="\n".join(lines),
        color=discord.Color.gold(),
    )
    embed.set_footer(text="Reset topki w każdą niedzielę o 00:00")
    files = build_asset_files(embed, use_logo=True, use_banner=False)
    ch = interaction.guild.get_channel(cfg.CH_TOP_ADMIN) or interaction.channel
    await ch.send(embed=embed, files=files)
    await interaction.response.send_message("✅ Wysłano topkę.", ephemeral=True)


@bot.tree.command(name="wyniki", description="Wysyła wynik rekrutacji / II etapu")
@app_commands.describe(
    gracz="Osoba, której dotyczy wynik",
    status="zaakceptowane / odrzucone / etap2_tak / etap2_nie",
    uwagi="Uwagi do podania",
)
async def wyniki(interaction: discord.Interaction, gracz: discord.Member, status: str, uwagi: str = "Brak"):
    st = status.lower().strip()
    ch = interaction.guild.get_channel(cfg.CH_RESULTS) or interaction.channel
    if st == "etap2_tak":
        desc = (
            "Gratulacje! Przeszedłeś do **2 etapu rekrutacji**.\n"
            "Utwórz ticket w kategorii **Rekrutacja**.\n"
            f"**Uwagi:** {uwagi}"
        )
        color = discord.Color.green()
    elif st == "etap2_nie":
        desc = (
            "Nie przeszedłeś do **2 etapu rekrutacji**.\n"
            f"**Uwagi:** {uwagi}\n"
            "Kolejne podanie możesz złożyć **raz na tydzień**."
        )
        color = discord.Color.red()
    elif st == "zaakceptowane":
        desc = f"Podanie zostało **zaakceptowane**.\n**Uwagi:** {uwagi}"
        color = discord.Color.green()
    else:
        desc = f"Podanie zostało **odrzucone**.\n**Uwagi:** {uwagi}\nKolejne podanie możesz złożyć **raz na tydzień**."
        color = discord.Color.red()

    embed = discord.Embed(title="📋 Wyniki rekrutacji", description=desc, color=color, timestamp=now_pl())
    embed.set_thumbnail(url=gracz.display_avatar.url)
    files = build_asset_files(embed, use_logo=False, use_banner=True)
    await ch.send(content=gracz.mention, embed=embed, files=files)
    await interaction.response.send_message("✅ Wysłano wynik.", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Brak DISCORD_TOKEN w .env")
    bot.run(TOKEN)
