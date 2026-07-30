from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .automation import ActiveAutomation, AutomationRunner, AutomationStore
from .commands import parse_text_command
from .compat import install_dave_receive_compat
from .config import BridgeConfig
from .discord_context import ReviewContextCache, select_recent_review_context
from .permissions import DiscordContext, is_authorized
from .hermes_router import HermesReadOnlyRouter
from .history import VoiceHistoryStore
from .playback import DiscordPlaybackController
from .realtime import RealtimeVoiceSession
from .voice import (
    EnergyVad,
    TranscriptCommand,
    VoiceCommandPipeline,
    WakePhraseDetector,
    build_discord_voice_sink,
    build_stt_provider,
)

logger = logging.getLogger(__name__)
STOP_COMMANDS = {"stop", "stop talking", "cancel", "be quiet"}


def load_voice_soul(path: str) -> str:
    soul_path = Path(path).expanduser()
    if not soul_path.is_absolute():
        soul_path = Path(__file__).resolve().parents[2] / soul_path
    try:
        return soul_path.read_text(encoding="utf-8").strip()[:20_000]
    except OSError as exc:
        logger.warning("voice_soul_load_failed path=%s error=%s", soul_path, exc)
        return ""


def should_route_voice_command(command_text: str, *, playback_active: bool) -> bool:
    """Ignore likely speaker echo during playback, except explicit stop commands."""
    return not playback_active or command_text.strip().lower() in STOP_COMMANDS


def parse_automation_approval(content: str) -> tuple[str, str] | None:
    match = re.fullmatch(
        r"\s*(?:<@!?\d+>\s*)?(approve|deny)\s+([a-f0-9]{10})\s*",
        content,
        flags=re.IGNORECASE,
    )
    return (match.group(1).lower(), match.group(2).lower()) if match else None


@dataclass(frozen=True)
class BotDecision:
    action: str
    reason: str = ""


def decide_text_action(content: str, addressed: bool, context: DiscordContext, config: BridgeConfig) -> BotDecision | None:
    """Pure decision helper for tests and Discord event wiring."""
    command = parse_text_command(content, addressed=addressed)
    if command is None:
        return None
    if not is_authorized(context, config):
        return BotDecision(action="deny", reason="unauthorized")
    return BotDecision(action=command.action)


def missing_voice_permissions(channel, member) -> list[str]:
    """Return missing Discord voice permissions needed before attempting connect."""
    permissions = channel.permissions_for(member)
    required = [
        ("view channel", "view_channel"),
        ("connect", "connect"),
        ("speak", "speak"),
    ]
    return [label for label, attr in required if not getattr(permissions, attr, False)]


def build_voice_pipeline(config: BridgeConfig) -> VoiceCommandPipeline:
    """Build the Milestone 2 voice command pipeline from bridge config."""
    return VoiceCommandPipeline(
        stt=build_stt_provider(
            config.stt_provider,
            model_name=config.stt_model,
            hotwords=config.stt_hotwords,
            cpu_threads=config.stt_cpu_threads,
        ),
        wake_detector=WakePhraseDetector(config.wake_phrase),
        vad=EnergyVad(threshold=config.vad_threshold),
        silence_frames_to_close=config.silence_frames_to_close,
        allowed_user_ids=config.allowed_user_ids,
        min_utterance_ms=config.stt_min_utterance_ms,
    )


def start_voice_listening(
    voice_client,
    pipeline: VoiceCommandPipeline,
    on_command=None,
    on_speech_start=None,
    allowed_user_ids=None,
    capture_enabled=None,
    on_audio_activity=None,
) -> bool:
    """Start Discord voice receive if supported and not already active."""
    if not hasattr(voice_client, "listen"):
        logger.warning("Discord voice client does not support receive/listen; reconnect with VoiceRecvClient")
        return False
    if hasattr(voice_client, "is_listening") and voice_client.is_listening():
        return True

    def log_command(command) -> None:
        logger.info(
            "voice_command_ready user_id=%s username=%s command_chars=%s",
            command.user_id,
            command.username,
            len(command.command_text),
        )

    voice_client.listen(
        build_discord_voice_sink(
            pipeline,
            on_command or log_command,
            on_speech_start=on_speech_start,
            allowed_user_ids=allowed_user_ids,
            capture_enabled=capture_enabled,
            on_audio_activity=on_audio_activity,
        )
    )
    return True


