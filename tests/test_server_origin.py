"""Browser writes, including the three multipart endpoints, share one origin check."""
import asyncio

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

import server


def test_browser_and_script_writes(monkeypatch, tmp_path):
    stopped = []
    monkeypatch.setattr(server, "stop_all_sounds", lambda: stopped.append(True))
    monkeypatch.setattr(server, "IMAGES_DIR", str(tmp_path))
    monkeypatch.setattr(server, "DATA_DIR", str(tmp_path))

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            home = str(client.make_url("/")).rstrip("/")
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                for headers in ({"Origin": "https://other.invalid", "Referer": home},
                                {"Origin": "null"}, {"Origin": "https://["}, {"Referer": "http://127.0.0.1:1/page"}):
                    assert (await client.request(method, "/api/stop", headers=headers)).status == 403
            assert not stopped
            for headers in ({"Origin": home}, {"Referer": home + "/page"}, {}):
                assert (await client.post("/api/stop", headers=headers)).status == 200
            assert len(stopped) == 3
            for mime in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
                response = await client.post("/api/sets", data=b"{}", headers={"Content-Type": mime})
                assert response.status == 415
            assert (await client.post("/api/stop", data=b"{}", headers={
                "Content-Type": "application/json; charset=utf-8", "Origin": home})).status == 200
            for origin, expected in (("https://other.invalid", 403), (home, 200)):
                form = FormData()
                form.add_field("file", b"image", filename="a.png")
                response = await client.post("/api/images/upload", data=form, headers={"Origin": origin})
                assert response.status == expected
    asyncio.run(run())
