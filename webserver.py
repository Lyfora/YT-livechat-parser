from flask import Flask, request, jsonify
from threading import Thread, Lock
import os
import asyncio
import hmac
import json
import logging

logging.basicConfig(level=logging.INFO)

app = Flask('')

# Shared references injected by lily-bot.py
_bot = None
_song_list = None
_active_streams = None
_current_idx_ref = None
_paused_ref = None
_save_cache = None
_send_song_list = None  # coroutine fn: async def send_song_list(channel)

def setup(bot_instance, song_list, active_streams, idx_ref, send_song_list_fn, paused_ref=None, save_cache_fn=None):
    """Called from lily-bot.py to give this module access to bot state."""
    global _bot, _song_list, _active_streams, _current_idx_ref, _send_song_list, _paused_ref, _save_cache
    _paused_ref = paused_ref
    _save_cache = save_cache_fn
    _bot = bot_instance
    _song_list = song_list
    _active_streams = active_streams
    _current_idx_ref = idx_ref
    _send_song_list = send_song_list_fn

# A webhook is accepted if its X-Webhook-Token matches any of these .env values
TOKEN_NAMES = ('TRAKTEER_TOKEN', 'TRAKTEER_TOKEN_LYFORA')

@app.route('/')
def home():
    return "Discord Bot is Ok"

# Donations that arrive while no stream is monitored wait here until !start_live_chat
PENDING_FILE = 'pending_trakteer.json'
_pending_lock = Lock()

def _one_line(value) -> str:
    """Collapse newlines/extra spaces so a song stays on one queue line."""
    return ' '.join(str(value or '').split())

def _reply(code, status, message, **extra):
    """Every webhook answer is logged with its reason and returned as JSON."""
    log = logging.info if code < 400 else logging.warning
    log(f"Trakteer webhook -> {code} {status}: {message}")
    return jsonify({"status": status, "message": message, **extra}), code

def _load_state():
    """{'songs': waiting donations, 'seen': transaction_ids already saved while no stream was up}."""
    try:
        with open(PENDING_FILE, encoding='utf-8') as f:
            state = json.load(f)
    except (FileNotFoundError, ValueError):
        state = {}
    if isinstance(state, list):  # older file: just the songs
        state = {"songs": state}
    state.setdefault("songs", [])
    state.setdefault("seen", [])
    return state

def _save_state(state):
    tmp = PENDING_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, PENDING_FILE)

def _already_saved(transaction_id) -> bool:
    with _pending_lock:
        return bool(transaction_id) and transaction_id in _load_state()["seen"]

def _hold_donation(name, message, transaction_id) -> int:
    """Save a donation for later. Returns how many are waiting."""
    with _pending_lock:
        state = _load_state()
        state["songs"].append({"name": name, "message": message})
        if transaction_id:
            state["seen"] = (state["seen"] + [transaction_id])[-500:]
        _save_state(state)
        return len(state["songs"])

def take_pending():
    """Return the waiting donations and clear them (seen transaction_ids are kept)."""
    with _pending_lock:
        state = _load_state()
        songs = state["songs"]
        if songs:
            state["songs"] = []
            _save_state(state)
        return songs

@app.route('/trakteer-webhook', methods=['POST'])
def trakteer_webhook():
    logging.info("=== TRAKTEER WEBHOOK HIT ===")
    logging.info(f"Body: {request.get_data(as_text=True)}")  # headers are not logged: they contain the token

    # Read per request: lily-bot.py imports this module before load_dotenv() has loaded .env
    expected = [value for value in (os.getenv(n, '').strip() for n in TOKEN_NAMES) if value]
    if not expected:
        return _reply(500, "token_not_configured",
                      f"Neither {' nor '.join(TOKEN_NAMES)} is set in .env, so the webhook rejects every request.")
    token = request.headers.get('X-Webhook-Token', '').encode()
    if not any(hmac.compare_digest(token, value.encode()) for value in expected):
        return _reply(401, "unauthorized",
                      f"Wrong or missing X-Webhook-Token header. It must equal {' or '.join(TOKEN_NAMES)} in .env.")

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return _reply(400, "invalid_body",
                      "Body must be a non-empty JSON object sent as application/json "
                      f"(got Content-Type '{request.content_type}', {len(request.get_data())} bytes).")

    # Only these two fields are used; the rest of Trakteer's payload is ignored
    name = _one_line(data.get('supporter_name')) or 'Anonymous'
    message = _one_line(data.get('supporter_message'))
    if not message:
        return _reply(200, "ignored",
                      f"Donation from {name} has an empty supporter_message, so there is no song to queue.")
    song = f"(Trakteer) - {message} - {name}"

    # A resend of a donation that was saved while no stream was up must not add it twice
    transaction_id = _one_line(data.get('transaction_id'))
    if _already_saved(transaction_id):
        return _reply(200, "duplicate", "This donation was already saved, so it is not added twice.",
                      supporter_name=name, supporter_message=message, song=song)

    if not _active_streams:
        try:
            waiting = _hold_donation(name, message, transaction_id)
        except OSError as e:
            return _reply(500, "not_saved", f"No stream is up, and the song could not be saved: {e}")
        return _reply(400, "no_stream",
                      f"No stream is up. Song saved ({waiting} waiting); it is added after !start_live_chat. "
                      "No need to send it again.",
                      supporter_name=name, supporter_message=message, song=song)

    # Pick the first active channel (there is typically only one)
    channel = _bot.get_channel(next(iter(_active_streams)))
    if channel is None:
        return _reply(500, "channel_not_found",
                      "The Discord channel of the active stream was not found. "
                      "Run !stop_live_chat then !start_live_chat again.", song=song)

    # Note: !pause / !pause <n> only affect YouTube chat requests. Trakteer donations are paid,
    # so they are always queued while a stream is active.
    # Schedule the coroutine on the bot's event loop
    asyncio.run_coroutine_threadsafe(
        _add_song_from_trakteer(channel, name, message),
        _bot.loop
    )
    return _reply(200, "ok", "Song added to the queue.",
                  supporter_name=name, supporter_message=message, song=song)


async def _add_song_from_trakteer(channel, supporter_name: str, song_title: str):
    """Add a song to the queue and post a Discord embed (mirrors !add logic)."""
    import discord

    _current_idx_ref['value'] += 1
    idx = _current_idx_ref['value']
    song_display = f"(Trakteer) - {song_title}"
    _song_list[idx] = [song_display, supporter_name, 'trakteer']
    if _save_cache:
        _save_cache()

    embed = discord.Embed(
        description=song_display,
        color=discord.Color.green()
    )
    embed.set_author(name=supporter_name)
    embed.set_footer(text="Trakteer Donation 💚")
    await channel.send(embed=embed)
    if _send_song_list:
        await _send_song_list(channel)


def run():
    app.run(host="0.0.0.0", port=8080)

def keep_alive():
    t = Thread(target=run)
    t.daemon = True
    t.start()