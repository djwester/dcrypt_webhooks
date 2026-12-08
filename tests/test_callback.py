"""Callback delivery: what is sent, to where, and what it costs."""

import json

import pytest

from conftest import (
    DEFAULT_CALLBACK_DELAY,
    capture_waits,
    drain,
    force_chaos,
    no_chaos,
    pull,
)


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
    bounds = []

    def record(a, b):
        bounds.append((a, b))
        return 1.5

    monkeypatch.setattr(api_mod.random, "uniform", record)
    waits = capture_waits(monkeypatch)
    headers, _ = auth()

    pull(client, headers)

    assert bounds == [(1.0, 2.0)]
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


CALLBACK_KINDS = [
    "delay",
    "malformed_json",
    "broken_json",
    "duplicate_fragment",
    "empty_response",
    "html_injection",
    "slow_burst",
    "token_drain",
    "reverse_text",
    "unicode_garble",
    "out_of_order",
]

COUNTS_AS_SEEN = {"delay", "slow_burst", "token_drain", "duplicate_fragment", "out_of_order"}


def deliver_one(client, auth, callbacks):
    headers, _ = auth()
    ack = pull(client, headers)
    drain(client)
    assert len(callbacks) == 1
    return ack, callbacks[0]


@pytest.mark.parametrize("kind", CALLBACK_KINDS)
def test_every_callback_chaos_event_is_recorded(client, auth, api_mod, monkeypatch, kind):
    force_chaos(monkeypatch, kind)
    headers, _ = auth()

    pull(client, headers)

    events = api_mod.CHAOS_EVENTS["team-alpha"]
    assert [e["type"] for e in events] == [kind]
    assert events[0]["ts"] > 0
    recent = list(api_mod.RECENT_CHAOS)
    assert recent[-1]["type"] == kind
    assert recent[-1]["team"] == "team-alpha"


@pytest.mark.parametrize("kind", CALLBACK_KINDS)
def test_every_callback_chaos_event_still_costs_quota(client, auth, api_mod, monkeypatch, kind):
    force_chaos(monkeypatch, kind)
    headers, _ = auth()
    start = api_mod.TEAM_TOKENS["team-alpha"]["remaining"]

    pull(client, headers)

    assert start - api_mod.TEAM_TOKENS["team-alpha"]["remaining"] >= 1


@pytest.mark.parametrize("kind", CALLBACK_KINDS)
def test_coverage_only_credits_intact_words(client, auth, api_mod, monkeypatch, kind):
    force_chaos(monkeypatch, kind)
    headers, _ = auth()

    pull(client, headers)

    seen = api_mod.TEAM_DATA["team-alpha"]["seen"]
    if kind in COUNTS_AS_SEEN:
        assert len(seen) == 1, f"{kind} delivers a real word and should count"
    else:
        assert seen == set(), f"{kind} delivers nothing usable and must not count"


@pytest.mark.parametrize("kind", ["delay", "slow_burst"])
def test_timing_events_still_deliver_a_real_fragment(client, auth, api_mod, callbacks, monkeypatch, kind):
    force_chaos(monkeypatch, kind, fragment_index=2)

    _, sent = deliver_one(client, auth, callbacks)

    body = json.loads(sent["content"])
    assert (body["word"], body["position"]) == (api_mod.WORDS[2], 2)


def test_delay_adds_to_the_wait(client, auth, api_mod, monkeypatch):
    force_chaos(monkeypatch, "delay")
    monkeypatch.setattr(api_mod.random, "uniform", lambda a, b: b)
    monkeypatch.setattr(api_mod, "CALLBACK_DELAY", (1.0, 2.0))
    waits = capture_waits(monkeypatch)
    headers, _ = auth()

    pull(client, headers)

    assert waits[0] >= 4.5


def test_slow_burst_adds_stacked_pauses(client, auth, api_mod, monkeypatch):
    force_chaos(monkeypatch, "slow_burst")
    monkeypatch.setattr(api_mod.random, "uniform", lambda a, b: b)
    monkeypatch.setattr(api_mod, "CALLBACK_DELAY", (1.0, 2.0))
    waits = capture_waits(monkeypatch)
    headers, _ = auth()

    pull(client, headers)

    assert waits[0] == pytest.approx(5.0)


@pytest.mark.parametrize("kind", ["malformed_json", "broken_json"])
def test_unparseable_callbacks_still_carry_the_request_id_header(client, auth, callbacks, monkeypatch, kind):
    force_chaos(monkeypatch, kind)

    ack, sent = deliver_one(client, auth, callbacks)

    with pytest.raises(json.JSONDecodeError):
        json.loads(sent["content"])
    assert sent["request_id"] == ack.json()["request_id"]


