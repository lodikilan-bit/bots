"""Owner-only controller for multiple official Discord bot accounts.

Configure BOT_TOKEN_1 (the controller) and optionally BOT_TOKEN_2...BOT_TOKEN_50
as Railway Variables. Never put user account tokens here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Iterable

import discord
from discord.ext import commands

OWNER_ID = 1480966847435378878
MAX_BOTS = 50
COMMAND_PREFIX = "!"
STATE_DIR = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", Path(__file__).resolve().parent))
STATE_FILE = STATE_DIR / "voice_state.json"

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("voice-controller")


def configured_tokens() -> list[str]:
    """Read explicitly named Railway variables and ignore blank placeholders."""
    tokens: list[str] = []
    for number in range(1, MAX_BOTS + 1):
        token = os.getenv(f"BOT_TOKEN_{number}", "").strip()
        if token:
            tokens.append(token)
    if not tokens:
        raise RuntimeError("Set BOT_TOKEN_1 in Railway Variables before starting.")
    if len(set(tokens)) != len(tokens):
        raise RuntimeError("Each BOT_TOKEN_n must belong to a different bot account.")
    return tokens


def load_saved_channels() -> dict[int, int]:
    """Load desired guild/channel pairs so service restarts can restore active calls."""
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {int(guild_id): int(channel_id) for guild_id, channel_id in raw.items()}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, AttributeError, TypeError, ValueError) as exc:
        log.warning("Could not read saved voice state at %s: %s", STATE_FILE, exc)
        return {}


def save_channels(channels: dict[int, int]) -> None:
    """Atomically persist active targets; use a Railway Volume to retain across deploys."""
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
intents.message_content = True  # Enable Message Content Intent for the controller in the Dev Portal.


class Controller(commands.Bot):
    def __init__(self, clients: list[discord.Client]) -> None:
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


async def connect_client(client: discord.Client, channel_id: int) -> str | None:
    """Connect one bot in the channel's guild; never change its other guild calls."""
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
    except (discord.DiscordException, OSError, asyncio.TimeoutError) as exc:
        log.warning("Join failed for %s: %s", client.user, exc)
        return f"{client.user}: {type(exc).__name__}: {exc}"


async def disconnect_client(client: discord.Client, guild_id: int) -> str | None:
    """Disconnect only this bot's call in the invoking server."""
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
    except (discord.DiscordException, OSError, asyncio.TimeoutError) as exc:
        log.warning("Disconnect failed for %s: %s", client.user, exc)
        return f"{client.user}: {type(exc).__name__}: {exc}"


def report_failures(action: str, results: Iterable[str | None]) -> None:
    failures = [result for result in results if result]
    if failures:
        log.warning("%s had %d failure(s): %s", action, len(failures), " | ".join(failures))
    else:
        log.info("%s completed for all configured bots", action)


