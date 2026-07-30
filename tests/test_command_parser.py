from discord_vc_hermes_bridge.commands import parse_text_command


def test_parses_hermes_join_vc():
    command = parse_text_command("Hermes join VC")

    assert command is not None
    assert command.action == "join"


def test_parses_natural_join_request_when_addressed():
    command = parse_text_command("can you join the VC?", addressed=True)

    assert command is not None
    assert command.action == "join"


def test_parses_hermes_leave_vc():
    command = parse_text_command("Hermes leave VC")

    assert command is not None
    assert command.action == "leave"


def test_ignores_non_command_text():
    assert parse_text_command("what are you guys watching?") is None
