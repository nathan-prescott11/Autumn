"""Multi-server Discord moderation and community bot.

Install: pip install -U discord.py python-dotenv
Set BOT_TOKEN in a .env file. Optional: MINECRAFT_SERVER_IP.
Guild-specific settings are stored in bot_settings.sqlite3 automatically.
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name('.env'))
TOKEN = os.getenv('BOT_TOKEN')
SERVER_IP = os.getenv('MINECRAFT_SERVER_IP', 'Not configured')
DB_PATH = Path(__file__).with_name('bot_settings.sqlite3')
PREFIX = '!'

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.moderation = True

bot = commands.Bot(command_prefix=commands.when_mentioned_or(PREFIX), intents=intents,
                   help_command=None, case_insensitive=True)

# ------------------------------- Database ----------------------------------

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.execute('''CREATE TABLE IF NOT EXISTS guild_config (
            guild_id INTEGER PRIMARY KEY, owner_role_id INTEGER, admin_role_id INTEGER,
            antinuke_log_id INTEGER, moderation_log_id INTEGER, welcome_channel_id INTEGER,
            goodbye_channel_id INTEGER, console_channel_id INTEGER)''')
        con.execute('''CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER,
            moderator_id INTEGER, reason TEXT, created_at TEXT)''')
        con.execute('''CREATE TABLE IF NOT EXISTS tickets (
            channel_id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER,
            claimed_by INTEGER, created_at TEXT)''')
        con.execute('''CREATE TABLE IF NOT EXISTS blocked_terms (
            guild_id INTEGER, term TEXT, PRIMARY KEY (guild_id, term))''')


def config(guild_id: int) -> dict:
    with db() as con:
        row = con.execute('SELECT * FROM guild_config WHERE guild_id=?', (guild_id,)).fetchone()
        return dict(row) if row else {'guild_id': guild_id}


def set_config(guild_id: int, key: str, value: Optional[int]):
    allowed = {'owner_role_id', 'admin_role_id', 'antinuke_log_id', 'moderation_log_id',
               'welcome_channel_id', 'goodbye_channel_id', 'console_channel_id'}
    if key not in allowed:
        raise ValueError('Invalid setting')
    with db() as con:
        con.execute('INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)', (guild_id,))
        con.execute(f'UPDATE guild_config SET {key}=? WHERE guild_id=?', (value, guild_id))


def has_role(member: discord.Member, role_id: Optional[int]) -> bool:
    return bool(role_id and any(r.id == role_id for r in member.roles))


def is_owner_role():
    async def predicate(ctx):
        if ctx.guild is None:
            return False
        return ctx.author.id == ctx.guild.owner_id or has_role(ctx.author, config(ctx.guild.id).get('owner_role_id'))
    return commands.check(predicate)


def is_admin_role():
    async def predicate(ctx):
        if ctx.guild is None:
            return False
        cfg = config(ctx.guild.id)
        return (ctx.author.id == ctx.guild.owner_id or
                has_role(ctx.author, cfg.get('owner_role_id')) or
                has_role(ctx.author, cfg.get('admin_role_id')))
    return commands.check(predicate)


# ------------------------------- Embeds ------------------------------------

BOT_COLOR = discord.Color.from_rgb(83, 109, 254)


def embed(title: str, description: str = '', color: discord.Color = BOT_COLOR) -> discord.Embed:
    e = discord.Embed(title=title, description=description, color=color,
                      timestamp=datetime.now(timezone.utc))
    e.set_footer(text='Community Protection • Multi-server Bot')
    return e


async def send_log(guild: discord.Guild, setting: str, e: discord.Embed):
    channel_id = config(guild.id).get(setting)
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel and hasattr(channel, 'send'):
        try:
            await channel.send(embed=e)
        except discord.HTTPException:
            pass


async def reply_error(ctx, message: str):
    await ctx.reply(embed=embed('Unable to complete', message, discord.Color.red()), mention_author=False)


# -------------------------- Anti-nuke protection ---------------------------

# More than 10 actions by one executor in 10 minutes triggers one response.
ANTI_NUKE_LIMIT = 10
ANTI_NUKE_WINDOW = 600
activity = defaultdict(deque)
handled_audit_entries = deque(maxlen=1000)
active_incidents = set()


async def process_audit_action(guild: discord.Guild, action: str):
    await asyncio.sleep(1.5)  # allow Discord's audit log to update
    try:
        audit_action = discord.AuditLogAction.ban if action == 'ban' else discord.AuditLogAction.kick
        entries = [entry async for entry in guild.audit_logs(limit=25, action=audit_action)]
    except (discord.Forbidden, discord.HTTPException):
        return

    now = time.time()
    for entry in entries:
        if entry.id in handled_audit_entries:
            continue
        if (datetime.now(timezone.utc) - entry.created_at).total_seconds() > ANTI_NUKE_WINDOW:
            continue
        handled_audit_entries.append(entry.id)
        actor_id = entry.user.id if entry.user else None
        if not actor_id or actor_id == guild.owner_id or (bot.user and actor_id == bot.user.id):
            continue
        key = (guild.id, actor_id, action)
        q = activity[key]
        q.append(now)
        while q and now - q[0] > ANTI_NUKE_WINDOW:
            q.popleft()
        if len(q) > ANTI_NUKE_LIMIT:
            await trigger_antinuke(guild, entry.user, action, len(q))
            q.clear()


async def trigger_antinuke(guild: discord.Guild, actor: discord.User, action: str, count: int):
    incident_key = (guild.id, actor.id, action)
    if incident_key in active_incidents:
        return
    active_incidents.add(incident_key)
    try:
        action_name = 'mass bans' if action == 'ban' else 'mass kicks'
        e = embed('🚨 Anti-Nuke Triggered',
                  f'Potentially destructive activity was detected in **{guild.name}**.',
                  discord.Color.red())
        e.add_field(name='Detected activity', value=f'**{count}** {action_name} in 10 minutes', inline=True)
        e.add_field(name='Executor', value=f'{actor.mention}\n`{actor.id}`', inline=True)
        e.add_field(name='Response', value='The bot attempted to remove the executor. Check role hierarchy and permissions if this failed.', inline=False)
        await send_log(guild, 'antinuke_log_id', e)

        owner = guild.owner
        if owner:
            try:
                dm = embed('🚨 Anti-Nuke Alert',
                           f'Your server **{guild.name}** triggered Anti-Nuke protection.\n'
                           f'Executor: **{actor}** (`{actor.id}`)\nActivity: **{count} {action_name}** within 10 minutes.',
                           discord.Color.red())
                await owner.send(embed=dm)
            except discord.Forbidden:
                pass

        member = guild.get_member(actor.id)
        if member is None:
            try:
                member = await guild.fetch_member(actor.id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None
        me = guild.me
        if member and me and me.guild_permissions.kick_members and member.top_role < me.top_role:
            try:
                await member.kick(reason=f'Anti-Nuke: {count} {action_name} within 10 minutes')
            except discord.HTTPException:
                pass
    finally:
        active_incidents.discard(incident_key)


@bot.event
async def on_member_ban(guild: discord.Guild, user: discord.User):
    await process_audit_action(guild, 'ban')


# ------------------------------ Moderation ---------------------------------

INVITE_RE = re.compile(r'(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/[\w-]+', re.I)
# Filter terms are configured independently in each server with !blockword.


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    cfg = config(message.guild.id)
    if INVITE_RE.search(message.content) and not message.author.guild_permissions.manage_messages:
        try:
            await message.delete()
            await message.channel.send(f'{message.author.mention}, invite links are not allowed here.', delete_after=6)
            await send_log(message.guild, 'moderation_log_id', embed('Invite link removed',
                f'Member: {message.author.mention}\nChannel: {message.channel.mention}', discord.Color.orange()))
        except discord.Forbidden:
            pass
        return

    lowered = message.content.casefold()
    with db() as con:
        terms = [row['term'] for row in con.execute('SELECT term FROM blocked_terms WHERE guild_id=?', (message.guild.id,)).fetchall()]
    if any(term in lowered for term in terms):
        try:
            await message.delete()
            await message.channel.send(f'{message.author.mention}, please keep the conversation respectful.', delete_after=6)
            await send_log(message.guild, 'moderation_log_id', embed('Abusive language removed',
                f'Member: {message.author.mention}\nChannel: {message.channel.mention}', discord.Color.orange()))
        except discord.Forbidden:
            pass
        return

    # !!!<command> forwards a Minecraft command to the configured console channel.
    if message.content.startswith('!!!'):
        command_text = message.content[3:].strip()
        console_id = cfg.get('console_channel_id')
        console = message.guild.get_channel(console_id) if console_id else None
        if command_text and console:
            if has_role(message.author, cfg.get('admin_role_id')) or has_role(message.author, cfg.get('owner_role_id')) or message.author.id == message.guild.owner_id:
                try:
                    await console.send(command_text[:1900])
                    await message.add_reaction('✅')
                except discord.HTTPException:
                    await message.reply('Could not send that command to the console channel.', mention_author=False)
            else:
                await message.reply('You do not have permission to use console commands.', mention_author=False)
        elif command_text:
            await message.reply('Console channel is not configured. An owner can use `!consolechannel #channel`.', mention_author=False)
        return

    await bot.process_commands(message)


@bot.event
async def on_message_delete(message: discord.Message):
    if message.guild and not message.author.bot:
        e = embed('Message deleted', f'Author: {message.author.mention}\nChannel: {message.channel.mention}')
        content = message.content[:1000] if message.content else '*No text content*'
        e.add_field(name='Content', value=content, inline=False)
        await send_log(message.guild, 'moderation_log_id', e)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if before.guild and not before.author.bot and before.content != after.content:
        e = embed('Message edited', f'Author: {before.author.mention}\nChannel: {before.channel.mention}')
        e.add_field(name='Before', value=(before.content or '*Empty*')[:900], inline=False)
        e.add_field(name='After', value=(after.content or '*Empty*')[:900], inline=False)
        await send_log(before.guild, 'moderation_log_id', e)


@bot.event
async def on_member_join(member: discord.Member):
    channel_id = config(member.guild.id).get('welcome_channel_id')
    channel = member.guild.get_channel(channel_id) if channel_id else None
    if channel:
        e = embed('Welcome!', f'Welcome to **{member.guild.name}**, {member.mention}!\nYou are member **#{member.guild.member_count}**.')
        e.set_thumbnail(url=member.display_avatar.url)
        await channel.send(embed=e)


@bot.event
async def on_member_remove(member: discord.Member):
    # A member removal may be a voluntary leave; only a matching kick audit entry counts.
    await process_audit_action(member.guild, 'kick')
    channel_id = config(member.guild.id).get('goodbye_channel_id')
    channel = member.guild.get_channel(channel_id) if channel_id else None
    if channel:
        await channel.send(embed=embed('Member left', f'**{discord.utils.escape_markdown(str(member))}** has left the server.', discord.Color.orange()))


# ------------------------------- Commands ----------------------------------

@bot.command(name='help')
async def help_command(ctx):
    e = embed('Bot Commands', 'Prefix: `!`')
    e.add_field(name='Information', value='`!ping` `!ip` `!userinfo [member]` `!serverinfo`', inline=False)
    e.add_field(name='Moderation', value='`!warn @member reason` `!warnings @member` `!clearwarnings @member`\n`!timeout @member minutes reason` `!untimeout @member` `!kick @member reason` `!ban @member reason` `!purge amount`\n`!blockword term` `!unblockword term`', inline=False)
    e.add_field(name='Configuration', value='`!owner ROLE_ID` `!admin ROLE_ID` `!antinukelog #channel` `!moderationlog #channel`\n`!welcome #channel` `!goodbye #channel` `!consolechannel #channel`', inline=False)
    e.add_field(name='Tickets', value='`!ticketpanel` `!close [reason]` `!rename ticket-name` — ticket tools.\n`!report @member reason` — send a report to the moderation log.', inline=False)
    e.add_field(name='Minecraft', value='`!!!<command>` — send a command to the configured console channel (admin/owner role required).', inline=False)
    await ctx.reply(embed=e, mention_author=False)


@bot.command()
async def ping(ctx):
    await ctx.reply(embed=embed('Pong!', f'Latency: **{round(bot.latency * 1000)} ms**'), mention_author=False)


@bot.command()
async def ip(ctx):
    await ctx.reply(embed=embed('Minecraft Server IP', f'`{SERVER_IP}`'), mention_author=False)


@bot.command()
async def owner(ctx, role_id: int):
    if ctx.author.id != ctx.guild.owner_id:
        return await reply_error(ctx, 'Only the actual Discord server owner can set the trusted owner role.')
    role = ctx.guild.get_role(role_id)
    if not role:
        return await reply_error(ctx, 'I could not find that role in this server.')
    set_config(ctx.guild.id, 'owner_role_id', role.id)
    await ctx.reply(embed=embed('Owner role configured', f'{role.mention} can manage the bot configuration.'), mention_author=False)


@bot.command()
@is_owner_role()
async def admin(ctx, role_id: int):
    role = ctx.guild.get_role(role_id)
    if not role:
        return await reply_error(ctx, 'I could not find that role in this server.')
    set_config(ctx.guild.id, 'admin_role_id', role.id)
    await ctx.reply(embed=embed('Admin role configured', f'{role.mention} can use staff bot commands.'), mention_author=False)


async def configure_channel(ctx, key: str, channel: discord.TextChannel, label: str):
    set_config(ctx.guild.id, key, channel.id)
    await ctx.reply(embed=embed(f'{label} configured', f'Messages will be sent to {channel.mention}.'), mention_author=False)


@bot.command(name='antinukelog')
@is_owner_role()
async def antinukelog(ctx, channel: discord.TextChannel):
    await configure_channel(ctx, 'antinuke_log_id', channel, 'Anti-Nuke log')


@bot.command(name='moderationlog')
@is_owner_role()
async def moderationlog(ctx, channel: discord.TextChannel):
    await configure_channel(ctx, 'moderation_log_id', channel, 'Moderation log')


@bot.command(name='welcome')
@is_owner_role()
async def welcome_channel(ctx, channel: discord.TextChannel):
    await configure_channel(ctx, 'welcome_channel_id', channel, 'Welcome channel')


@bot.command(name='goodbye')
@is_owner_role()
async def goodbye_channel(ctx, channel: discord.TextChannel):
    await configure_channel(ctx, 'goodbye_channel_id', channel, 'Goodbye channel')


@bot.command(name='consolechannel')
@is_owner_role()
async def console_channel(ctx, channel: discord.TextChannel):
    await configure_channel(ctx, 'console_channel_id', channel, 'Minecraft console channel')


@bot.command()
@is_admin_role()
async def warn(ctx, member: discord.Member, *, reason: str = 'No reason provided'):
    with db() as con:
        con.execute('INSERT INTO warnings (guild_id,user_id,moderator_id,reason,created_at) VALUES (?,?,?,?,?)',
                    (ctx.guild.id, member.id, ctx.author.id, reason[:500], datetime.now(timezone.utc).isoformat()))
    await ctx.reply(embed=embed('Warning issued', f'{member.mention} was warned.\n**Reason:** {reason}'), mention_author=False)
    await send_log(ctx.guild, 'moderation_log_id', embed('Member warned', f'Member: {member.mention}\nModerator: {ctx.author.mention}\nReason: {reason}', discord.Color.orange()))
    try:
        await member.send(embed=embed(f'Warning in {ctx.guild.name}', f'Reason: {reason}', discord.Color.orange()))
    except discord.Forbidden:
        pass


@bot.command()
@is_admin_role()
async def warnings(ctx, member: discord.Member):
    with db() as con:
        rows = con.execute('SELECT moderator_id,reason,created_at FROM warnings WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10',
                           (ctx.guild.id, member.id)).fetchall()
    e = embed(f'Warnings — {member}', f'Total shown: **{len(rows)}**')
    for i, row in enumerate(rows, 1):
        e.add_field(name=f'#{i} • {row["created_at"][:10]}', value=f'{row["reason"]}\nModerator ID: `{row["moderator_id"]}`', inline=False)
    await ctx.reply(embed=e, mention_author=False)


@bot.command(name='clearwarnings')
@is_admin_role()
async def clear_warnings(ctx, member: discord.Member):
    with db() as con:
        cur = con.execute('DELETE FROM warnings WHERE guild_id=? AND user_id=?', (ctx.guild.id, member.id))
    await ctx.reply(embed=embed('Warnings cleared', f'Removed **{cur.rowcount}** warning(s) for {member.mention}.'), mention_author=False)


@bot.command(name='blockword')
@is_admin_role()
async def blockword(ctx, *, term: str):
    term = term.strip().casefold()
    if len(term) < 3 or len(term) > 60:
        return await reply_error(ctx, 'A blocked term must be 3–60 characters.')
    with db() as con:
        con.execute('INSERT OR IGNORE INTO blocked_terms (guild_id,term) VALUES (?,?)', (ctx.guild.id, term))
    await ctx.reply(embed=embed('Filter term added', f'New messages containing `{discord.utils.escape_markdown(term)}` will be removed.'), mention_author=False)


@bot.command(name='unblockword')
@is_admin_role()
async def unblockword(ctx, *, term: str):
    term = term.strip().casefold()
    with db() as con:
        cur = con.execute('DELETE FROM blocked_terms WHERE guild_id=? AND term=?', (ctx.guild.id, term))
    await ctx.reply(embed=embed('Filter term removed', f'Removed **{cur.rowcount}** matching term(s).'), mention_author=False)


@bot.command()
@is_admin_role()
async def timeout(ctx, member: discord.Member, minutes: int, *, reason: str = 'No reason provided'):
    if minutes < 1 or minutes > 40320:
        return await reply_error(ctx, 'Choose a duration from 1 to 40,320 minutes (28 days).')
    try:
        await member.timeout(timedelta(minutes=minutes), reason=f'{ctx.author}: {reason}')
    except discord.Forbidden:
        return await reply_error(ctx, 'I cannot timeout that member. Check my permissions and role hierarchy.')
    await ctx.reply(embed=embed('Member timed out', f'{member.mention} • **{minutes} minutes**\nReason: {reason}'), mention_author=False)
    await send_log(ctx.guild, 'moderation_log_id', embed('Timeout applied', f'Member: {member.mention}\nModerator: {ctx.author.mention}\nDuration: {minutes} minutes\nReason: {reason}', discord.Color.orange()))


@bot.command()
@is_admin_role()
async def untimeout(ctx, member: discord.Member, *, reason: str = 'No reason provided'):
    try:
        await member.timeout(None, reason=f'{ctx.author}: {reason}')
    except discord.Forbidden:
        return await reply_error(ctx, 'I cannot remove that timeout. Check permissions and role hierarchy.')
    await ctx.reply(embed=embed('Timeout removed', f'{member.mention} can speak again.\nReason: {reason}'), mention_author=False)


@bot.command()
@is_admin_role()
async def kick(ctx, member: discord.Member, *, reason: str = 'No reason provided'):
    try:
        await member.kick(reason=f'{ctx.author}: {reason}')
    except discord.Forbidden:
        return await reply_error(ctx, 'I cannot kick that member. Check permissions and role hierarchy.')
    await ctx.reply(embed=embed('Member kicked', f'**{member}**\nReason: {reason}', discord.Color.orange()), mention_author=False)
    await send_log(ctx.guild, 'moderation_log_id', embed('Member kicked', f'Member: {member}\nModerator: {ctx.author.mention}\nReason: {reason}', discord.Color.orange()))


@bot.command()
@is_admin_role()
async def ban(ctx, member: discord.Member, *, reason: str = 'No reason provided'):
    try:
        await member.ban(reason=f'{ctx.author}: {reason}', delete_message_seconds=0)
    except discord.Forbidden:
        return await reply_error(ctx, 'I cannot ban that member. Check permissions and role hierarchy.')
    await ctx.reply(embed=embed('Member banned', f'**{member}**\nReason: {reason}', discord.Color.red()), mention_author=False)
    await send_log(ctx.guild, 'moderation_log_id', embed('Member banned', f'Member: {member}\nModerator: {ctx.author.mention}\nReason: {reason}', discord.Color.red()))


@bot.command()
@is_admin_role()
async def purge(ctx, amount: int):
    if amount < 1 or amount > 100:
        return await reply_error(ctx, 'Choose an amount from 1 to 100.')
    try:
        deleted = await ctx.channel.purge(limit=amount + 1)
        msg = await ctx.send(embed=embed('Messages deleted', f'Deleted **{max(0, len(deleted)-1)}** messages.'))
        await msg.delete(delay=5)
    except discord.Forbidden:
        await reply_error(ctx, 'I need Manage Messages permission in this channel.')


@bot.command()
async def userinfo(ctx, member: discord.Member = None):
    member = member or ctx.author
    e = embed(f'User Information — {member}', f'ID: `{member.id}`')
    e.set_thumbnail(url=member.display_avatar.url)
    e.add_field(name='Account created', value=discord.utils.format_dt(member.created_at, 'R'), inline=True)
    e.add_field(name='Joined server', value=discord.utils.format_dt(member.joined_at, 'R') if member.joined_at else 'Unknown', inline=True)
    e.add_field(name='Top role', value=member.top_role.mention, inline=True)
    e.add_field(name='Bot', value='Yes' if member.bot else 'No', inline=True)
    await ctx.reply(embed=e, mention_author=False)


@bot.command()
async def serverinfo(ctx):
    g = ctx.guild
    e = embed(f'Server Information — {g.name}', f'ID: `{g.id}`')
    if g.icon:
        e.set_thumbnail(url=g.icon.url)
    e.add_field(name='Members', value=str(g.member_count), inline=True)
    e.add_field(name='Owner', value=f'<@{g.owner_id}>', inline=True)
    e.add_field(name='Created', value=discord.utils.format_dt(g.created_at, 'D'), inline=True)
    e.add_field(name='Channels', value=str(len(g.channels)), inline=True)
    e.add_field(name='Roles', value=str(len(g.roles)), inline=True)
    await ctx.reply(embed=e, mention_author=False)


# ------------------------------- Tickets -----------------------------------

class TicketPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label='Create a ticket', style=discord.ButtonStyle.primary,
                       emoji='🎫', custom_id='community_bot:create_ticket')
    async def create_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message('This can only be used in a server.', ephemeral=True)
        existing = discord.utils.get(guild.text_channels, topic=f'ticket-owner:{interaction.user.id}')
        if existing:
            return await interaction.response.send_message(f'You already have a ticket: {existing.mention}', ephemeral=True)
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, read_message_history=True),
        }
        cfg = config(guild.id)
        staff_role_id = cfg.get('admin_role_id') or cfg.get('owner_role_id')
        staff_role = guild.get_role(staff_role_id) if staff_role_id else None
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        try:
            channel = await guild.create_text_channel(f'ticket-{interaction.user.name[:30]}',
                overwrites=overwrites, topic=f'ticket-owner:{interaction.user.id}')
            with db() as con:
                con.execute('INSERT OR REPLACE INTO tickets (channel_id,guild_id,user_id,created_at) VALUES (?,?,?,?)',
                            (channel.id, guild.id, interaction.user.id, datetime.now(timezone.utc).isoformat()))
            e = embed('Support ticket', f'{interaction.user.mention}, describe what you need help with.\nA staff member will respond here.')
            await channel.send(content=interaction.user.mention, embed=e, view=TicketControls())
            await interaction.response.send_message(f'Your ticket is ready: {channel.mention}', ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message('I need Manage Channels and channel permissions to create tickets.', ephemeral=True)


class TicketControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label='Close ticket', style=discord.ButtonStyle.danger,
                       emoji='🔒', custom_id='community_bot:close_ticket')
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message('This is not a ticket channel.', ephemeral=True)
        with db() as con:
            row = con.execute('SELECT user_id FROM tickets WHERE channel_id=?', (channel.id,)).fetchone()
        if not row:
            return await interaction.response.send_message('Ticket record not found.', ephemeral=True)
        cfg = config(interaction.guild.id)
        is_staff = (isinstance(interaction.user, discord.Member) and
                    (interaction.user.id == interaction.guild.owner_id or
                     has_role(interaction.user, cfg.get('owner_role_id')) or
                     has_role(interaction.user, cfg.get('admin_role_id'))))
        if interaction.user.id != row['user_id'] and not is_staff:
            return await interaction.response.send_message('Only the ticket creator or staff can close this ticket.', ephemeral=True)
        await interaction.response.send_message('Ticket will close in 5 seconds.')
        with db() as con:
            con.execute('DELETE FROM tickets WHERE channel_id=?', (channel.id,))
        await asyncio.sleep(5)
        try:
            await channel.delete(reason=f'Ticket closed by {interaction.user}')
        except discord.HTTPException:
            pass


@bot.command()
@is_owner_role()
async def ticketpanel(ctx):
    await ctx.send(embed=embed('Support Centre', 'Need help? Press the button below to open a private support ticket.'), view=TicketPanel())
    await ctx.reply('Ticket panel posted.', mention_author=False, delete_after=5)


@bot.command(name='close')
async def close_ticket_command(ctx, *, reason: str = 'No reason provided'):
    if not isinstance(ctx.channel, discord.TextChannel):
        return
    with db() as con:
        row = con.execute('SELECT user_id FROM tickets WHERE channel_id=?', (ctx.channel.id,)).fetchone()
    if not row:
        return await reply_error(ctx, 'This command can only be used inside a ticket.')
    cfg = config(ctx.guild.id)
    staff = (ctx.author.id == ctx.guild.owner_id or has_role(ctx.author, cfg.get('owner_role_id')) or
             has_role(ctx.author, cfg.get('admin_role_id')))
    if ctx.author.id != row['user_id'] and not staff:
        return await reply_error(ctx, 'Only the ticket creator or staff can close this ticket.')
    owner = ctx.guild.get_member(row['user_id'])
    if owner:
        try:
            await owner.send(embed=embed(f'Ticket closed — {ctx.guild.name}', f'Reason: {reason}', discord.Color.orange()))
        except discord.Forbidden:
            pass
    await ctx.reply(embed=embed('Ticket closing', f'**Reason:** {reason}\nThis channel will be deleted in 5 seconds.'), mention_author=False)
    with db() as con:
        con.execute('DELETE FROM tickets WHERE channel_id=?', (ctx.channel.id,))
    await asyncio.sleep(5)
    await ctx.channel.delete(reason=f'Ticket closed by {ctx.author}: {reason}')


@bot.command(name='rename')
@is_admin_role()
async def rename_ticket(ctx, *, ticket_name: str):
    with db() as con:
        row = con.execute('SELECT channel_id FROM tickets WHERE channel_id=?', (ctx.channel.id,)).fetchone()
    if not row:
        return await reply_error(ctx, 'Use this command inside a ticket channel.')
    safe_name = re.sub(r'[^a-z0-9-]+', '-', ticket_name.casefold()).strip('-')[:90]
    if not safe_name:
        return await reply_error(ctx, 'Choose a valid ticket name.')
    await ctx.channel.edit(name=safe_name, reason=f'Ticket renamed by {ctx.author}')
    await ctx.reply(embed=embed('Ticket renamed', f'This channel is now **#{safe_name}**.'), mention_author=False)


@bot.command(name='report')
async def report_member(ctx, member: discord.Member, *, reason: str):
    if member.id == ctx.author.id or member.bot:
        return await reply_error(ctx, 'Please choose another server member to report.')
    e = embed('New member report', f'Reported member: {member.mention}\nReporter: {ctx.author.mention}\nChannel: {ctx.channel.mention}', discord.Color.orange())
    e.add_field(name='Reason', value=reason[:1000], inline=False)
    await send_log(ctx.guild, 'moderation_log_id', e)
    await ctx.reply(embed=embed('Report submitted', 'Your report has been sent to the configured moderation log.'), mention_author=False)


# ------------------------------- Lifecycle ---------------------------------

views_registered = False

@bot.event
async def on_ready():
    global views_registered
    init_db()
    if not views_registered:
        bot.add_view(TicketPanel())
        bot.add_view(TicketControls())
        views_registered = True
    print(f'Logged in as {bot.user} ({bot.user.id})')
    print(f'Connected to {len(bot.guilds)} server(s).')
    print('Multi-server bot is ready.')


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingRequiredArgument):
        return await reply_error(ctx, f'Missing argument: `{error.param.name}`. Use `!help` for command usage.')
    if isinstance(error, commands.BadArgument):
        return await reply_error(ctx, 'That argument is invalid. Check the command format and try again.')
    if isinstance(error, commands.CheckFailure):
        return await reply_error(ctx, 'You do not have permission to use that command.')
    if isinstance(error, commands.MissingPermissions):
        return await reply_error(ctx, 'You are missing the required Discord permission.')
    if isinstance(error, commands.CommandOnCooldown):
        return await reply_error(ctx, f'Try again in {error.retry_after:.1f} seconds.')
    print(f'[COMMAND ERROR] {type(error).__name__}: {error}')
    await reply_error(ctx, 'Something went wrong while running that command. Check the bot console for details.')


if __name__ == '__main__':
    if not TOKEN:
        raise SystemExit('BOT_TOKEN is missing. Add BOT_TOKEN=your_token to the .env file.')
    init_db()
    bot.run(TOKEN)