def test_html_injection_callback(client, auth, callbacks, monkeypatch):
    force_chaos(monkeypatch, "html_injection")
    _, sent = deliver_one(client, auth, callbacks)
    assert sent["content"].lstrip().startswith("<html")


def test_empty_response_callback(client, auth, callbacks, monkeypatch):
    force_chaos(monkeypatch, "empty_response")
    _, sent = deliver_one(client, auth, callbacks)
    assert json.loads(sent["content"]) == {}


def test_duplicate_fragment_callback_shape(client, auth, callbacks, monkeypatch):
    force_chaos(monkeypatch, "duplicate_fragment", fragment_index=4)

    _, sent = deliver_one(client, auth, callbacks)

    body = json.loads(sent["content"])
    assert set(body) == {"request_id", "fragments"}
    assert len(body["fragments"]) == 2
    assert body["fragments"][0] == body["fragments"][1]
    assert body["fragments"][0]["position"] == 4


def test_token_drain_takes_extra_quota(client, auth, api_mod, monkeypatch):
    force_chaos(monkeypatch, "token_drain")
    headers, _ = auth()
    start = api_mod.TEAM_TOKENS["team-alpha"]["remaining"]

    pull(client, headers)

    assert api_mod.TEAM_TOKENS["team-alpha"]["remaining"] == start - 2


def test_token_drain_never_goes_negative(client, auth, api_mod, monkeypatch):
    force_chaos(monkeypatch, "token_drain")
    headers, _ = auth()
    api_mod.TEAM_TOKENS["team-alpha"]["remaining"] = 1

    pull(client, headers)

    assert api_mod.TEAM_TOKENS["team-alpha"]["remaining"] == 0


def test_reverse_text_corrupts_the_word(client, auth, api_mod, callbacks, monkeypatch):
    force_chaos(monkeypatch, "reverse_text", fragment_index=0)

    _, sent = deliver_one(client, auth, callbacks)

    body = json.loads(sent["content"])
    assert body["position"] == 0
    assert body["word"] == api_mod.WORDS[0][::-1]
    assert api_mod.FRAGMENTS[0]["word"] == api_mod.WORDS[0]


def test_unicode_garble_appends_junk(client, auth, api_mod, callbacks, monkeypatch):
    force_chaos(monkeypatch, "unicode_garble", fragment_index=0)

    _, sent = deliver_one(client, auth, callbacks)

    word = json.loads(sent["content"])["word"]
    assert word.startswith(api_mod.WORDS[0])
    assert word != api_mod.WORDS[0]
    assert api_mod.FRAGMENTS[0]["word"] == api_mod.WORDS[0]


def test_out_of_order_returns_a_genuine_tail_word(client, auth, api_mod, callbacks, monkeypatch):
    force_chaos(monkeypatch, "out_of_order")

    _, sent = deliver_one(client, auth, callbacks)

    body = json.loads(sent["content"])
    assert body["word"] == api_mod.WORDS[body["position"]]
    assert body["position"] >= max(0, len(api_mod.WORDS) - 10)


def test_chaos_rate_zero_disables_chaos(client, auth, api_mod, monkeypatch):
    no_chaos(monkeypatch)
    headers, _ = auth()
    for _ in range(15):
        assert pull(client, headers).status_code == 202
    assert "team-alpha" not in api_mod.CHAOS_EVENTS


def test_chaos_rate_one_rolls_chaos_every_call(client, auth, api_mod, monkeypatch):
    monkeypatch.setattr(api_mod, "CHAOS_RATE", 1.0)
    monkeypatch.setattr(api_mod, "TOKEN_LIMIT", 100)
    monkeypatch.setattr(api_mod.random, "randint", lambda a, b: a)
    monkeypatch.setattr(api_mod.random, "uniform", lambda a, b: 0.0)
    headers, _ = auth()

    for _ in range(10):
        pull(client, headers)

    assert len(api_mod.CHAOS_EVENTS["team-alpha"]) >= 10


def test_recent_chaos_is_capped(client, auth, api_mod, monkeypatch):
    force_chaos(monkeypatch, "empty_response")
    monkeypatch.setattr(api_mod, "TOKEN_LIMIT", 100)
    headers, _ = auth()

    for _ in range(40):
        pull(client, headers)

    assert len(api_mod.RECENT_CHAOS) == api_mod.RECENT_CHAOS.maxlen == 30
