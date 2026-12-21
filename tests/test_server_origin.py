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


def test_host_allowlist_precedes_origin_and_protects_account_reads(monkeypatch):
    stopped = []
    monkeypatch.setattr(server, "stop_all_sounds", lambda: stopped.append(True))
    monkeypatch.delenv("FUNKEYKID_ALLOWED_HOSTS", raising=False)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            def headers(host):
                return {"Host": host, "Origin": "http://" + host}

            for host in ("rebind.invalid", "hsb1.lan.evil", "x.localhost", "box.lan"):
                for method in ("POST", "PATCH", "PUT", "DELETE"):
                    denied = await client.request(method, "/api/stop", headers=headers(host))
                    assert denied.status == 403 and "Hostname" in (await denied.json())["error"]
                for path in ("/api/ai-accounts", "/api/ai-accounts/x/receipts/y", "/api/status", "/api/integrations/status"):
                    assert (await client.get(path, headers=headers(host))).status == 403
            assert not stopped
            for host in ("192.168.1.101:8081", "[::1]", "localhost:8081", "HSB1.LAN:8081", "hsb1"):
                assert (await client.post("/api/stop", headers=headers(host))).status == 200
                assert (await client.get("/api/ai-accounts", headers=headers(host))).status == 200
            monkeypatch.setenv("FUNKEYKID_ALLOWED_HOSTS", "another.lan, Box.LAN ")
            for host in ("another.lan", "box.lan:8081", "localhost"):
                assert (await client.post("/api/stop", headers=headers(host))).status == 200
            assert (await client.post("/api/stop", headers=headers("x.box.lan"))).status == 403
    asyncio.run(run())


def test_write_authority_over_http_including_absolute_form(monkeypatch):
    monkeypatch.setenv("FUNKEYKID_ALLOWED_HOSTS", "box.lan,other")
    monkeypatch.setattr(server, "stop_all_sounds", lambda: None)

    async def run():
        async with TestServer(server.create_app()) as app:
            async def post(host, origin=None, target="/api/stop", extra=""):
                headers = "" if host is None else f"Host: {host}\r\n"
                if origin is not None:
                    headers += f"Origin: {origin}\r\n"
                reader, writer = await asyncio.open_connection(app.host, app.port)
                writer.write(f"POST {target} HTTP/1.0\r\n{headers}{extra}Content-Length: 0\r\n\r\n".encode())
                await writer.drain()
                status = int((await reader.readline()).split()[1])
                writer.close()
                await writer.wait_closed()
                return status

            home = "192.168.1.101:8081"
            target = f"http://{home}/api/stop"
            assert await post(home, "http://" + home, target) == 200
            assert await post(home, "http://192.168.1.101", target) == 403
            assert await post("other:8081", "http://other:8081", target) == 403
            assert await post(home, target=target.replace("http:", "https:")) == 403
            assert await post(None, "http://localhost") == 403
            assert await post(None) == 403
            assert await post(home, extra=f"Host: {home}\r\n") in (400, 403)
            assert await post(home, "http://" + home, extra=f"Origin: http://{home}\r\n") == 403
            assert await post(home, "https://" + home, extra="X-Forwarded-Proto: https\r\n") == 403
            assert await post("Box.LAN", "http://box.lan:80") == 200
            assert await post("[::1]:80", "http://[0:0:0:0:0:0:0:1]") == 200
            assert await post("box.lan:80", extra="Referer: http://BOX.lan/page?q=1\r\n") == 200
            assert await post("box.lan", extra="Referer: https://box.lan/page\r\n") == 403
            for origin in ("null", "http://box.lan/", "http://box.lan?", "http://box.lan#",
                           "http://box.lan:", "http://foo@box.lan", "http://box.lan:65536",
                           "http://box.lan http://other", "http://[::1", "http://box.lan\\@evil"):
                assert await post("box.lan", origin) == 403, origin
            for host in ("box.lan,evil", "user@box.lan", "box.lan:", "box..lan", "::1"):
                assert await post(host) in (400, 403)
    asyncio.run(run())
