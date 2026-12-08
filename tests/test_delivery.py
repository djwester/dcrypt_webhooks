"""The real sender, failure handling, the in-flight cap and shutdown."""

import httpx
from fastapi.testclient import TestClient

from conftest import REAL_SEND_CALLBACK, drain, no_chaos, pull


def use_real_sender(monkeypatch, api_mod, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(api_mod, "HTTP_CLIENT", httpx.AsyncClient(transport=transport))
    monkeypatch.setattr(api_mod, "send_callback", REAL_SEND_CALLBACK)


def test_sender_posts_json_with_the_request_id_header(client, auth, api_mod, monkeypatch):
    no_chaos(monkeypatch)
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = request.content.decode()
        seen["request_id"] = request.headers["x-request-id"]
        seen["content_type"] = request.headers["content-type"]
        return httpx.Response(204)

    use_real_sender(monkeypatch, api_mod, handler)
    headers, _ = auth()

    ack = pull(client, headers, callback="http://receiver.test/hook").json()
    drain(client)

    assert seen["url"] == "http://receiver.test/hook"
    assert seen["request_id"] == ack["request_id"]
    assert seen["content_type"].startswith("application/json")
    assert ack["request_id"] in seen["body"]


def test_dead_receiver_is_logged_and_does_not_break_the_server(client, auth, api_mod, monkeypatch, capsys):
    no_chaos(monkeypatch)

    def handler(request):
        raise httpx.ConnectError("refused")

    use_real_sender(monkeypatch, api_mod, handler)
    headers, _ = auth()

    assert pull(client, headers).status_code == 202
    drain(client)

    assert "[callback]" in capsys.readouterr().out
    assert pull(client, headers).status_code == 202


def test_client_never_follows_redirects_and_has_a_timeout(client, api_mod):
    assert api_mod.HTTP_CLIENT.follow_redirects is False
    assert api_mod.HTTP_CLIENT.timeout == httpx.Timeout(api_mod.CALLBACK_TIMEOUT)


def test_in_flight_cap_returns_503_without_billing(client, auth, api_mod, monkeypatch):
    no_chaos(monkeypatch)
    monkeypatch.setattr(api_mod, "MAX_PENDING_CALLBACKS", 1)
    monkeypatch.setattr(api_mod, "CALLBACK_DELAY", (60.0, 60.0))
    headers, _ = auth()
    assert pull(client, headers).status_code == 202
    start = api_mod.TEAM_TOKENS["team-alpha"]["remaining"]

    res = pull(client, headers)

    assert res.status_code == 503
    assert api_mod.TEAM_TOKENS["team-alpha"]["remaining"] == start


def test_shutdown_cancels_pending_callbacks(api_mod, monkeypatch):
    no_chaos(monkeypatch)
    monkeypatch.setattr(api_mod, "CALLBACK_DELAY", (60.0, 60.0))

    with TestClient(api_mod.app) as local:
        token = local.post("/auth", headers={"team": "solo"}).json()["token"]
        pull(local, {"team": "solo", "token": token})
        assert len(api_mod.PENDING_CALLBACKS) == 1

    assert len(api_mod.PENDING_CALLBACKS) == 0
