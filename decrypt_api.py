"""Decrypt the Narrative — a chaos-engineering API challenge.

Teams authenticate, pull word fragments from a deliberately unreliable
endpoint, and reassemble the hidden narrative. The narrative itself is read
from the NARRATIVE_TEXT environment variable so that it never lives in
source control.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yaml
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent

# -------------------------------------------------------------
# Configuration — everything here is overridable at deploy time
# -------------------------------------------------------------
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


TOKEN_LIMIT = _env_int("TOKEN_LIMIT", 20)
IDLE_TIMEOUT = _env_int("IDLE_TIMEOUT", 1800)  # 30 minutes
ACTIVE_LIMIT = _env_int("ACTIVE_LIMIT", 150)
CHAOS_RATE = _env_float("CHAOS_RATE", 0.55)
CLEANUP_INTERVAL = _env_int("CLEANUP_INTERVAL", 60)
SNAPSHOT_INTERVAL = _env_int("SNAPSHOT_INTERVAL", 15)
STATE_FILE = os.getenv("STATE_FILE")  # unset = no persistence
CALLBACK_DELAY = (1.0, 2.0)
CALLBACK_TIMEOUT = 5.0
MAX_PENDING_CALLBACKS = 200

PLACEHOLDER_TEXT = (
    "Set the NARRATIVE TEXT environment variable to the narrative you want teams "
    "to reassemble, because this placeholder is all they can see until you do."
)

_raw_text = " ".join(os.getenv("NARRATIVE_TEXT", "").split())
USING_PLACEHOLDER = not _raw_text
FULL_TEXT = _raw_text or PLACEHOLDER_TEXT

WORDS = FULL_TEXT.split()
FRAGMENTS = [{"word": w, "position": i} for i, w in enumerate(WORDS)]
TEXT_FINGERPRINT = hashlib.sha256(FULL_TEXT.encode()).hexdigest()[:12]

# 1–20 chars, must start with a letter or digit and must not end in a space, so
# a name can never render as a blank row on the scoreboard.
TEAM_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9 _-]{0,18}[A-Za-z0-9_-])?$")
START_TIME = time.time()

CHAOS_TYPES = [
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

ACK_CHAOS_TYPES = [
    "delay",
    "malformed_json",
    "broken_json",
    "error_code",
    "empty_response",
    "html_injection",
]

CALLBACK_CHAOS_TYPES = [kind for kind in CHAOS_TYPES if kind != "error_code"]

RAW_BODIES = {
    "malformed_json": '{"word": "spl1t", "pos":',
    "broken_json": "{not valid json at all",
    "html_injection": "<html><body><h1>Error</h1></body></html>",
    "empty_response": "{}",
}

# -------------------------------------------------------------
# State stores
# -------------------------------------------------------------
TEAM_TOKENS: dict[str, dict] = {}
TEAM_DATA: dict[str, dict] = {}
CHAOS_EVENTS: dict[str, list] = {}
COMPLETED_TEAMS: set[str] = set()
RECENT_CHAOS: deque = deque(maxlen=30)  # feeds the dashboard ticker
PENDING_CALLBACKS: set = set()
HTTP_CLIENT = None
ACKS_IN_FLIGHT = 0


def current_time() -> float:
    return time.time()


def new_team_record(now: float) -> dict:
    return {
        "seen": set(),          # distinct word positions delivered intact
        "requests_ok": 0,       # fragment calls that returned a clean fragment
        "submissions": 0,
        "tokens_issued": 0,
        "start_time": now,
    }


def team_record(team: str) -> dict:
    return TEAM_DATA.setdefault(team, new_team_record(current_time()))


def mark_seen(team: str, positions) -> None:
    """Record word positions that reached the team with their true value."""
    record = team_record(team)
    record["seen"].update(positions)
    record["requests_ok"] += 1


# -------------------------------------------------------------
# Persistence (opt-in via STATE_FILE)
# -------------------------------------------------------------
def save_state() -> None:
    if not STATE_FILE:
        return
    payload = {
        "fingerprint": TEXT_FINGERPRINT,
        "saved_at": current_time(),
        "tokens": TEAM_TOKENS,
        "teams": {
            team: {**record, "seen": sorted(record["seen"])}
            for team, record in TEAM_DATA.items()
        },
        "chaos": CHAOS_EVENTS,
        "completed": sorted(COMPLETED_TEAMS),
    }
    tmp = Path(f"{STATE_FILE}.tmp")
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload))
        tmp.replace(STATE_FILE)
    except OSError as exc:
        print(f"[state] snapshot failed: {exc}")


def load_state() -> None:
    if not STATE_FILE or not Path(STATE_FILE).exists():
        return
    try:
        payload = json.loads(Path(STATE_FILE).read_text())
    except (OSError, ValueError) as exc:
        print(f"[state] snapshot unreadable, starting fresh: {exc}")
        return

    # A snapshot taken against a different narrative would carry meaningless
    # word positions, so refuse it rather than corrupt the scoreboard.
    if payload.get("fingerprint") != TEXT_FINGERPRINT:
        print("[state] snapshot belongs to a different narrative, ignoring")
        return

    TEAM_TOKENS.update(payload.get("tokens", {}))
    for team, record in payload.get("teams", {}).items():
        TEAM_DATA[team] = {**record, "seen": set(record.get("seen", []))}
    CHAOS_EVENTS.update(payload.get("chaos", {}))
    COMPLETED_TEAMS.update(payload.get("completed", []))
    print(f"[state] restored {len(TEAM_TOKENS)} team(s) from {STATE_FILE}")


def evict_idle_teams() -> int:
    cutoff = current_time() - IDLE_TIMEOUT
    stale = [team for team, tok in TEAM_TOKENS.items() if tok["timestamp"] < cutoff]
    for team in stale:
        TEAM_TOKENS.pop(team, None)
        TEAM_DATA.pop(team, None)
        CHAOS_EVENTS.pop(team, None)
        COMPLETED_TEAMS.discard(team)
    return len(stale)


# -------------------------------------------------------------
# Background housekeeping
# -------------------------------------------------------------
async def housekeeping() -> None:
    """Evict idle teams and snapshot state without waiting on a dashboard hit."""
    while True:
        await asyncio.sleep(min(CLEANUP_INTERVAL, SNAPSHOT_INTERVAL))
        try:
            evicted = evict_idle_teams()
            if evicted:
                print(f"[cleanup] evicted {evicted} idle team(s)")
            save_state()
        except Exception as exc:  # never let the loop die mid-event
            print(f"[housekeeping] {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global HTTP_CLIENT
    if USING_PLACEHOLDER:
        print("[config] NARRATIVE_TEXT is unset — serving the placeholder narrative")
    print(f"[config] narrative={len(WORDS)} words fingerprint={TEXT_FINGERPRINT}")
    load_state()
    HTTP_CLIENT = httpx.AsyncClient(
        timeout=CALLBACK_TIMEOUT,
        follow_redirects=False,
        limits=httpx.Limits(max_connections=MAX_PENDING_CALLBACKS),
    )
    task = asyncio.create_task(housekeeping())
    try:
        yield
    finally:
        task.cancel()
        await cancel_pending_callbacks()
        save_state()
        await HTTP_CLIENT.aclose()


app = FastAPI(title="Decrypt the Narrative API", lifespan=lifespan)

with open(BASE_DIR / "openapi.yaml") as f:
    custom_spec = yaml.safe_load(f)

app.openapi = lambda: custom_spec
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

# Teams call this from their own scripts, so any origin may read it. No cookies
# are involved, so credentials stay off — "*" plus credentials is a combination
# browsers reject anyway.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# -------------------------------------------------------------
# Token validation
# -------------------------------------------------------------
def validate_token(team: str, token: str, require_remaining: bool = True) -> dict:
    """Shared validator for token presence, expiry, and remaining count."""
    if not team or not token:
        raise HTTPException(status_code=400, detail="Missing team or token header")

    token_data = TEAM_TOKENS.get(team)
    now = current_time()

    if not token_data:
        raise HTTPException(status_code=401, detail="No active token found for team")

    if now - token_data["timestamp"] > IDLE_TIMEOUT:
        raise HTTPException(status_code=401, detail="Token expired. Please re-authenticate.")

    if token_data["token"] != token:
        raise HTTPException(status_code=403, detail="Invalid token for team")

    if require_remaining and token_data["remaining"] <= 0:
        raise HTTPException(status_code=403, detail="Token limit reached")

    token_data["timestamp"] = now
    return token_data


INVALID_CALLBACK = "Invalid callback URL: must be http or https and include a host"


def parse_callback(url):
    if not url:
        raise HTTPException(status_code=400, detail="Missing callback header")

    try:
        parts = urlsplit(url)
    except ValueError:
        raise HTTPException(status_code=400, detail=INVALID_CALLBACK) from None

    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(status_code=400, detail=INVALID_CALLBACK)

    try:
        _ = parts.port
    except ValueError:
        raise HTTPException(status_code=400, detail=INVALID_CALLBACK) from None

    return url


# -------------------------------------------------------------
# Chaos
# -------------------------------------------------------------
def chaos_scale(team: str) -> float:
    elapsed_minutes = (current_time() - team_record(team)["start_time"]) / 60
    return min(1 + (elapsed_minutes * 0.1), 2.0)


def roll_chaos(team: str, pool: list):
    if random.random() >= CHAOS_RATE:
        return None

    chaos_type = random.choice(pool)
    event = {"ts": current_time(), "type": chaos_type, "team": team}
    CHAOS_EVENTS.setdefault(team, []).append({"ts": event["ts"], "type": chaos_type})
    RECENT_CHAOS.append(event)
    return chaos_type


def roll_callback_chaos(team: str):
    return roll_chaos(team, CALLBACK_CHAOS_TYPES)


def roll_ack_chaos(team: str):
    return roll_chaos(team, ACK_CHAOS_TYPES)


def drain_quota(team: str) -> None:
    token_data = TEAM_TOKENS.get(team)
    if token_data:
        token_data["remaining"] = max(0, token_data["remaining"] - random.randint(1, 3))


def callback_fragment(team: str, kind) -> dict:
    pool = FRAGMENTS[-10:] if kind == "out_of_order" else FRAGMENTS
    frag = dict(random.choice(pool))

    if kind == "reverse_text":
        frag["word"] = frag["word"][::-1]
        return frag

    if kind == "unicode_garble":
        frag["word"] = frag["word"] + random.choice(["μΩλ", "Ʃ∂∆", "☠️"])
        return frag

    mark_seen(team, [frag["position"]])
    if kind == "duplicate_fragment":
        return {"fragments": [frag, frag]}
    return frag


def callback_content(team: str, request_id: str, kind) -> str:
    if kind in RAW_BODIES:
        return RAW_BODIES[kind]
    return json.dumps({"request_id": request_id, **callback_fragment(team, kind)})


def build_callback(team: str, request_id: str, kind) -> tuple:
    wait = random.uniform(*CALLBACK_DELAY)
    if kind == "delay":
        wait += random.uniform(0.5, 2.5) * chaos_scale(team)
    elif kind == "slow_burst":
        wait += sum(random.uniform(0.3, 1.0) for _ in range(random.randint(3, 6)))
    elif kind == "token_drain":
        drain_quota(team)
    return wait, callback_content(team, request_id, kind)


async def apply_ack_chaos(team: str):
    kind = roll_ack_chaos(team)

    if kind == "delay":
        await asyncio.sleep(random.uniform(0.5, 2.5) * chaos_scale(team))
    elif kind == "error_code":
        raise HTTPException(
            status_code=random.choice([418, 429, 500, 504]),
            detail="Chaos error event triggered",
        )
    elif kind in RAW_BODIES:
        return PlainTextResponse(RAW_BODIES[kind], media_type="application/json")

    return None


async def post_callback(url: str, request_id: str, content: str) -> None:
    async with HTTP_CLIENT.stream(
        "POST",
        url,
        content=content,
        headers={"Content-Type": "application/json", "X-Request-Id": request_id},
    ):
        pass


async def send_callback(url: str, request_id: str, content: str) -> None:
    try:
        await asyncio.wait_for(
            post_callback(url, request_id, content),
            timeout=CALLBACK_TIMEOUT,
        )
    except (asyncio.TimeoutError, httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
        print(f"[callback] {request_id} to {url} failed: {exc!r}")


async def deliver_callback(url: str, request_id: str, content: str, wait: float) -> None:
    await asyncio.sleep(wait)
    await send_callback(url, request_id, content)


def schedule_callback(url: str, request_id: str, content: str, wait: float) -> None:
    task = asyncio.create_task(deliver_callback(url, request_id, content, wait))
    PENDING_CALLBACKS.add(task)
    task.add_done_callback(PENDING_CALLBACKS.discard)


async def cancel_pending_callbacks() -> None:
    pending = list(PENDING_CALLBACKS)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


# -------------------------------------------------------------
# Auth
# -------------------------------------------------------------
@app.post("/auth")
async def issue_token(team: str = Header(None)):
    """Issue a token, or hand back the team's existing one if it still has quota."""
    if not team:
        raise HTTPException(status_code=400, detail="Missing team header")

    if not TEAM_NAME_RE.fullmatch(team):
        raise HTTPException(
            status_code=400,
            detail="Invalid team name: 1-20 characters, letters, digits, spaces, "
                   "underscores and hyphens only, starting with a letter or digit",
        )

    if team not in TEAM_TOKENS and len(TEAM_TOKENS) >= ACTIVE_LIMIT:
        raise HTTPException(status_code=403, detail="Team limit reached. Please try again later.")

    now = current_time()
    existing = TEAM_TOKENS.get(team)

    if existing and existing["remaining"] > 0:
        existing["timestamp"] = now
        return {"token": existing["token"], "team": team, "remaining": existing["remaining"]}

    token = str(uuid.uuid4())
    TEAM_TOKENS[team] = {
        "token": token,
        "remaining": TOKEN_LIMIT,
        "max": TOKEN_LIMIT,
        "timestamp": now,
    }
    record = team_record(team)
    record["tokens_issued"] += 1
    return {"token": token, "team": team, "remaining": TOKEN_LIMIT}


