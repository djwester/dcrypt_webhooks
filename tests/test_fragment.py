"""The /fragment endpoint: header validation and token enforcement.

Callback delivery and chaos live in test_callback.py, test_ack.py and
test_delivery.py.
"""

import pytest

from conftest import no_chaos, pull

ALL_CHAOS = [
    "delay",
    "malformed_json",
    "broken_json",
    "error_code",
    "duplicate_fragment",
    "empty_response",
    "html_injection",
    "slow_burst",
    "token_drain",
    "reverse_text",
    "unicode_garble",
    "out_of_order",
]


def test_catalogue_matches_implementation(api_mod):
    """If a chaos type is added, this test is the reminder to document it."""
    assert api_mod.CHAOS_TYPES == ALL_CHAOS


# -------------------------------------------------------------
# Token enforcement
# -------------------------------------------------------------
def test_missing_headers(client):
    res = client.get("/fragment")
    assert res.status_code == 400
    assert res.json()["detail"] == "Missing team or token header"


def test_unknown_team(client):
    res = pull(client, {"team": "ghost", "token": "x"})
    assert res.status_code == 401
    assert res.json()["detail"] == "No active token found for team"


def test_wrong_token(client, auth):
    headers, _ = auth()
    res = pull(client, {**headers, "token": "not-the-token"})
    assert res.status_code == 403
    assert res.json()["detail"] == "Invalid token for team"


def test_expired_token(client, auth, api_mod):
    headers, _ = auth()
    api_mod.TEAM_TOKENS["team-alpha"]["timestamp"] -= api_mod.IDLE_TIMEOUT + 1
    res = pull(client, headers)
    assert res.status_code == 401
    assert "Token expired" in res.json()["detail"]


def test_exhausted_quota(client, auth, api_mod):
    headers, _ = auth()
    api_mod.TEAM_TOKENS["team-alpha"]["remaining"] = 0
    res = pull(client, headers)
    assert res.status_code == 403
    assert res.json()["detail"] == "Token limit reached"


def test_successful_call_refreshes_idle_timer(client, auth, api_mod, monkeypatch):
    no_chaos(monkeypatch)
    headers, _ = auth()
    api_mod.TEAM_TOKENS["team-alpha"]["timestamp"] -= 100
    before = api_mod.TEAM_TOKENS["team-alpha"]["timestamp"]
    pull(client, headers)
    assert api_mod.TEAM_TOKENS["team-alpha"]["timestamp"] > before


def test_missing_callback_header(client, auth, api_mod):
    headers, _ = auth()
    start = api_mod.TEAM_TOKENS["team-alpha"]["remaining"]

    res = client.get("/fragment", headers=headers)

    assert res.status_code == 400
    assert res.json()["detail"] == "Missing callback header"
    assert api_mod.TEAM_TOKENS["team-alpha"]["remaining"] == start


@pytest.mark.parametrize(
    "url",
    [
        "ftp://receiver.test/hook",
        "not a url",
        "http://",
        "/relative/path",
        "http://[::1",
        "http://h:abc",
        "http://h:99999",
    ],
)
def test_invalid_callback_urls_are_rejected(client, auth, api_mod, url):
    headers, _ = auth()
    start = api_mod.TEAM_TOKENS["team-alpha"]["remaining"]

    res = pull(client, headers, callback=url)

    assert res.status_code == 400
    assert res.json()["detail"].startswith("Invalid callback URL")
    assert api_mod.TEAM_TOKENS["team-alpha"]["remaining"] == start


@pytest.mark.parametrize(
    "url",
    [
        "HTTP://receiver.test/hook",
        "https://user:pass@receiver.test:8080/x?y=1",
        "http://127.0.0.1:9000/hook",
        "http://192.168.1.5:8000/hook",
        "http://[::1]:80/hook",
    ],
)
def test_valid_callback_urls_are_accepted(client, auth, api_mod, monkeypatch, url):
    no_chaos(monkeypatch)
    headers, _ = auth()

    res = pull(client, headers, callback=url)

    assert res.status_code != 400
