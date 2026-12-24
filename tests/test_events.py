from total_messenger.events import EventBus, sse_stream


async def test_since_replays_and_detects_gap():
    bus = EventBus(maxlen=3)
    for i in range(5):
        await bus.publish("message", {"n": i})
    assert [e.data["n"] for e in bus.since(3)] == [3, 4]
    assert bus.since(5) == []
    assert bus.since(0) is None  # 1, 2번은 버퍼에서 밀려났다


async def test_sse_stream_resumes_after_last_event_id():
    bus = EventBus()
    for i in range(3):
        await bus.publish("message", {"n": i})

    async def disconnected():
        return True

    chunks = [c async for c in sse_stream(bus, last_id=1, is_disconnected=disconnected)]
    assert chunks[0].startswith("retry:")
    assert chunks[1].startswith("id: 2\nevent: message\n")
    assert chunks[2].startswith("id: 3\n")
    assert len(chunks) == 3


async def test_sse_stream_sends_reset_on_gap():
    bus = EventBus(maxlen=2)
    for i in range(5):
        await bus.publish("message", {"n": i})

    async def disconnected():
        return True

    chunks = [c async for c in sse_stream(bus, last_id=0, is_disconnected=disconnected)]
    assert "event: reset" in chunks[1]