def create_bot(config: BridgeConfig):
    """Create the Discord bot runtime.

    Imports discord.py lazily so pure unit tests do not require network/audio deps.
    """
    import discord
    from discord.ext import commands
    from discord.ext.voice_recv import VoiceRecvClient

    install_dave_receive_compat()

    intents = discord.Intents.default()
    intents.message_content = True
    intents.guilds = True
    intents.voice_states = True
    bot = commands.Bot(command_prefix="!", intents=intents)
    voice_pipeline = build_voice_pipeline(config)
    voice_soul = load_voice_soul(config.voice_soul_path)
    logger.info("voice_soul_loaded path=%s chars=%s", config.voice_soul_path, len(voice_soul))
    voice_history = VoiceHistoryStore(config.voice_history_db)
    automation_store = AutomationStore(config.automation_db)
    review_context_cache = ReviewContextCache()
    realtime_sessions: dict[int, RealtimeVoiceSession] = {}
    playback_sources: dict[int, DiscordPlaybackController] = {}
    automation_task: asyncio.Task | None = None
    hermes_router = (
        HermesReadOnlyRouter(
            command=config.hermes_cli_command,
            timeout_seconds=config.hermes_timeout_seconds,
            toolsets=config.hermes_toolsets,
        )
        if config.hermes_tool_enabled
        else None
    )

    async def post_approval(_proposal, card: str) -> None:
        if config.approval_text_channel_id is None:
            raise RuntimeError("APPROVAL_TEXT_CHANNEL_ID is not configured")
        channel = bot.get_channel(config.approval_text_channel_id)
        if channel is None:
            channel = await bot.fetch_channel(config.approval_text_channel_id)
        await channel.send(card)

    async def deliver_automation(automation: ActiveAutomation, message: str) -> bool:
        guild = bot.get_guild(automation.guild_id)
        session = realtime_sessions.get(automation.guild_id)
        member = guild.get_member(automation.user_id) if guild else None
        member_channel = getattr(getattr(member, "voice", None), "channel", None)
        if session is not None and member_channel is not None and member_channel.id == session.voice_channel_id:
            try:
                return await session.announce_scheduled_notification(user_id=automation.user_id, message=message)
            except Exception:
                logger.exception("vc_automation_speech_failed automation_id=%s", automation.automation_id)
        process = await asyncio.create_subprocess_exec(
            "hermes", "send", "--to", "telegram", "--quiet", message,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=25)
        if process.returncode != 0:
            raise RuntimeError(stderr.decode(errors="replace")[:500] or "Telegram delivery failed")
        logger.info("vc_automation_delivered_telegram automation_id=%s", automation.automation_id)
        return True

    automation_runner = AutomationRunner(
        automation_store,
        deliver_automation,
        poll_seconds=config.automation_poll_seconds,
    )

    async def send_status(message, content: str, **kwargs) -> None:
        """Reply when possible; fall back to plain send if Read Message History is missing."""
        try:
            kwargs.setdefault("mention_author", False)
            await message.reply(content, **kwargs)
        except discord.Forbidden as exc:
            logger.warning("Could not reply to Discord message; falling back to channel.send: %s", exc)
            await message.channel.send(content)

    async def activate_voice_channel(channel) -> tuple[bool, str]:
        guild = channel.guild
        if config.allowed_voice_channel_ids and channel.id not in config.allowed_voice_channel_ids:
            return False, "That voice channel is not allowlisted."
        missing_permissions = missing_voice_permissions(channel, guild.me) if guild.me else ["guild member lookup"]
        if missing_permissions:
            return False, "Missing Discord permission(s): " + ", ".join(missing_permissions)
        voice_client = None
        for attempt in range(1, 4):
            try:
                if guild.voice_client and guild.voice_client.is_connected():
                    await guild.voice_client.move_to(channel)
                    voice_client = guild.voice_client
                else:
                    if guild.voice_client:
                        try:
                            guild.voice_client.cleanup()
                        except Exception:
                            logger.debug("Stale Discord voice cleanup failed", exc_info=True)
                    voice_client = await channel.connect(
                        cls=VoiceRecvClient,
                        timeout=20,
                        reconnect=True,
                    )
                break
            except TimeoutError:
                logger.warning(
                    "Discord voice connect attempt %s/3 timed out channel=%s guild=%s",
                    attempt,
                    channel.id,
                    guild.id,
                )
                stale = guild.voice_client
                if stale:
                    try:
                        await stale.disconnect(force=True)
                    except Exception:
                        logger.debug("Stale Discord voice disconnect failed", exc_info=True)
                    try:
                        stale.cleanup()
                    except Exception:
                        logger.debug("Stale Discord voice cleanup failed", exc_info=True)
                if attempt < 3:
                    await asyncio.sleep(2**attempt)
        if voice_client is None or not voice_client.is_connected():
            logger.error("Timed out connecting to Discord voice channel %s in guild %s", channel.id, guild.id)
            return False, "Discord voice connection timed out after three attempts."

        old_session = realtime_sessions.pop(guild.id, None)
        if old_session:
            await old_session.close()
        old_source = playback_sources.pop(guild.id, None)
        if old_source:
            old_source.cleanup()
        if hasattr(voice_client, "is_listening") and voice_client.is_listening():
            voice_client.stop_listening()

        source = DiscordPlaybackController(
            voice_client,
            input_rate=config.realtime_input_rate,
            prebuffer_ms=config.playback_prebuffer_ms,
            bitrate_kbps=config.playback_bitrate_kbps,
            expected_packet_loss=config.playback_expected_packet_loss,
        )
        playback_sources[guild.id] = source

        async def provide_review_context(user_id: int) -> str | None:
            channel_id = config.review_context_text_channel_id
            if channel_id is None:
                return None
            cached_context = review_context_cache.get(
                guild_id=guild.id,
                user_id=user_id,
                max_age_minutes=config.review_context_max_age_minutes,
            )
            if cached_context:
                logger.info(
                    "discord_review_context_selected user_id=%s channel_id=%s found=True source=gateway_cache",
                    user_id,
                    channel_id,
                )
                return cached_context
            try:
                context_channel = bot.get_channel(channel_id)
                if context_channel is None:
                    context_channel = await bot.fetch_channel(channel_id)
                context_guild = getattr(context_channel, "guild", None)
                if context_guild is None or int(context_guild.id) != int(guild.id):
                    logger.warning(
                        "discord_review_context_wrong_guild channel_id=%s expected_guild=%s",
                        channel_id,
                        guild.id,
                    )
                    return None
                messages = [
                    message
                    async for message in context_channel.history(limit=max(1, config.review_context_history_limit))
                ]
                context_text = select_recent_review_context(
                    messages,
                    user_id=user_id,
                    guild_id=guild.id,
                    channel_id=channel_id,
                    max_age_minutes=config.review_context_max_age_minutes,
                )
                logger.info(
                    "discord_review_context_selected user_id=%s channel_id=%s found=%s source=history scanned=%s",
                    user_id,
                    channel_id,
                    bool(context_text),
                    len(messages),
                )
                return context_text
            except Exception:
                logger.exception(
                    "discord_review_context_history_failed user_id=%s channel_id=%s",
                    user_id,
                    channel_id,
                )
                return None

        realtime_session = RealtimeVoiceSession(
            api_key=config.openai_api_key,
            model=config.realtime_model,
            voice=config.realtime_voice,
            playback=source,
            router=hermes_router,
            guild_id=guild.id,
            voice_channel_id=channel.id,
            input_rate=config.realtime_input_rate,
            send_audio_input=config.realtime_send_audio_input,
            history=voice_history,
            automation_store=automation_store,
            approval_notifier=post_approval,
            context_provider=provide_review_context,
            voice_soul=voice_soul,
        )
        try:
            await asyncio.wait_for(realtime_session.connect(), timeout=20)
        except Exception:
            source.cleanup()
            playback_sources.pop(guild.id, None)
            logger.exception("GPT Realtime connection failed guild_id=%s channel_id=%s", guild.id, channel.id)
            return False, "GPT-Live could not connect. Check bridge logs."
        realtime_sessions[guild.id] = realtime_session
        loop = asyncio.get_running_loop()

        def route_voice_command(command) -> None:
            if config.allowed_user_ids and command.user_id not in config.allowed_user_ids:
                logger.warning("Rejected unauthorized voice command user_id=%s", command.user_id)
                return
            if not should_route_voice_command(command.command_text, playback_active=source.active):
                logger.info(
                    "ignored_voice_command_during_playback user_id=%s command_chars=%s",
                    command.user_id,
                    len(command.command_text),
                )
                return
            future = asyncio.run_coroutine_threadsafe(realtime_session.submit_command(command), loop)

            def report_failure(result) -> None:
                try:
                    error = result.exception()
                except asyncio.CancelledError:
                    return
                if error:
                    logger.error("voice command routing failed: %s", error)

            future.add_done_callback(report_failure)

        # Speech-start barge-in stays disabled: receive fragmentation and echo
        # can cancel a valid response before its first audio delta (lesson 20).
        # Interruption is wake-command based ("Hermes, stop").
        listening = start_voice_listening(
            voice_client,
            voice_pipeline,
            route_voice_command,
            allowed_user_ids=config.allowed_user_ids,
            capture_enabled=lambda: not source.active,
            on_audio_activity=lambda _user_id: loop.call_soon_threadsafe(
                realtime_session.note_user_audio_activity
            ),
        )
        if not listening:
            return False, "Joined VC, but voice receive is unavailable in this connection."
        logger.info(
            "gpt_live_voice_ready guild=%s channel=%s model=%s voice=%s",
            guild.id,
            channel.id,
            config.realtime_model,
            config.realtime_voice,
        )
        if config.speak_ready_on_join:
            await realtime_session.submit_command(
                TranscriptCommand(
                    user_id=0,
                    username="bridge self-test",
                    transcript="Say exactly: Hermes voice output test is working.",
                    command_text="Say exactly: Hermes voice output test is working.",
                )
            )
        return True, f"Joined VC with GPT-Live ({config.realtime_model}, {config.realtime_voice}). Say ‘Hermes’ to talk."

    @bot.event
    async def on_ready():
        nonlocal automation_task
        logger.info("Hermes VC Buddy logged in as %s", bot.user)
        if automation_task is None or automation_task.done():
            automation_task = asyncio.create_task(automation_runner.run(), name="vc-automation-runner")
            logger.info("vc_automation_runner_started poll_seconds=%s", config.automation_poll_seconds)
        if config.auto_join_voice_channel_id:
            channel = bot.get_channel(config.auto_join_voice_channel_id)
            if channel is None:
                logger.error("auto_join_channel_not_found channel_id=%s", config.auto_join_voice_channel_id)
            else:
                ok, status = await activate_voice_channel(channel)
                logger.info("auto_join_complete ok=%s status=%s", ok, status)

    @bot.event
    async def on_message(message):
        if message.author.bot:
            return
        guild = message.guild
        role_ids = {role.id for role in getattr(message.author, "roles", [])}
        context = DiscordContext(
            guild_id=guild.id if guild else None,
            text_channel_id=message.channel.id if message.channel else None,
            user_id=message.author.id,
            role_ids=role_ids,
        )
        if (
            guild is not None
            and config.review_context_text_channel_id is not None
            and int(message.channel.id) == int(config.review_context_text_channel_id)
        ):
            context_text = select_recent_review_context(
                [message],
                user_id=message.author.id,
                guild_id=guild.id,
                channel_id=message.channel.id,
                max_age_minutes=config.review_context_max_age_minutes,
            )
            if context_text:
                review_context_cache.put(
                    guild_id=guild.id,
                    user_id=message.author.id,
                    context=context_text,
                )
                logger.info(
                    "discord_review_context_cached user_id=%s channel_id=%s attachments=%s embeds=%s content_chars=%s",
                    message.author.id,
                    message.channel.id,
                    len(getattr(message, "attachments", ()) or ()),
                    len(getattr(message, "embeds", ()) or ()),
                    len(getattr(message, "content", "") or ""),
                )
        approval = parse_automation_approval(message.content)
        if approval:
            if not is_authorized(context, config):
                await send_status(message, "Not authorized to approve Hermes VC automations.", mention_author=False)
                return
            action, proposal_id = approval
            try:
                if action == "approve":
                    automation = automation_store.approve(proposal_id, user_id=message.author.id)
                    if automation.kind == "reminder":
                        detail = automation.payload.get("due_at", "the scheduled time")
                        await send_status(
                            message,
                            f"Approved reminder `{automation.automation_id}` for {detail}.",
                            mention_author=False,
                        )
                    else:
                        await send_status(
                            message,
                            f"Approved one-shot price alert `{automation.automation_id}`.",
                            mention_author=False,
                        )
                else:
                    automation_store.deny(proposal_id, user_id=message.author.id)
                    await send_status(message, f"Denied proposal `{proposal_id}`.", mention_author=False)
            except (ValueError, PermissionError) as exc:
                await send_status(message, str(exc), mention_author=False)
            return
        addressed = bool(bot.user and bot.user in message.mentions)
        mentioned_role_ids = {role.id for role in getattr(message, "role_mentions", [])}
        bot_role_ids = {role.id for role in getattr(getattr(guild, "me", None), "roles", [])}
        if mentioned_role_ids & bot_role_ids:
            addressed = True
        decision = decide_text_action(message.content, addressed, context, config)
        logger.info(
            "message received: guild=%s text_channel=%s author=%s addressed=%s decision=%s",
            guild.id if guild else None,
            message.channel.id if message.channel else None,
            message.author.id,
            addressed,
            decision.action if decision else None,
        )
        if decision is None:
            return
        if decision.action == "deny":
            await send_status(message, "Not authorized to control Hermes VC.", mention_author=False)
            return
        if decision.action == "join":
            voice = getattr(message.author, "voice", None)
            channel = getattr(voice, "channel", None)
            if channel is None:
                await send_status(message, "Join a voice channel first, then ask me to join.", mention_author=False)
                return
            _ok, status = await activate_voice_channel(channel)
            await send_status(message, status, mention_author=False)
            return
        if decision.action == "leave":
            if guild and guild.voice_client:
                realtime_session = realtime_sessions.pop(guild.id, None)
                if realtime_session:
                    await realtime_session.close()
                source = playback_sources.pop(guild.id, None)
                if source:
                    source.cleanup()
                await guild.voice_client.disconnect(force=False)
                await send_status(message, "Left VC.", mention_author=False)
            else:
                await send_status(message, "I'm not in a VC.", mention_author=False)

    return bot


def run_bot(config: BridgeConfig) -> None:
    bot = create_bot(config)
    # Root logging is configured by __main__; prevent discord.py from installing
    # a second handler that duplicates every line in bridge-live.log.
    bot.run(config.discord_bot_token, log_handler=None)
