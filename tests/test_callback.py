"""Callback delivery: what is sent, to where, and what it costs."""

import json

from conftest import DEFAULT_CALLBACK_DELAY, capture_waits, drain, no_chaos, pull


def test_default_delay_window_is_one_to_two_seconds():
    assert DEFAULT_CALLBACK_DELAY == (1.0, 2.0)


def test_ack_is_202_with_a_request_id(client, auth, monkeypatch):
    no_chaos(monkeypatch)
    headers, _ = auth()

    res = pull(client, headers)

    assert res.status_code == 202
    body = res.json()
    assert set(body) == {"request_id", "status"}
    assert body["status"] == "accepted"


def test_ack_never_carries_the_word(client, auth, monkeypatch):
    no_chaos(monkeypatch)
    headers, _ = auth()
    assert "word" not in pull(client, headers).json()


def test_clean_callback_body_and_destination(client, auth, api_mod, callbacks, monkeypatch):
    no_chaos(monkeypatch)
    headers, _ = auth()
    url = "http://192.168.1.5:8000/hook"

    ack = pull(client, headers, callback=url).json()
    drain(client)

    assert len(callbacks) == 1
    sent = callbacks[0]
    assert sent["url"] == url
    assert sent["request_id"] == ack["request_id"]
    body = json.loads(sent["content"])
    assert set(body) == {"request_id", "word", "position"}
    assert body["request_id"] == ack["request_id"]
    assert body["word"] == api_mod.WORDS[body["position"]]


def test_delay_uses_the_configured_window(client, auth, api_mod, monkeypatch):
    no_chaos(monkeypatch)
    monkeypatch.setattr(api_mod, "CALLBACK_DELAY", (1.0, 2.0))
    monkeypatch.setattr(api_mod.random, "uniform", lambda a, b: 1.5)
    waits = capture_waits(monkeypatch)
    headers, _ = auth()

    pull(client, headers)

    assert waits == [1.5]


def test_clean_fragment_costs_one_and_counts(client, auth, api_mod, monkeypatch):
    no_chaos(monkeypatch)
    headers, _ = auth()
    start = api_mod.TEAM_TOKENS["team-alpha"]["remaining"]

    pull(client, headers)
    drain(client)

    assert api_mod.TEAM_TOKENS["team-alpha"]["remaining"] == start - 1
    record = api_mod.TEAM_DATA["team-alpha"]
    assert len(record["seen"]) == 1
    assert record["requests_ok"] == 1


def test_repeated_words_do_not_inflate_coverage(client, auth, api_mod, monkeypatch):
    no_chaos(monkeypatch)
    monkeypatch.setattr(api_mod.random, "choice", lambda seq: api_mod.FRAGMENTS[3])
    headers, _ = auth()

    for _ in range(4):
        pull(client, headers)

    record = api_mod.TEAM_DATA["team-alpha"]
    assert record["seen"] == {3}
    assert record["requests_ok"] == 4


def test_full_grind_reaches_total_coverage(client, auth, api_mod, monkeypatch):
    no_chaos(monkeypatch)
    monkeypatch.setattr(api_mod, "TOKEN_LIMIT", 500)
    headers, _ = auth()
    counter = {"i": 0}

    def cycle(seq):
        frag = seq[counter["i"] % len(seq)]
        counter["i"] += 1
        return frag

    monkeypatch.setattr(api_mod.random, "choice", cycle)
    for _ in range(len(api_mod.WORDS)):
        assert pull(client, headers).status_code == 202

    assert len(api_mod.TEAM_DATA["team-alpha"]["seen"]) == len(api_mod.WORDS)