# -------------------------------------------------------------
# Fragment (chaos lives here)
# -------------------------------------------------------------
@app.get("/fragment")
async def get_fragment(
    team: str = Header(None),
    token: str = Header(None),
    callback: str = Header(None),
):
    """Accept a fragment request and deliver the word to the callback."""
    global ACKS_IN_FLIGHT
    token_data = validate_token(team, token)
    url = parse_callback(callback)
    if len(PENDING_CALLBACKS) + ACKS_IN_FLIGHT >= MAX_PENDING_CALLBACKS:
        raise HTTPException(
            status_code=503,
            detail="Too many callbacks in flight. Try again shortly.",
        )
    token_data["remaining"] -= 1

    ACKS_IN_FLIGHT += 1
    try:
        override = await apply_ack_chaos(team)
    finally:
        ACKS_IN_FLIGHT -= 1
    request_id = str(uuid.uuid4())
    kind = roll_callback_chaos(team)
    wait, content = build_callback(team, request_id, kind)
    schedule_callback(url, request_id, content, wait)

    if override is not None:
        return override
    return JSONResponse({"request_id": request_id, "status": "accepted"}, status_code=202)


# -------------------------------------------------------------
# Validate (no chaos)
# -------------------------------------------------------------
@app.post("/validate")
async def validate_submission(payload: dict, team: str = Header(None), token: str = Header(None)):
    """Check a team's reconstructed narrative against the canonical text.

    The coverage gate is free; a genuine attempt costs a token.
    """
    token_data = validate_token(team, token)
    record = team_record(team)

    if len(record["seen"]) < len(WORDS):
        raise HTTPException(
            status_code=403,
            detail=f"You've seen {len(record['seen'])} of {len(WORDS)} words. "
                   "Keep exploring fragments before submitting.",
        )

    submitted_text = payload.get("submission")
    if not submitted_text or not isinstance(submitted_text, str):
        raise HTTPException(status_code=400, detail="Missing submission")

    token_data["remaining"] -= 1
    record["submissions"] += 1

    def normalize(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()

    if normalize(submitted_text) != normalize(FULL_TEXT):
        raise HTTPException(status_code=400, detail="Incorrect submission")

    completed_at = current_time()
    record["completed_time"] = completed_at
    COMPLETED_TEAMS.add(team)
    save_state()

    return {
        "team": team,
        "status": "success",
        "message": "Correct submission! Challenge complete.",
        "completed_at": completed_at,
        "duration": completed_at - record["start_time"],
    }


# -------------------------------------------------------------
# Status (read-only; the dashboard polls this)
# -------------------------------------------------------------
@app.get("/status")
async def get_status():
    now = current_time()
    total_words = len(WORDS)
    teams_out = []

    for team, token_data in TEAM_TOKENS.items():
        record = TEAM_DATA.get(team, {})
        start = record.get("start_time", now)
        completed_time = record.get("completed_time")
        teams_out.append({
            "team": team,
            "unique_seen": len(record.get("seen", ())),
            "requests_ok": record.get("requests_ok", 0),
            "submissions": record.get("submissions", 0),
            "remaining": token_data["remaining"],
            "max": token_data.get("max", TOKEN_LIMIT),
            "completed": team in COMPLETED_TEAMS,
            "chaos": len(CHAOS_EVENTS.get(team, ())),
            "tokens_issued": record.get("tokens_issued", 1),
            "duration": (completed_time or now) - start,
            # Seconds since this team's last request, so the scoreboard can
            # tell a team that is grinding from one that has wandered off.
            "idle_seconds": now - token_data["timestamp"],
        })

    return {
        "teams": teams_out,
        "total_chaos": sum(len(v) for v in CHAOS_EVENTS.values()),
        "total_words": total_words,
        "recent_chaos": list(RECENT_CHAOS)[::-1],
        "uptime": now - START_TIME,
    }


# -------------------------------------------------------------
# Dashboard + health
# -------------------------------------------------------------
@app.get("/", include_in_schema=False)
async def serve_dashboard():
    path = BASE_DIR / "dashboard.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="dashboard.html not found")
    return FileResponse(path, media_type="text/html")


@app.get("/dashboard", include_in_schema=False)
async def redirect_dashboard():
    return RedirectResponse(url="/")


@app.get("/about", include_in_schema=False)
async def serve_about():
    path = BASE_DIR / "about.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="about.html not found")
    return FileResponse(path, media_type="text/html")


@app.get("/health")
async def health():
    return {
        "ok": True,
        "uptime": current_time() - START_TIME,
        "teams_active": len(TEAM_TOKENS),
        "narrative_configured": not USING_PLACEHOLDER,
    }
