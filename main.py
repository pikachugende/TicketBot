import os
import io
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

# Optional: load .env locally if available (ignored in container if not present)
try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv()
except Exception:
    pass

# ---------- Konfiguration ----------
LOG_LEVEL = os.getenv("BOT_LOG_LEVEL", "INFO").upper()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
GUILD_ID = int(os.getenv("GUILD_ID", "0")) or None
TICKET_CATEGORY_ID = int(os.getenv("TICKET_CATEGORY_ID", "0")) or None
STAFF_ROLE_ID = int(os.getenv("STAFF_ROLE_ID", "0")) or None
LOG_CHANNEL_ID = int(os.getenv("TICKET_LOG_CHANNEL_ID", "0")) or None

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("ticket-bot")


class TicketBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.members = True  # Für Rollenprüfung und Member-Infos
        intents.messages = True

        super().__init__(command_prefix=commands.when_mentioned_or("!"), intents=intents)

        self.guild_id: Optional[int] = GUILD_ID
        self.ticket_category_id: Optional[int] = TICKET_CATEGORY_ID
        self.staff_role_id: Optional[int] = STAFF_ROLE_ID
        self.log_channel_id: Optional[int] = LOG_CHANNEL_ID

        self.panel_button_custom_id = "ticket_open_button_v1"
        self.close_button_custom_id = "ticket_close_button_v1"
        self._synced = False

    async def setup_hook(self):
        # Persistente Views registrieren (Buttons funktionieren nach Neustart)
        self.add_view(TicketPanelView(self))
        # Commands schnell in einer Guild synchronisieren, falls GUILD_ID gesetzt
        if self.guild_id:
            try:
                await self.tree.sync(guild=discord.Object(id=self.guild_id))
                self._synced = True
                logger.info("Slash-Commands für Guild %s synchronisiert.", self.guild_id)
            except Exception as e:
                logger.exception("Konnte Slash-Commands nicht synchronisieren: %s", e)
        else:
            try:
                await self.tree.sync()
                self._synced = True
                logger.info("Slash-Commands global synchronisiert (kann bis zu 1h dauern).")
            except Exception as e:
                logger.exception("Konnte globale Slash-Commands nicht synchronisieren: %s", e)

    async def on_ready(self):
        logger.info("Eingeloggt als %s (%s)", self.user, self.user and self.user.id)

    # Hilfsfunktionen
    def get_staff_role(self, guild: discord.Guild) -> Optional[discord.Role]:
        if self.staff_role_id:
            role = guild.get_role(self.staff_role_id)
            if role:
                return role
        # Fallback: versuche standardmäßigen Rollennamen
        for name in ("Support", "Team", "Staff"):
            role = discord.utils.get(guild.roles, name=name)
            if role:
                return role
        return None

    def is_staff(self, member: discord.Member) -> bool:
        role = self.get_staff_role(member.guild)
        if role and role in member.roles:
            return True
        perms = member.guild_permissions
        return perms.manage_guild or perms.manage_channels or perms.administrator

    async def get_or_create_ticket_category(self, guild: discord.Guild) -> discord.CategoryChannel:
        # Falls Category-ID konfiguriert ist und existiert, nutze diese
        if self.ticket_category_id:
            cat = guild.get_channel(self.ticket_category_id)
            if isinstance(cat, discord.CategoryChannel):
                return cat

        # Sonst suche nach bestehender "Tickets"-Kategorie
        for candidate in guild.categories:
            if candidate.name.lower().startswith("tickets"):
                # Merke ID für diese Laufzeit
                self.ticket_category_id = candidate.id
                return candidate

        # Erstelle neue Kategorie
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
        staff_role = self.get_staff_role(guild)
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        category = await guild.create_category("Tickets", overwrites=overwrites, reason="Ticket-Kategorie automatisch erstellt")
        self.ticket_category_id = category.id
        return category

    async def find_existing_ticket(self, guild: discord.Guild, user: discord.abc.User) -> Optional[discord.TextChannel]:
        # Ticket-Kanal wird am Topic erkannt: ticket:user:<id>
        key = f"ticket:user:{user.id}"
        for ch in guild.text_channels:
            if ch.topic and key in ch.topic:
                return ch
        return None

    async def create_transcript_file(self, channel: discord.TextChannel) -> Optional[discord.File]:
        try:
            lines = []
            async for msg in channel.history(limit=None, oldest_first=True):
                author = f"{msg.author.display_name}#{msg.author.discriminator}" if isinstance(msg.author, discord.User) or isinstance(msg.author, discord.Member) else str(msg.author)
                ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
                content = msg.content or ""
                attachments = " " + " ".join(att.url for att in msg.attachments) if msg.attachments else ""
                lines.append(f"[{ts}] {author}: {content}{attachments}")
            if not lines:
                lines.append("<Keine Nachrichten>")
            buf = io.StringIO("\n".join(lines))
            buf.seek(0)
            filename = f"transcript-{channel.name}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.txt"
            return discord.File(fp=io.BytesIO(buf.getvalue().encode('utf-8')), filename=filename)
        except Exception as e:
            logger.warning("Transcript-Erstellung fehlgeschlagen: %s", e)
            return None


