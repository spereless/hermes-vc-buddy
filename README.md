# Hermes VC Buddy

[![CI](https://github.com/spereless/hermes-vc-buddy/actions/workflows/ci.yml/badge.svg)](https://github.com/spereless/hermes-vc-buddy/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Hermes VC Buddy is an experimental Discord voice-channel bridge for [Hermes Agent](https://hermes-agent.nousresearch.com/). It listens for wake-phrase commands, uses local Whisper for the wake gate, sends audio and requests through OpenAI Realtime, and speaks answers back into the channel.

## Demo

Activate Hermes from an allowlisted Discord text channel, then speak with it directly in voice chat.

<p align="center">
  <img src="docs/images/discord-activation.jpg" alt="Discord message activating Hermes VC Buddy" width="900">
</p>

<p align="center">
  <img src="docs/images/voice-channel.jpg" alt="Hermes VC Buddy connected to a Discord voice channel" width="600">
</p>

## Features

- Discord voice receive and playback with DAVE/E2EE compatibility
- Wake-phrase gating and Discord guild/channel/user/role allowlists
- Local `faster-whisper` speech recognition
- OpenAI Realtime speech-to-speech responses
- Optional read-only routing to Hermes Agent tools, skills, memory, sessions, web, APIs, and MCP integrations
- Text-approved reminders and one-shot price alerts
- Local SQLite voice history and automation state
- Playback jitter buffering, Opus voice tuning, FEC, and packet-loss configuration

> [!WARNING]
> This is alpha software. Voice commands and transcripts may be stored locally. Configure strict allowlists, review Discord permissions, and read the [privacy notes](#privacy-and-safety) before using it in a shared server.

## Requirements

- Python 3.11 or newer (Python 3.12 is recommended)
- A Discord bot with Message Content intent enabled
- Discord permissions: View Channels, Send Messages, Read Message History, Connect, and Speak
- An OpenAI API key with Realtime API access
- `ffmpeg` and an Opus-capable Discord runtime
- Optional: [Hermes Agent](https://hermes-agent.nousresearch.com/docs) for read-only tool routing

## Quick start

```bash
git clone https://github.com/spereless/hermes-vc-buddy.git
cd hermes-vc-buddy
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e '.[dev,stt]'
cp .env.example .env
```

Edit `.env` and set at least:

```dotenv
DISCORD_BOT_TOKEN=your_discord_bot_token
OPENAI_API_KEY=your_openai_api_key
ALLOWED_GUILD_IDS=your_server_id
ALLOWED_TEXT_CHANNEL_IDS=your_control_channel_id
ALLOWED_VOICE_CHANNEL_IDS=your_voice_channel_id
ALLOWED_USER_IDS=your_discord_user_id
```

The allowlists are optional in code, but leaving them empty broadens access. Production deployments should set every applicable allowlist.

Run in the foreground:

```bash
.venv/bin/python -m discord_vc_hermes_bridge
```

Or use the included supervisor:

```bash
.venv/bin/discord-vc-bridge-control start
.venv/bin/discord-vc-bridge-control status
.venv/bin/discord-vc-bridge-control stop
```

The helper scripts in `scripts/` provide the same start, status, and stop operations from a source checkout.

## Discord usage

Mention the bot or address it as Hermes in an allowlisted text channel:

- `Hermes, join VC`
- `Hermes, leave VC`

Once connected, start a spoken request with the configured wake phrase, for example: `Hermes, what changed in the market today?`

Set `AUTO_JOIN_VOICE_CHANNEL_ID` to reconnect automatically after a supervisor restart. The channel must also pass the configured allowlist and Discord permission checks.

## Configuration

Copy [`.env.example`](.env.example) for the complete environment-variable reference. Important groups include:

- Discord credentials and permission allowlists
- OpenAI Realtime model, voice, and audio settings
- Local Whisper model, hotword, VAD, and endpointing settings
- Playback prebuffer, bitrate, FEC, and packet-loss tuning
- Optional Hermes Agent read-only routing
- Local history, approval, review-context, and automation settings

`config.example.yaml` documents the same major settings conceptually; the current runtime reads environment variables.

## Optional Hermes Agent integration

Set `HERMES_TOOL_ENABLED=true` to route broader read-only requests through the configured Hermes CLI command. The bridge wraps these requests in a read-only policy, but operators should still restrict the enabled Hermes toolsets and separately protect any mutation-capable integrations.

Hermes installation and configuration documentation is available at <https://hermes-agent.nousresearch.com/docs>.

## Privacy and safety

- The wake phrase is an activation gate, not speaker authentication.
- Configure Discord allowlists for guilds, text channels, voice channels, users, and/or roles.
- The bridge stores wake-gated commands and spoken answers in `voice-history.sqlite3` by default.
- Reminder and alert proposals are stored in `vc-automations.sqlite3`.
- Local databases, logs, audio artifacts, `.env`, caches, and operator task notes are excluded by `.gitignore`.
- Persistent actions require Discord text approval in the built-in automation flow.
- Never commit tokens, API keys, raw audio, transcripts, or production database files.

## Development

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
.venv/bin/python -m compileall -q src tests
```

See [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License

Released under the [MIT License](LICENSE).
