"""The live connection of an open page (FUNK-142): the server says something at least every SSE_PING_SECONDS, so a page
can tell a dead connection from one on which nothing happens. aiohttp is required here, never skipped."""
import asyncio
import os
import sys
import threading
import weakref

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import server  # noqa: E402


@pytest.fixture(autouse=True)
def pages(monkeypatch):
    monkeypatch.setattr(server, "sse_clients", weakref.WeakSet())
    monkeypatch.setattr(server, "_loop", None)
    monkeypatch.setattr(server, "SSE_PING_SECONDS", 0.05)
    monkeypatch.setattr(server, "display", None)
    monkeypatch.setattr(server, "keyboard", None)


async def event(resp):
    """The next event's name and data."""
    name = data = None
    while True:
        line = (await asyncio.wait_for(resp.content.readline(), 3)).decode()
        assert line, "the stream ended"
        line = line.rstrip("\n")
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            data = line[6:]
        elif not line and name:
            return name, data


def with_client(fn):
    async def go():
        async with TestClient(TestServer(server.create_app())) as c:
            server._loop = asyncio.get_running_loop()
            return await fn(c)
    return asyncio.run(go())


def test_a_new_connection_hears_that_this_server_pings_and_then_the_status(monkeypatch):
    monkeypatch.setattr(server, "SSE_PING_SECONDS", 60)

    async def fn(c):
        async with c.get("/api/events") as r:
            return r.content_type, [(await event(r))[0] for _ in range(2)]
    assert with_client(fn) == ("text/event-stream", ["ping", "status"])


def test_pings_go_on_although_nothing_happens():
    async def fn(c):
        async with c.get("/api/events") as a, c.get("/api/events") as b:
            return [(await event(x))[0] for x in (a, b) for _ in range(5)]
    assert with_client(fn) == ["ping", "status", "ping", "ping", "ping"] * 2


def test_events_come_between_the_pings_in_their_order(monkeypatch):
    monkeypatch.setattr(server, "SSE_PING_SECONDS", 60)

    async def fn(c):
        async with c.get("/api/events") as r:
            for _ in range(2):
                await event(r)
            t = threading.Thread(target=lambda: [server.sse_broadcast("n", {"n": i}) for i in range(5)])
            t.start()
            return [await event(r) for _ in range(5)]
    assert with_client(fn) == [("n", '{"n": %d}' % i) for i in range(5)]


def test_the_server_forgets_a_page_that_is_gone_by_the_next_pings():
    async def fn(c):
        r = await c.get("/api/events")
        await event(r)
        there = len(server.sse_clients)
        r.close()
        for _ in range(60):
            if not server.sse_clients:
                break
            await asyncio.sleep(0.05)
        return there, len(server.sse_clients)
    assert with_client(fn) == (1, 0)


def test_telling_never_fails_while_pages_come_and_go():
    failed, told = [], []

    async def fn(c):
        stop = threading.Event()

        def tell():
            while not stop.is_set():
                try:
                    server.sse_broadcast("n", {})
                    told.append(1)
                except Exception as e:
                    failed.append(e)
                    return
        t = threading.Thread(target=tell)
        keep = [asyncio.Queue() for _ in range(300)]
        t.start()
        for _ in range(40):
            for q in keep:
                server.sse_clients.add(q)
            await asyncio.sleep(0)
            for q in keep:
                server.sse_clients.discard(q)
        for q in keep:
            server.sse_clients.add(q)
        stop.set()
        t.join()
    with_client(fn)
    assert not failed and told


def test_nobody_is_told_before_the_loop_runs_or_after_it_ended():
    q = asyncio.Queue()
    server.sse_clients.add(q)
    server.sse_broadcast("n", {})
    loop = asyncio.new_event_loop()
    server._loop = loop
    loop.close()
    server.sse_broadcast("n", {})
    assert q.empty()


def test_the_pings_end_with_the_app():
    async def go():
        async with TestClient(TestServer(server.create_app())):
            during = [t for t in asyncio.all_tasks() if "_sse_pings" in repr(t)]
        return len(during), len([t for t in asyncio.all_tasks() if "_sse_pings" in repr(t)])
    assert asyncio.run(go()) == (1, 0)
