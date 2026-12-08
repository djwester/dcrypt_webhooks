"""Chaos on the immediate acknowledgement of /fragment."""

import json

import pytest

from conftest import drain, force_chaos, pull

ACK_KINDS = ["delay", "malformed_json", "broken_json", "error_code", "empty_response", "html_injection"]
NON_ERROR_ACK_KINDS = [kind for kind in ACK_KINDS if kind != "error_code"]


def test_chaos_pools_cover_the_catalogue(api_mod):
    assert set(api_mod.ACK_CHAOS_TYPES) <= set(api_mod.CHAOS_TYPES)
    assert "error_code" not in api_mod.CALLBACK_CHAOS_TYPES
    assert set(api_mod.CALLBACK_CHAOS_TYPES) | {"error_code"} == set(api_mod.CHAOS_TYPES)


@pytest.mark.parametrize("kind", ACK_KINDS)
def test_every_ack_chaos_event_is_recorded(client, auth, api_mod, monkeypatch, kind):
    force_chaos(monkeypatch, ack=kind)
    headers, _ = auth()

    pull(client, headers)

    assert [e["type"] for e in api_mod.CHAOS_EVENTS["team-alpha"]] == [kind]
    assert list(api_mod.RECENT_CHAOS)[-1]["team"] == "team-alpha"


def test_error_code_ack_is_rejected_and_sends_no_callback(client, auth, api_mod, callbacks, monkeypatch):
    force_chaos(monkeypatch, ack="error_code")
    headers, _ = auth()
    start = api_mod.TEAM_TOKENS["team-alpha"]["remaining"]

    res = pull(client, headers)
    drain(client)

    assert res.status_code == 418
    assert res.json()["detail"] == "Chaos error event triggered"
    assert callbacks == []
    assert api_mod.TEAM_TOKENS["team-alpha"]["remaining"] == start - 1
    assert api_mod.TEAM_DATA["team-alpha"]["seen"] == set()


@pytest.mark.parametrize("kind", NON_ERROR_ACK_KINDS)
def test_damaged_ack_still_delivers_the_callback(client, auth, api_mod, callbacks, monkeypatch, kind):
    force_chaos(monkeypatch, ack=kind, fragment_index=1)
    headers, _ = auth()

    pull(client, headers)
    drain(client)

    assert len(callbacks) == 1
    body = json.loads(callbacks[0]["content"])
    assert body["word"] == api_mod.WORDS[1]
    assert body["request_id"] == callbacks[0]["request_id"]


def test_delay_ack_is_still_a_clean_202(client, auth, monkeypatch):
    force_chaos(monkeypatch, ack="delay")
    headers, _ = auth()

    res = pull(client, headers)

    assert res.status_code == 202
    assert set(res.json()) == {"request_id", "status"}


@pytest.mark.parametrize("kind", ["malformed_json", "broken_json"])
def test_unparseable_acks_claim_json(client, auth, monkeypatch, kind):
    force_chaos(monkeypatch, ack=kind)
    headers, _ = auth()

    res = pull(client, headers)

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/json")
    with pytest.raises(json.JSONDecodeError):
        json.loads(res.text)


def test_html_ack_is_served_as_json(client, auth, monkeypatch):
    force_chaos(monkeypatch, ack="html_injection")
    headers, _ = auth()

    res = pull(client, headers)

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/json")
    assert res.text.lstrip().startswith("<html")


def test_empty_ack(client, auth, monkeypatch):
    force_chaos(monkeypatch, ack="empty_response")
    headers, _ = auth()

    res = pull(client, headers)

    assert res.status_code == 200
    assert res.json() == {}


def test_ack_and_callback_each_roll_chaos(client, auth, api_mod, monkeypatch):
    force_chaos(monkeypatch, "reverse_text", ack="malformed_json")
    headers, _ = auth()

    pull(client, headers)

    types = [e["type"] for e in api_mod.CHAOS_EVENTS["team-alpha"]]
    assert types == ["malformed_json", "reverse_text"]