class TicketPanelView(discord.ui.View):
    def __init__(self, bot: TicketBot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Ticket eröffnen", style=discord.ButtonStyle.green, emoji="🎫", custom_id="ticket_open_button_v1")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):  # type: ignore[override]
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("Nur auf dem Server verfügbar.", ephemeral=True)

        guild = interaction.guild
        existing = await self.bot.find_existing_ticket(guild, interaction.user)
        if existing:
            return await interaction.response.send_message(f"Du hast bereits ein offenes Ticket: {existing.mention}", ephemeral=True)

        category = await self.bot.get_or_create_ticket_category(guild)

        staff_role = self.bot.get_staff_role(guild)
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True),
        }
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True)

        safe_name = f"ticket-{interaction.user.name}".lower()
        try:
            channel = await guild.create_text_channel(
                name=safe_name[:90],
                category=category,
                overwrites=overwrites,
                topic=f"ticket:user:{interaction.user.id} | erstellt am {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
                reason=f"Ticket von {interaction.user} erstellt",
            )
        except discord.Forbidden:
            return await interaction.response.send_message("Mir fehlen Berechtigungen zum Erstellen eines Ticket-Kanals.", ephemeral=True)
        except Exception as e:
            logger.exception("Fehler beim Erstellen des Ticket-Kanals: %s", e)
            return await interaction.response.send_message("Unerwarteter Fehler beim Erstellen des Tickets.", ephemeral=True)

        await interaction.response.send_message(f"Dein Ticket wurde erstellt: {channel.mention}", ephemeral=True)

        embed = discord.Embed(
            title="Willkommen im Ticket",
            description=(
                "Beschreibe bitte dein Anliegen möglichst genau. Ein Team-Mitglied wird sich bald melden.\n\n"
                "• Nutze den Button unten, um das Ticket zu schließen, wenn dein Anliegen erledigt ist.\n"
                "• Sende ggf. Screenshots/Dateien, die helfen könnten."
            ),
            color=discord.Color.green(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text=f"Erstellt von {interaction.user.display_name}")

        view = TicketControlsView(self.bot, opener_id=interaction.user.id)
        await channel.send(content=(staff_role.mention if staff_role else ""), embed=embed, view=view, silent=True)


class ConfirmCloseView(discord.ui.View):
    def __init__(self, on_confirm):
        super().__init__(timeout=30)
        self.on_confirm = on_confirm

    @discord.ui.button(label="Ja, schließen", style=discord.ButtonStyle.danger, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):  # type: ignore[override]
        await interaction.response.defer(ephemeral=True)
        await self.on_confirm(interaction)
        self.stop()

    @discord.ui.button(label="Abbrechen", style=discord.ButtonStyle.secondary, emoji="❌")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):  # type: ignore[override]
        await interaction.response.edit_message(content="Ticket-Schließung abgebrochen.", view=None)
        self.stop()


