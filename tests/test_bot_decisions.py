from discord_vc_hermes_bridge.bot import (
    decide_text_action,
    load_voice_soul,
    missing_voice_permissions,
    parse_automation_approval,
    should_route_voice_command,
    start_voice_listening,
)


def test_load_voice_soul_reads_configured_file(tmp_path):
    soul = tmp_path / "SOUL.md"
    soul.write_text("Direct voice persona", encoding="utf-8")
    assert load_voice_soul(str(soul)) == "Direct voice persona"


def test_parse_automation_approval_is_exact_and_mention_tolerant():
    assert parse_automation_approval("approve abcdef1234") == ("approve", "abcdef1234")
    assert parse_automation_approval("<@123> DENY ABCDEF1234") == ("deny", "abcdef1234")
    assert parse_automation_approval("approve abc") is None
    assert parse_automation_approval("please approve abcdef1234") is None


class FakePermissions:
    def __init__(self, **values):
        self.view_channel = values.get("view_channel", True)
        self.connect = values.get("connect", True)
        self.speak = values.get("speak", True)


class FakeChannel:
    def __init__(self, permissions):
        self._permissions = permissions

    def permissions_for(self, member):
        return self._permissions
from discord_vc_hermes_bridge.config import BridgeConfig
from discord_vc_hermes_bridge.permissions import DiscordContext


def config(**overrides):
    values = dict(discord_bot_token="discord")
    values.update(overrides)
    return BridgeConfig(**values)


def context(**overrides):
    values = dict(guild_id=1, text_channel_id=2, user_id=3, role_ids=set())
    values.update(overrides)
    return DiscordContext(**values)


def test_decides_join_for_authorized_join_command():
    decision = decide_text_action("Hermes join VC", False, context(), config())

    assert decision is not None
    assert decision.action == "join"


def test_decides_deny_for_unauthorized_command():
    decision = decide_text_action(
        "Hermes join VC",
        False,
        context(user_id=3),
        config(allowed_user_ids={999}),
    )

    assert decision is not None
    assert decision.action == "deny"
    assert decision.reason == "unauthorized"


def test_ignores_non_command_text():
    assert decide_text_action("hello chat", False, context(), config()) is None


def test_reports_missing_voice_permissions_before_connect_attempt():
    channel = FakeChannel(FakePermissions(view_channel=False, connect=False, speak=False))

    assert missing_voice_permissions(channel, object()) == ["view channel", "connect", "speak"]


def test_allows_voice_connect_when_required_permissions_exist():
    channel = FakeChannel(FakePermissions(view_channel=True, connect=True, speak=True))

    assert missing_voice_permissions(channel, object()) == []


def test_playback_echo_is_ignored_but_explicit_stop_is_allowed():
    assert not should_route_voice_command("random echoed words", playback_active=True)
    assert should_route_voice_command("stop", playback_active=True)
    assert should_route_voice_command("what time is it", playback_active=False)


class FakeVoiceClient:
    def __init__(self, already_listening=False):
        self.already_listening = already_listening
        self.sink = None

    def is_listening(self):
        return self.already_listening

    def listen(self, sink):
        self.sink = sink
        self.already_listening = True


def test_start_voice_listening_attaches_receive_sink(monkeypatch):
    fake_sink = object()
    monkeypatch.setattr(
        "discord_vc_hermes_bridge.bot.build_discord_voice_sink",
        lambda pipeline, on_command, **kwargs: fake_sink,
    )
    client = FakeVoiceClient()

    assert start_voice_listening(client, object()) is True
    assert client.sink is fake_sink


def test_start_voice_listening_noops_when_already_listening(monkeypatch):
    def fail_if_called(_pipeline, _on_command):
        raise AssertionError("sink should not be rebuilt")

    monkeypatch.setattr("discord_vc_hermes_bridge.bot.build_discord_voice_sink", fail_if_called)
    client = FakeVoiceClient(already_listening=True)

    assert start_voice_listening(client, object()) is True
    assert client.sink is None


def test_build_voice_pipeline_wires_user_allowlist():
    from discord_vc_hermes_bridge.bot import build_voice_pipeline
    from discord_vc_hermes_bridge.config import BridgeConfig

    config = BridgeConfig(discord_bot_token="token", allowed_user_ids={123, 456})

    pipeline = build_voice_pipeline(config)

    assert pipeline.allowed_user_ids == {123, 456}


def test_start_voice_listening_passes_allowed_user_ids(monkeypatch):
    captured = {}

    def capture_sink(pipeline, on_command, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("discord_vc_hermes_bridge.bot.build_discord_voice_sink", capture_sink)
    client = FakeVoiceClient()

    assert start_voice_listening(client, object(), allowed_user_ids={123}) is True
    assert captured["allowed_user_ids"] == {123}
