from discord_vc_hermes_bridge.history import VoiceHistoryStore


def test_voice_history_records_and_searches_relevant_context(tmp_path):
    store = VoiceHistoryStore(tmp_path / "voice.sqlite3")
    store.record(guild_id=1, user_id=2, role="user", content="What are the top coins on Robinhood Chain?")
    store.record(guild_id=1, user_id=0, role="assistant", content="WOOD and TENDIES were the largest profile candidates.")
    store.record(guild_id=1, user_id=2, role="user", content="Tell me the weather")

    result = store.search(guild_id=1, query="Robinhood coins", limit=5)

    assert "top coins on Robinhood Chain" in result
    assert "weather" not in result


def test_research_queue_is_durable_and_recovers_running_tasks(tmp_path):
    path = tmp_path / "voice.sqlite3"
    store = VoiceHistoryStore(path)
    task = store.enqueue_research(guild_id=1, user_id=2, query="research market structure")
    store.set_task_status(task.task_id, "running")

    recovered = VoiceHistoryStore(path).recover_pending(guild_id=1)

    assert recovered == [task]
    result = store.search(guild_id=1, query="market structure")
    assert "research_request" in result
