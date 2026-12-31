import datetime
import discord
from discord import app_commands
from discord.ext import commands

import config as cfg
import db

PL_TZ = db.PL_TZ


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


class ModLogsCog(commands.Cog):
    def __init__(self, bot: commands.Bot, send_log_fn):
        self.bot = bot
        self.send_log_fn = send_log_fn

    async def _find_audit_entry(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int | None = None,
    ) -> discord.AuditLogEntry | None:
        try:
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            async for entry in guild.audit_logs(limit=8, action=action):
                if (now_utc - entry.created_at).total_seconds() > 25:
                    continue
                tid = getattr(entry, "_target_id", None)
                if target_id is None or tid == target_id:
                    return entry
        except (discord.Forbidden, discord.HTTPException, TypeError):
            return None
        return None

    async def log_action(
        self,
        guild: discord.Guild,
        *,
        title: str,
        color: discord.Color,
        target: discord.abc.User,
        actor: discord.abc.User | None,
        reason: str | None = None,
        extra_lines: list[str] | None = None,
    ):
        now = datetime.datetime.now(PL_TZ)
        lines = [
            f"**Użytkownik:** {target.mention} (`{target.id}`)",
            f"**Przez kogo:** {actor.mention if actor else 'System / AutoMod / nieznany'}"
            + (f" (`{actor.id}`)" if actor else ""),
        ]
        if reason:
            lines.append(f"**Powód:** `{reason}`")
        if extra_lines:
            lines.extend(extra_lines)

        embed = discord.Embed(
            title=title,
            description="\n".join(lines)[:4000],
            color=color,
            timestamp=now,
        )
        embed.set_thumbnail(url=target.display_avatar.url)
        if actor:
            embed.set_author(name=f"Moderator: {actor.display_name}", icon_url=actor.display_avatar.url)
        await self.send_log_fn(guild, embed, avatar_user=target)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        if guild.id != cfg.MAIN_GUILD_ID:
            return
        entry = await self._find_audit_entry(guild, discord.AuditLogAction.ban, user.id)
        await self.log_action(
            guild,
            title="🔨 Ban na serwerze",
            color=discord.Color.dark_red(),
            target=user,
            actor=entry.user if entry else None,
            reason=entry.reason if entry else None,
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        if guild.id != cfg.MAIN_GUILD_ID:
            return
        entry = await self._find_audit_entry(guild, discord.AuditLogAction.unban, user.id)
        await self.log_action(
            guild,
            title="🔓 Odbanowano użytkownika",
            color=discord.Color.green(),
            target=user,
            actor=entry.user if entry else None,
            reason=entry.reason if entry else None,
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if member.guild.id != cfg.MAIN_GUILD_ID:
            return
        entry = await self._find_audit_entry(member.guild, discord.AuditLogAction.kick, member.id)
        actor = entry.user if entry else None
        await self.log_action(
            member.guild,
            title="🚪 Wyrzucono z serwera (kick)" if actor else "🚪 Wyjście z serwera",
            color=discord.Color.orange() if actor else discord.Color.dark_grey(),
            target=member,
            actor=actor,
            reason=entry.reason if (entry and entry.reason) else None,
            extra_lines=[f"**Nick:** `{member.display_name}`"],
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.guild.id != cfg.MAIN_GUILD_ID:
            return

        if before.nick != after.nick:
            entry = await self._find_audit_entry(after.guild, discord.AuditLogAction.member_update, after.id)
            await self.log_action(
                after.guild,
                title="🏷️ Zmiana nicku",
                color=discord.Color.teal(),
                target=after,
                actor=entry.user if entry else None,
                reason=entry.reason if entry else None,
                extra_lines=[
                    f"**Przed:** `{before.nick or before.name}`",
                    f"**Po:** `{after.nick or after.name}`",
                ],
            )

        if before.timed_out_until != after.timed_out_until:
            entry = await self._find_audit_entry(after.guild, discord.AuditLogAction.member_update, after.id)
            if after.timed_out_until:
                until_pl = after.timed_out_until.astimezone(PL_TZ)
                dur_txt = _format_duration(
                    after.timed_out_until - datetime.datetime.now(datetime.timezone.utc)
                )
                await self.log_action(
                    after.guild,
                    title="⏳ Przerwa / Mute (timeout)",
                    color=discord.Color.red(),
                    target=after,
                    actor=entry.user if entry else None,
                    reason=entry.reason if entry else None,
                    extra_lines=[
                        f"**Czas trwania:** `{dur_txt}`",
                        f"**Koniec:** `{until_pl.strftime('%d.%m.%Y %H:%M')}`",
                    ],
                )
            else:
                await self.log_action(
                    after.guild,
                    title="✅ Zdjęto przerwę / mute",
                    color=discord.Color.green(),
                    target=after,
                    actor=entry.user if entry else None,
                    reason=entry.reason if entry else None,
                )

    @app_commands.command(name="backup_nadaj", description="Rejestruje i loguje nadanie backupu graczowi")
    @app_commands.describe(
        gracz="Gracz na Discordzie",
        nick_mc="Nick w Minecraft",
        powod="Powód / ID ticketu",
        zawartosc="Co zostało przywrócone (np. EQ, klata, działka)",
    )
    async def backup_nadaj(
        self,
        interaction: discord.Interaction,
        gracz: discord.Member,
        nick_mc: str,
        powod: str,
        zawartosc: str = "Standardowy backup",
    ):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        if not any(r.id in cfg.STAFF_TICKET_CLAIMERS for r in interaction.user.roles):
            await interaction.response.send_message("❌ Brak uprawnień.", ephemeral=True)
            return

        await self.log_action(
            interaction.guild,
            title="📦 Nadano backup",
            color=discord.Color.blurple(),
            target=gracz,
            actor=interaction.user,
            reason=powod,
            extra_lines=[
                f"**Nick MC:** `{nick_mc}`",
                f"**Zawartość:** `{zawartosc}`",
            ],
        )
        await interaction.response.send_message(
            f"✅ Zalogowano nadanie backupu dla **`{nick_mc}`** ({gracz.mention}).",
            ephemeral=True,
        )