class TicketControlsView(discord.ui.View):
    def __init__(self, bot: TicketBot, opener_id: int):
        super().__init__(timeout=None)
        self.bot = bot
        self.opener_id = opener_id

    def _is_opener_or_staff(self, member: discord.Member) -> bool:
        return member.id == self.opener_id or self.bot.is_staff(member)

    @discord.ui.button(label="Ticket schließen", style=discord.ButtonStyle.red, emoji="🔒", custom_id="ticket_close_button_v1")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):  # type: ignore[override]
        if not interaction.guild or not isinstance(interaction.user, discord.Member) or not isinstance(interaction.channel, discord.TextChannel):
            return await interaction.response.send_message("Nicht verfügbar.", ephemeral=True)

        if not self._is_opener_or_staff(interaction.user):
            return await interaction.response.send_message("Du darfst dieses Ticket nicht schließen.", ephemeral=True)

        async def do_close(_: discord.Interaction):
            ch: discord.TextChannel = interaction.channel  # type: ignore[assignment]

            await interaction.followup.send(content="Ticket wird geschlossen…", ephemeral=True)

            file = await self.bot.create_transcript_file(ch)

            # Log an Logging-Kanal
            if self.bot.log_channel_id:
                log_ch = interaction.guild.get_channel(self.bot.log_channel_id)
                if isinstance(log_ch, discord.TextChannel):
                    embed = discord.Embed(
                        title="Ticket geschlossen",
                        description=f"{ch.mention} wurde geschlossen.",
                        color=discord.Color.red(),
                        timestamp=datetime.now(timezone.utc),
                    )
                    embed.add_field(name="Erstellt von", value=f"<@{self.opener_id}>")
                    embed.add_field(name="Geschlossen von", value=interaction.user.mention)
                    try:
                        if file:
                            await log_ch.send(embed=embed, file=file)
                        else:
                            await log_ch.send(embed=embed)
                    except Exception as e:
                        logger.warning("Konnte Log nicht senden: %s", e)

            # Versuche DM an den Ersteller
            try:
                user = await interaction.client.fetch_user(self.opener_id)
                if user:
                    try:
                        if file:
                            await user.send(content="Dein Ticket wurde geschlossen. Hier ist das Transcript:", file=file)
                        else:
                            await user.send(content="Dein Ticket wurde geschlossen.")
                    except Exception:
                        pass
            except Exception:
                pass

            await asyncio.sleep(1)
            try:
                await ch.delete(reason=f"Ticket von {interaction.user} geschlossen")
            except Exception as e:
                logger.warning("Konnte Ticket-Kanal nicht löschen: %s", e)

        view = ConfirmCloseView(on_confirm=do_close)
        await interaction.response.send_message("Bist du sicher, dass du dieses Ticket schließen möchtest?", view=view, ephemeral=True)


bot = TicketBot()


# ---------- Slash-Commands ----------
@bot.tree.command(name="tickets-setup", description="Ticket-Panel in diesem Kanal senden")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.guilds(discord.Object(id=GUILD_ID)) if GUILD_ID else (lambda f: f)
async def tickets_setup(interaction: discord.Interaction, titel: Optional[str] = None, beschreibung: Optional[str] = None):
    if not interaction.guild:
        return await interaction.response.send_message("Nur auf dem Server verfügbar.", ephemeral=True)

    title = titel or "Support-Tickets"
    desc = beschreibung or "Klicke auf den Button, um ein Ticket zu eröffnen."

    embed = discord.Embed(title=title, description=desc, color=discord.Color.blurple())
    embed.set_footer(text="Ticket-System")

    await interaction.response.send_message("Panel gesendet.", ephemeral=True)
    await interaction.channel.send(embed=embed, view=TicketPanelView(bot))  # type: ignore[arg-type]


@bot.tree.command(name="ping", description="Zeigt die Latenz des Bots an")
@app_commands.guilds(discord.Object(id=GUILD_ID)) if GUILD_ID else (lambda f: f)
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! Latenz: {round(bot.latency * 1000)}ms", ephemeral=True)


# ---------- Start ----------
if __name__ == "__main__":
    if not DISCORD_TOKEN:
        logger.error("DISCORD_TOKEN ist nicht gesetzt. Bitte Umgebungsvariable konfigurieren.")
        raise SystemExit(1)

    # Optional: uvloop auf Linux
    try:
        import uvloop  # type: ignore
        uvloop.install()
    except Exception:
        pass

    try:
        bot.run(DISCORD_TOKEN)
    except KeyboardInterrupt:
        logger.info("Bot gestoppt (KeyboardInterrupt)")