async def main() -> None:
    tokens = configured_tokens()
    saved_channels = load_saved_channels()

    # One account receives commands; the rest connect as quiet worker bots.
    worker_intents = discord.Intents.none()
    worker_intents.guilds = True
    worker_intents.voice_states = True
    workers = [discord.Client(intents=worker_intents) for _ in tokens[1:]]
    controller = Controller(workers)
    clients: list[commands.Bot] = [controller, *workers]

    # Keep desired voice destinations for this process lifetime. A watchdog restores
    # connections dropped by Discord while Railway is still running the service.
    for client in clients:
        client.desired_channels = dict(saved_channels)
        client.voice_locks = {}
        client.reconnect_tasks = {}

        async def restore_voice_state(client: discord.Client = client) -> None:
            while not client.is_closed():
                await asyncio.sleep(20)
                if not client.is_ready():
                    continue
                for guild_id, channel_id in list(client.desired_channels.items()):
                    guild = client.get_guild(guild_id)
                    voice = discord.utils.get(client.voice_clients, guild=guild) if guild else None
                    if voice is None or not voice.is_connected():
                        schedule_reconnect(client, guild_id, channel_id)

        async def reconnect_until_joined(
            client: discord.Client, guild_id: int, channel_id: int
        ) -> None:
            while client.desired_channels.get(guild_id) == channel_id and not client.is_closed():
                result = await connect_client(client, channel_id)
                if result is None:
                    return
                log.warning("Will retry voice reconnect for bot %s in guild %s", client.user, guild_id)
                await asyncio.sleep(15)

        def schedule_reconnect(client: discord.Client, guild_id: int, channel_id: int) -> None:
            existing = client.reconnect_tasks.get(guild_id)
            if existing and not existing.done():
                return
            client.reconnect_tasks[guild_id] = asyncio.create_task(
                reconnect_until_joined(client, guild_id, channel_id),
                name=f"voice-reconnect-{guild_id}",
            )

        async def on_voice_state_update(
            member: discord.Member,
            before: discord.VoiceState,
            after: discord.VoiceState,
            client: discord.Client = client,
        ) -> None:
            if client.user and member.id == client.user.id and after.channel is None:
                channel_id = client.desired_channels.get(member.guild.id)
                if channel_id:
                    schedule_reconnect(client, member.guild.id, channel_id)

        # discord.Client does not expose add_listener; assign the event handler directly.
        client.on_voice_state_update = on_voice_state_update
        client.reconnect_watchdog = asyncio.create_task(restore_voice_state(), name="voice-watchdog")

    @controller.command(name="join")
    async def join(ctx: commands.Context, channel_id: int) -> None:
        if ctx.author.id != OWNER_ID:
            log.warning("Ignored !join from unauthorized user %s", ctx.author.id)
            return
        if ctx.guild is None:
            log.warning("Ignored !join used outside a server")
            return
        log.info("Received !join from owner in guild %s for channel %s", ctx.guild.id, channel_id)
        # The command controls only the server where it was issued.
        channel = controller.get_channel(channel_id)
        if channel is None:
            try:
                channel = await controller.fetch_channel(channel_id)
            except discord.DiscordException as exc:
                log.warning("Could not resolve target channel %s: %s", channel_id, exc)
                return
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) or channel.guild.id != ctx.guild.id:
            log.warning("Ignored join target outside invoking guild %s", ctx.guild.id)
            return
        for client in clients:
            client.desired_channels[ctx.guild.id] = channel_id
        saved_channels[ctx.guild.id] = channel_id
        save_channels(saved_channels)
        results = await asyncio.gather(*(connect_client(client, channel_id) for client in clients))
        report_failures("join", results)

    @controller.command(name="disconnect")
    async def disconnect(ctx: commands.Context) -> None:
        if ctx.author.id != OWNER_ID:
            log.warning("Ignored !disconnect from unauthorized user %s", ctx.author.id)
            return
        if ctx.guild is None:
            log.warning("Ignored !disconnect used outside a server")
            return
        log.info("Received !disconnect from owner in guild %s", ctx.guild.id)
        results = await asyncio.gather(*(disconnect_client(client, ctx.guild.id) for client in clients))
        saved_channels.pop(ctx.guild.id, None)
        save_channels(saved_channels)
        report_failures("disconnect", results)

    @controller.event
    async def on_message(message: discord.Message) -> None:
        if message.author.id == OWNER_ID:
            log.info(
                "Owner message event received in guild %s (content length %d)",
                getattr(message.guild, "id", "DM"),
                len(message.content),
            )
        await controller.process_commands(message)

    @controller.event
    async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
        # Keep commands silent, including malformed input and unauthorized use.
        if isinstance(error, commands.CommandNotFound):
            return
        log.info("Ignored command error from user %s: %s", getattr(ctx.author, "id", "?"), error)

    async def worker_runner(client: discord.Client, token: str, index: int) -> None:
        try:
            await client.start(token, reconnect=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Worker bot %d stopped unexpectedly", index)

    worker_tasks = [
        asyncio.create_task(worker_runner(client, token, index), name=f"bot-worker-{index}")
        for index, (client, token) in enumerate(zip(workers, tokens[1:]), start=2)
    ]

    try:
        # Start workers before the command-receiving bot. Invalid worker tokens are logged,
        # while valid accounts and the controller can still run.
        for task in worker_tasks:
            await asyncio.sleep(0)
        await controller.start(tokens[0], reconnect=True)
    except discord.LoginFailure as exc:
        log.critical("Controller login failed; check BOT_TOKEN_1 and token validity: %s", exc)
        raise
    except (discord.PrivilegedIntentsRequired, discord.GatewayNotFound) as exc:
        log.critical("Discord startup configuration failed: %s", exc)
        raise
    except asyncio.CancelledError:
        log.info("Shutdown requested")
    finally:
        for client in clients:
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
        raise
