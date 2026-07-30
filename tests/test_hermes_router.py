from discord_vc_hermes_bridge.hermes_router import HermesReadOnlyRouter, HermesRequestContext


def test_router_builds_read_only_hermes_command():
    router = HermesReadOnlyRouter(
        command="hermes chat -q",
        timeout_seconds=30,
        toolsets="search,session_search",
    )
    argv = router.build_argv(
        "what happened with the bridge?",
        HermesRequestContext(guild_id=1, voice_channel_id=2, user_id=3, username="sam"),
    )

    assert argv[:2] == ["hermes", "chat"]
    assert "-Q" in argv
    assert argv[argv.index("--source") + 1] == "tool"
    assert argv[argv.index("--max-turns") + 1] == "12"
    assert argv[-3:-1] == ["search,session_search", "-q"]
    assert "READ-ONLY MODE" in argv[-1]
    assert "speaker_id=3" in argv[-1]
    assert "what happened with the bridge?" in argv[-1]


def test_router_preloads_x_and_market_skills_for_zerohedge():
    router = HermesReadOnlyRouter(
        command="hermes chat -q",
        timeout_seconds=30,
        toolsets="web,terminal,session_search,skills",
    )
    argv = router.build_argv(
        "Brief ZeroHedge's latest X posts",
        HermesRequestContext(guild_id=1, voice_channel_id=2, user_id=3, username="sam"),
    )

    skills = argv[argv.index("--skills") + 1].split(",")
    assert skills == ["xitter", "sam-market-api-toolkit"]


def test_router_preloads_massive_gex_skills_for_spy_zero_dte():
    router = HermesReadOnlyRouter(
        command="hermes chat -q",
        timeout_seconds=30,
        toolsets="web,terminal,session_search,skills",
    )
    argv = router.build_argv(
        "Run a SPY 0DTE GEX scan",
        HermesRequestContext(guild_id=1, voice_channel_id=2, user_id=3, username="sam"),
    )

    skills = argv[argv.index("--skills") + 1].split(",")
    assert skills == ["massive-options-uoa-gex-event-study", "sam-market-api-toolkit"]
