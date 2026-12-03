"""Owner-only controller for multiple official Discord bot accounts and multiple selfbots."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Iterable

import discord
from discord.ext import commands

# ==========================================
# ⚠️ CONFIGURATION (Para sa Local Testing)
# Kung nasa Railway ka, gagamitin nito yung Environment Variables.
# ==========================================
OWNER_ID = 1480966847435378878
MAX_BOTS = 10

# ILAGAY MO DITO YUNG ID NG SERVER KUNG SAAN GUSTO MONG SUMAMA YUNG MGA SELFBOT
# Kung nasa ibang server ka mag !join, official bots lang ang sasama.
SELFBOT_MAIN_GUILD_ID = int(os.getenv("SELFBOT_MAIN_GUILD_ID", "1543385104309686382")) 

COMMAND_PREFIX = "!"
STATE_DIR = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", Path(__file__).resolve().parent))
STATE_FILE = STATE_DIR / "voice_state.json"

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("voice-controller")

def configured_bot_tokens() -> list[str]:
    tokens: list[str] = []
    for number in range(1, MAX_BOTS + 1):
        token = os.getenv(f"BOT_TOKEN_{number}", "").strip()
        if token:
            tokens.append(token)
    if not tokens:
        raise RuntimeError("Set BOT_TOKEN_1 in Railway Variables before starting.")
    return tokens

def configured_selfbot_tokens() -> list[str]:
    """Reads SELFBOT_TOKEN_1, SELFBOT_TOKEN_2, etc. from Railway Variables."""
    tokens: list[str] = []
    for number in range(1, MAX_BOTS + 1):
        token = os.getenv(f"SELFBOT_TOKEN_{number}", "").strip()
        if token:
            tokens.append(token)
    return tokens

def load_saved_channels() -> dict[int, int]:
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {int(guild_id): int(channel_id) for guild_id, channel_id in raw.items()}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log.warning("Could not read saved voice state at %s: %s", STATE_FILE, exc)
        return {}

def save_channels(channels: dict[int, int]) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        temporary = STATE_FILE.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({str(guild): channel for guild, channel in channels.items()}, indent=2),
            encoding="utf-8",
        )
        temporary.replace(STATE_FILE)
    except OSError as exc:
        log.error("Could not persist voice state at %s: %s", STATE_FILE, exc)

intents = discord.Intents.default()
intents.message_content = True

class SelfBotWorker(discord.Client):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.desired_channels: dict[int, int] = {}
        self.voice_locks: dict[int, asyncio.Lock] = {}
        self.reconnect_tasks: dict[int, asyncio.Task[None]] = {}

class Controller(commands.Bot):
    def __init__(self, clients: list) -> None:
        super().__init__(command_prefix=COMMAND_PREFIX, intents=intents, help_command=None)
        self.clients = clients
        self.desired_channels: dict[int, int] = {}
        self.voice_locks: dict[int, asyncio.Lock] = {}
        self.reconnect_tasks: dict[int, asyncio.Task[None]] = {}

    async def on_ready(self) -> None:
        log.info("Controller ready as %s", self.user)

    async def close(self) -> None:
        await asyncio.gather(
            *(client.close() for client in self.clients if not client.is_closed()),
            return_exceptions=True,
        )
        await super().close()

async def connect_client(client: commands.Bot | SelfBotWorker, channel_id: int) -> str | None:
    try:
        await asyncio.wait_for(client.wait_until_ready(), timeout=45)
        channel = client.get_channel(channel_id)
        if channel is None:
            channel = await client.fetch_channel(channel_id)
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            return f"{client.user}: channel {channel_id} is not a voice channel"

        lock = client.voice_locks.setdefault(channel.guild.id, asyncio.Lock())
        async with lock:
            voice = discord.utils.get(client.voice_clients, guild=channel.guild)
            if voice and voice.is_connected():
                if voice.channel and voice.channel.id != channel.id:
                    await voice.move_to(channel)
            else:
                await channel.connect(self_mute=True, self_deaf=True, timeout=30, reconnect=True)
            client.desired_channels[channel.guild.id] = channel.id
        return None
    except Exception as exc:
        log.warning("Join failed for %s: %s", client.user, exc)
        return f"{client.user}: {type(exc).__name__}: {exc}"

async def disconnect_client(client: commands.Bot | SelfBotWorker, guild_id: int) -> str | None:
    try:
        client.desired_channels.pop(guild_id, None)
        task = client.reconnect_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()
        guild = client.get_guild(guild_id)
        if guild:
            voice = discord.utils.get(client.voice_clients, guild=guild)
            if voice:
                await voice.disconnect(force=True)
        return None
    except Exception as exc:
        log.warning("Disconnect failed for %s: %s", client.user, exc)
        return f"{client.user}: {type(exc).__name__}: {exc}"

def report_failures(action: str, results: Iterable[str | None]) -> None:
    failures = [result for result in results if result]
    if failures:
        log.warning("%s had %d failure(s): %s", action, len(failures), " | ".join(failures))
    else:
        log.info("%s completed for all configured clients", action)

async def main() -> None:
    bot_tokens = configured_bot_tokens()
    selfbot_tokens = configured_selfbot_tokens()
    saved_channels = load_saved_channels()

    worker_intents = discord.Intents.none()
    worker_intents.guilds = True
    worker_intents.voice_states = True
    
    workers = [commands.Bot(command_prefix=COMMAND_PREFIX, intents=worker_intents, help_command=None)
               for _ in bot_tokens[1:]]
               
    selfbots = [SelfBotWorker() for _ in selfbot_tokens]
    
    # Ihiwalay natin sila para kontrolado natin kung sino ang sasama
    controller = Controller(workers)
    all_clients = [controller, *workers, *selfbots]

    for client in all_clients:
        client.desired_channels = dict(saved_channels)
        client.voice_locks = {}
        client.reconnect_tasks = {}

        async def restore_voice_state(client=client) -> None:
            while not client.is_closed():
                await asyncio.sleep(20)
                if not client.is_ready():
                    continue
                for guild_id, channel_id in list(client.desired_channels.items()):
                    guild = client.get_guild(guild_id)
                    voice = discord.utils.get(client.voice_clients, guild=guild) if guild else None
                    if voice is None or not voice.is_connected():
                        schedule_reconnect(client, guild_id, channel_id)

        async def reconnect_until_joined(client, guild_id: int, channel_id: int) -> None:
            while client.desired_channels.get(guild_id) == channel_id and not client.is_closed():
                result = await connect_client(client, channel_id)
                if result is None:
                    return
                await asyncio.sleep(15)

        def schedule_reconnect(client, guild_id: int, channel_id: int) -> None:
            existing = client.reconnect_tasks.get(guild_id)
            if existing and not existing.done():
                return
            client.reconnect_tasks[guild_id] = asyncio.create_task(
                reconnect_until_joined(client, guild_id, channel_id),
                name=f"voice-reconnect-{guild_id}",
            )

        async def on_voice_state_update(member, before, after, client=client) -> None:
            if client.user and member.id == client.user.id and after.channel is None:
                channel_id = client.desired_channels.get(member.guild.id)
                if channel_id:
                    schedule_reconnect(client, member.guild.id, channel_id)

        client.add_listener(on_voice_state_update, "on_voice_state_update")
        client.reconnect_watchdog = asyncio.create_task(restore_voice_state(), name="voice-watchdog")

    @controller.command(name="join")
    async def join(ctx: commands.Context, channel_id: int) -> None:
        if ctx.author.id != OWNER_ID or ctx.guild is None:
            return
        channel = controller.get_channel(channel_id)
        if channel is None:
            try:
                channel = await controller.fetch_channel(channel_id)
            except discord.DiscordException as exc:
                log.warning("Could not resolve target channel %s: %s", channel_id, exc)
                return
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) or channel.guild.id != ctx.guild.id:
            return

        # ====================================================
        # DITO ANG LOGIC: Kung main server, isama lahat ng selfbots.
        # Kung ibang server, official bots lang.
        # ====================================================
        clients_to_join = [*workers]
        if ctx.guild.id == SELFBOT_MAIN_GUILD_ID:
            clients_to_join.extend(selfbots)  # Isama lahat ng selfbots
            log.info(f"Main server detected. Including {len(selfbots)} Selfbot(s) in voice join.")
        else:
            log.info("Other server detected. Joining with Official Bots only.")

        for client in clients_to_join:
            client.desired_channels[ctx.guild.id] = channel_id
        
        saved_channels[ctx.guild.id] = channel_id
        save_channels(saved_channels)
        
        results = await asyncio.gather(*(connect_client(client, channel_id) for client in clients_to_join))
        report_failures("join", results)

    @controller.command(name="disconnect")
    async def disconnect(ctx: commands.Context) -> None:
        if ctx.author.id != OWNER_ID or ctx.guild is None:
            return
            
        results = await asyncio.gather(*(disconnect_client(client, ctx.guild.id) for client in all_clients))
        saved_channels.pop(ctx.guild.id, None)
        save_channels(saved_channels)
        report_failures("disconnect", results)

    @controller.event
    async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        log.info("Ignored command error from user %s: %s", getattr(ctx.author, "id", "?"), error)

    async def worker_runner(client: commands.Bot, token: str, index: int) -> None:
        try:
            await client.start(token, reconnect=True)
        except Exception:
            log.exception(f"Worker bot {index} stopped unexpectedly")
            
    async def selfbot_runner(client: SelfBotWorker, token: str, index: int) -> None:
        try:
            await client.start(token, reconnect=True)
        except Exception:
            log.exception(f"Selfbot {index} stopped unexpectedly")

    worker_tasks = [
        asyncio.create_task(worker_runner(client, token, index), name=f"bot-worker-{index}")
        for index, (client, token) in enumerate(zip(workers, bot_tokens[1:]), start=2)
    ]
    
    # Gagawa ng task para sa BAWAT selfbot token na nakita sa Railway
    for index, (client, token) in enumerate(zip(selfbots, selfbot_tokens), start=1):
        worker_tasks.append(
            asyncio.create_task(selfbot_runner(client, token, index), name=f"selfbot-worker-{index}")
        )

    try:
        for task in worker_tasks:
            await asyncio.sleep(0)
        await controller.start(bot_tokens[0], reconnect=True)
    except Exception as exc:
        log.critical(f"Controller login failed: {exc}")
        raise
    finally:
        for client in all_clients:
            watchdog = getattr(client, "reconnect_watchdog", None)
            if watchdog and not watchdog.done():
                watchdog.cancel()
            for task in client.reconnect_tasks.values():
                if not task.done():
                    task.cancel()
        await controller.close()
        for task in worker_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception("Fatal startup/runtime error")