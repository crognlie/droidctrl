#!/usr/bin/env python3
"""
Streams raw H.264 from Android screenrecord over WebSocket.
Uses `adb shell exec screenrecord` so that killing the container-side
process causes adbd to SIGHUP the phone-side process group, cleanly
terminating screenrecord with no zombie processes.
"""
import asyncio
import hmac
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from collections import deque
from aiohttp import web

SETTINGS_FILE = "/data/stream_settings.json"
BIT_RATE = os.environ.get("BIT_RATE", "8M")

# Whether gnirehtet (phone-side internet reverse tether — see start.sh) is
# actually running in this container, so a gnirehtet_enabled item can be
# registered to toggle it on/off without touching the underlying tunnel.
GNIREHTET_AVAILABLE = (os.environ.get("REVERSE_TETHER", "false").lower() == "true"
                       and shutil.which("gnirehtet") is not None)

# Rolling in-memory buffer of raw H.264 so a recent clip can be pulled on
# demand (e.g. by automator at round end) via GET /clip?seconds=30. Buffering
# itself costs no extra CPU — screenrecord already runs continuously while
# any client (including automator's passive stream connection) is attached,
# so this just retains bytes that were already flowing. Decode/remux only
# happens when a clip is actually requested.
CLIP_BUFFER = os.environ.get("CLIP_BUFFER", "true").lower() in ("1", "true")
CLIP_BUFFER_SECONDS = float(os.environ.get("CLIP_BUFFER_SECONDS", "60"))
# CRF for the /clip re-encode. Higher = smaller/lower quality. The buffered
# source is a raw stream-copy at the live bitrate (BIT_RATE, default 8M),
# which is far more than needed for a saved highlight clip.
CLIP_ENCODE_CRF = os.environ.get("CLIP_ENCODE_CRF", "28")

SCREEN_W = os.environ.get("SCREEN_W", "0")
SCREEN_H = os.environ.get("SCREEN_H", "0")

RES_DIVISOR = 1     # 1=full, 2=half, 4=quarter native resolution
NATIVE_W    = 0     # detected from `adb shell wm size` at startup
NATIVE_H    = 0


def _parse_bps(val: str) -> int:
    """Parse a bitrate string to bits-per-second.
    Accepts: '8M' → 8_000_000, '512k' → 512_000, '6000000' → 6_000_000."""
    v = val.strip().upper()
    if v.endswith("M"):
        return int(float(v[:-1]) * 1_000_000)
    if v.endswith("K"):
        return int(float(v[:-1]) * 1_000)
    return int(float(v))

clients: set[web.WebSocketResponse] = set()
passive_clients: set[web.WebSocketResponse] = set()  # subset of clients; excluded from restart decisions
stream_proc: asyncio.subprocess.Process | None = None
stream_gen = 0
# monotonic time when the most recent non-passive viewer disconnected.
# None until the first one leaves. A reconnect inside VIEWER_REJOIN_SECS
# reuses the running encoder instead of restarting screenrecord.
_last_nonpassive_left: float | None = None
VIEWER_REJOIN_SECS = 60.0
# SPS+PPS bytes from the most recent keyframe. Injected into every joiner
# that is not restarting the stream, so a second viewer can configure
# VideoDecoder without waiting for the next screenrecord start.
_cached_headers: bytes = b""
# Optional shared token. Off when unset, so the automator and the current
# tailnet keep working. Header or cookie only — never a query string.
DROIDCTRL_TOKEN = os.environ.get("DROIDCTRL_TOKEN", "").strip()
# Each entry: (monotonic_ts, chunk_bytes, chunk_contains_idr)
_clip_buffer: deque = deque()


# Unified item registry — type is "button", "toggle", or "numeric".
# button/toggle: {type, desc, state (bool), order, preserve_state}
# numeric:       {type, desc, value (float), order, preserve_state}
items: dict[str, dict] = {}

# Last time an automator checked in via /item/heartbeat. None means no
# automator has ever connected (or one hasn't since the last decay), so the
# decay guardian leaves existing items alone until a heartbeat arrives.
_last_item_heartbeat: float | None = None
ITEM_DECAY_SECS = 30

# Items droidctrl registers for its own built-in features (as opposed to
# ones registered by an external client like automator) — exempt from
# item_decay_guardian since they aren't tied to automator's liveness.
_NATIVE_ITEM_IDS = {"gnirehtet_enabled"}


def _item_list():
    return sorted([
        {"id": iid, "type": i["type"], "desc": i["desc"],
         "state": i["state"], "order": i.get("order", 0)}
        for iid, i in items.items()
    ], key=lambda x: (x["order"], x["id"]))


def _load_settings():
    global BIT_RATE, RES_DIVISOR, items
    try:
        with open(SETTINGS_FILE) as f:
            s = json.load(f)
        if "bitrate"     in s: BIT_RATE    = s["bitrate"]
        if "res_divisor" in s: RES_DIVISOR = int(s["res_divisor"])
        if "items"       in s: items        = s["items"]
        res = {1: "full", 2: "half", 4: "quarter"}.get(RES_DIVISOR, "full")
        print(f"[*] loaded settings: bitrate={BIT_RATE} res={res} "
              f"{len(items)} item(s)", flush=True)
        return
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    print(f"[*] initialising settings: bitrate={BIT_RATE}", flush=True)
    _save_settings()

def _save_settings():
    try:
        with open(SETTINGS_FILE, "w") as f:
            json.dump({"bitrate": BIT_RATE, "res_divisor": RES_DIVISOR,
                       "items": items}, f)
    except OSError as e:
        print(f"[!] couldn't save settings: {e}", flush=True)

_load_settings()


_reload_until = 0.0  # event-loop time; new connections get a reload signal before this


async def _broadcast_reload():
    msg = json.dumps({"reload": True})
    for ws in list(clients):
        try:
            await ws.send_str(msg)
        except Exception:
            pass


async def _broadcast_item_states():
    """Lightweight push: current state for every item."""
    msg = json.dumps({"item_states": {iid: i["state"] for iid, i in items.items()}})
    for ws in list(clients):
        try:
            await ws.send_str(msg)
        except Exception:
            pass


async def _broadcast_item_list():
    """Full metadata push on structural changes (register/deregister)."""
    msg = json.dumps({"item_list": _item_list()})
    for ws in list(clients):
        try:
            await ws.send_str(msg)
        except Exception:
            pass



def _screenrecord_args():
    """Build the screenrecord argument list (runs on the phone via adb shell)."""
    bitrate = _parse_bps(BIT_RATE)
    # Resolution: explicit env override → half-res → native (no --size flag)
    if SCREEN_W != "0" and SCREEN_H != "0":
        size = f"--size={SCREEN_W}x{SCREEN_H}"
    elif RES_DIVISOR > 1 and NATIVE_W and NATIVE_H:
        # Round to nearest even number (H.264 requirement)
        w = (NATIVE_W // RES_DIVISOR) & ~1
        h = (NATIVE_H // RES_DIVISOR) & ~1
        size = f"--size={w}x{h}"
    else:
        size = ""
    # --time-limit=0: Android's default is 180s. Without this, screenrecord
    # exits cleanly every 3 minutes and the broadcaster restarts it — a
    # brief freeze/black flash that looks like bad quality.
    return " ".join(filter(None, [
        "screenrecord",
        "--output-format=h264",
        "--time-limit=0",
        f"--bit-rate={bitrate}",
        size,
        "-",
    ]))


# settings brightness 0 only reaches the panel's minimum "on" level (4/4095,
# about 2 nits on this Pixel), so the screen still looks lit. Writing 0 to the
# backlight node powers the panel off while the display state stays ON, which
# is what screenrecord needs — KEYCODE_SLEEP drops the layer stack and
# screenrecord exits with UNASSIGNED_LAYER_STACK. The loop re-zeros the
# backlight if DisplayPowerController bumps it back up.
_BACKLIGHT = "/sys/class/backlight/panel0-backlight/brightness"
_GUARDIAN_APPLY = (
    "locksettings set-disabled true; "
    "svc power stayon usb; "
    "settings put system screen_brightness_mode 0; "
    "settings put system screen_brightness 0; "
    # The shell user cannot stat this sysfs node (Permission denied), so don't
    # gate the loop on [ -e ]. The redirect failure is harmless if the node is absent.
    f"su -c 'while true; do echo 0 > {_BACKLIGHT} 2>/dev/null; sleep 2; done' >/dev/null 2>&1 & "
    "echo $! > /data/local/tmp/backlight-off.pid"
)
_GUARDIAN_RESTORE = (
    "if [ -f /data/local/tmp/backlight-off.pid ]; then "
    "kill $(cat /data/local/tmp/backlight-off.pid) 2>/dev/null; "
    "rm -f /data/local/tmp/backlight-off.pid; "
    "fi; "
    "locksettings set-disabled false; "
    "svc power stayon false; "
    "settings put system screen_brightness_mode 1; "
    "settings put system screen_brightness 128"
)


async def _phone_state_log():
    """Log phone display state every 5 minutes for diagnostics."""
    while True:
        await asyncio.sleep(300)
        try:
            p = await asyncio.create_subprocess_exec(
                "adb", "shell",
                "echo brightness=$(settings get system screen_brightness)"
                "; echo stayon=$(settings get global stay_on_while_plugged_in)"
                "; echo screen=$(dumpsys display 2>/dev/null | grep -m1 'mScreenState')"
                "; echo wakefulness=$(dumpsys power 2>/dev/null | grep -m1 'mWakefulness')"
                "; echo interactive=$(dumpsys power 2>/dev/null | grep -m1 'mInteractive')",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(p.communicate(), timeout=10)
            info = out.decode(errors="replace").strip().replace("\n", " | ")
            print(f"[~] phone state: clients={len(clients)} stream={'up' if stream_proc else 'down'} | {info}", flush=True)
        except Exception as e:
            print(f"[~] phone state poll failed: {e}", flush=True)


async def brightness_guardian():
    """Long-lived adb shell that applies phone display settings while connected
    and restores them automatically on USB disconnect or container stop."""
    while True:
        try:
            proc = await asyncio.create_subprocess_exec(
                "adb", "shell",
                f"trap '{_GUARDIAN_RESTORE}' EXIT HUP TERM INT; {_GUARDIAN_APPLY}; cat",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
            print("[*] phone settings guardian disconnected, restarting...", flush=True)
        except Exception as e:
            print(f"[!] phone settings guardian: {e}", flush=True)
        await asyncio.sleep(3)


def _extract_headers(chunk: bytes) -> bytes:
    """Return SPS+PPS NAL units from chunk, or b'' if none found.
    Scans for 00 00 00 01 67 (SPS) and collects until a non-SPS/PPS NAL."""
    out = bytearray()
    i = 0
    n = len(chunk)
    while i < n - 4:
        if chunk[i:i+4] == b'\x00\x00\x00\x01':
            nal_type = chunk[i+4] & 0x1f
            if nal_type in (7, 8):  # SPS=7, PPS=8
                # Find next start code
                j = i + 4
                while j < n - 3:
                    if chunk[j:j+4] == b'\x00\x00\x00\x01':
                        break
                    j += 1
                out += chunk[i:j]
                i = j
                continue
            elif out:
                break  # stop after SPS/PPS section ends
        i += 1
    return bytes(out)


def _count_access_units(raw: bytes) -> int:
    """Count NAL units of type 1 (non-IDR slice) or 5 (IDR slice) — i.e. actual
    encoded frames. The raw screenrecord elementary stream carries no PTS, so
    ffmpeg has to guess a framerate when remuxing; guessing wrong makes the
    saved clip play back at the wrong speed. Counting real frames against our
    own wall-clock buffer timestamps lets us tell ffmpeg the true framerate."""
    count = 0
    start = 0
    while True:
        i = raw.find(b'\x00\x00\x00\x01', start)
        if i < 0 or i + 4 >= len(raw):
            break
        if (raw[i + 4] & 0x1f) in (1, 5):
            count += 1
        start = i + 4
    return count


def _render_clip_mp4(buf, idr_i: int, end_i: int, headers: bytes,
                     crf: str) -> tuple[bytes, bytes, float, int]:
    """CPU-heavy clip build — must not run on the asyncio event loop.

    Joining tens of MB of H.264, scanning for access units, and libx264
    re-encode used to run inline in ``clip_handler``, which starved the
    broadcaster's WebSocket fan-out and made the live stream freeze for the
    duration of a round-end clip pull.
    """
    try:
        os.nice(10)
    except OSError:
        pass
    raw = headers + b"".join(c for _, c, _ in buf[idr_i:end_i])
    real_duration = buf[end_i - 1][0] - buf[idr_i][0]
    frame_count = _count_access_units(raw)
    fps = frame_count / real_duration if real_duration > 0 and frame_count > 0 else 30.0
    proc = subprocess.run(
        [
            "ffmpeg", "-loglevel", "error",
            "-r", f"{fps:.3f}", "-f", "h264", "-i", "pipe:0",
            # Re-encode: live buffer is BIT_RATE (often 8M); clips don't need that.
            # Cap threads so libx264 doesn't peg every core away from adb reads.
            "-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
            "-threads", "2",
            "-pix_fmt", "yuv420p", "-movflags", "frag_keyframe+empty_moov",
            "-f", "mp4", "pipe:1",
        ],
        input=raw,
        capture_output=True,
        timeout=60,
    )
    return proc.stdout, proc.stderr, real_duration, proc.returncode


def _find_freeze_cutoff(buf, start_i: int, tail_pad: float = 1.0) -> int:
    """Return the buffer index to stop the clip at, trimming trailing dead
    time (e.g. the static post-round stats/retry screen). A frozen screen
    encodes to near-nothing since there's nothing for H.264 to predict
    against, so per-chunk byte size in a trailing ~1s window is a cheap
    proxy for "is anything actually moving" — no decoding needed. Finds the
    last point where that rate was still near the observed peak (i.e. real
    motion), then cuts `tail_pad` seconds after it. Falls back to the full
    buffer if no freeze is detected (rate never drops)."""
    n = len(buf) - start_i
    if n <= 1:
        return len(buf)
    times = [buf[i][0] for i in range(start_i, len(buf))]
    sizes = [len(buf[i][1]) for i in range(start_i, len(buf))]

    rates = [0] * n
    j = 0
    window_bytes = 0
    for i in range(n):
        window_bytes += sizes[i]
        while times[i] - times[j] > 1.0:
            window_bytes -= sizes[j]
            j += 1
        rates[i] = window_bytes

    peak = max(rates)
    if peak <= 0:
        return len(buf)
    threshold = peak * 0.2
    last_motion_i = next((i for i in range(n - 1, -1, -1) if rates[i] >= threshold), n - 1)

    cutoff_ts = times[last_motion_i] + tail_pad
    return next((start_i + i for i in range(n) if times[i] >= cutoff_ts), len(buf))


def _chunk_has_idr(chunk: bytes) -> bool:
    """True if chunk contains the start of an IDR (keyframe) NAL unit (type 5).
    Used to find safe cut points for serving a clip — decoding must start at
    an IDR or the first frames come out corrupt/undecodable."""
    i = 0
    n = len(chunk)
    while i < n - 4:
        if chunk[i:i+4] == b'\x00\x00\x00\x01' and (chunk[i+4] & 0x1f) == 5:
            return True
        i += 1
    return False


async def broadcaster():
    """Fan out H.264 to all WebSocket clients. One screenrecord per session."""
    global stream_proc, stream_gen, _cached_headers
    while True:
        try:
            while not clients:
                await asyncio.sleep(0.2)

            my_gen = stream_gen
            # `exec` replaces the shell so screenrecord IS the process that
            # gets SIGHUP when the adb shell connection drops — no zombies.
            shell_cmd = f"exec {_screenrecord_args()}"
            print(f"[*] starting gen={my_gen}", flush=True)

            stream_proc = await asyncio.create_subprocess_exec(
                "adb", "shell", shell_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            # Nudge the H.264 encoder to emit an initial IDR frame even when
            # the screen is fully static. KEYCODE_WAKEUP is a no-op on an
            # already-on display but causes the display pipeline to flush.
            async def _nudge():
                await asyncio.sleep(0.3)
                await _adb_input("input keyevent 224")
            asyncio.create_task(_nudge())

            try:
                while True:
                    try:
                        chunk = await asyncio.wait_for(
                            stream_proc.stdout.read(65536), timeout=10.0
                        )
                    except asyncio.TimeoutError:
                        print("[!] screenrecord stalled — restarting", flush=True)
                        break
                    if not chunk:
                        break
                    if stream_gen != my_gen:
                        break
                    # Cache SPS+PPS for clients that join mid-stream.
                    hdrs = _extract_headers(chunk)
                    if hdrs:
                        _cached_headers = hdrs
                    if CLIP_BUFFER:
                        now_ts = time.monotonic()
                        _clip_buffer.append((now_ts, chunk, _chunk_has_idr(chunk)))
                        cutoff = now_ts - CLIP_BUFFER_SECONDS
                        while _clip_buffer and _clip_buffer[0][0] < cutoff:
                            _clip_buffer.popleft()
                    dead = set()
                    for ws in list(clients):
                        try:
                            await asyncio.wait_for(ws.send_bytes(chunk), timeout=2.0)
                        except Exception:
                            dead.add(ws)
                    clients.difference_update(dead)
            finally:
                try:
                    stream_proc.terminate()   # SIGTERM → adbd gets a clean close signal
                except ProcessLookupError:
                    pass
                await asyncio.sleep(0.8)      # let phone-side SIGHUP propagate and screenrecord exit
                try:
                    stream_proc.kill()        # SIGKILL in case SIGTERM wasn't enough
                except ProcessLookupError:
                    pass
                try:
                    err = await asyncio.wait_for(stream_proc.stderr.read(), timeout=2.0)
                    if err:
                        print(f"[screenrecord] {err.decode(errors='replace').strip()}", flush=True)
                except asyncio.TimeoutError:
                    pass
                rc = await stream_proc.wait()
                print(f"[*] screenrecord exited rc={rc} gen={my_gen}", flush=True)
                stream_proc = None

            if clients and stream_gen == my_gen:
                await asyncio.sleep(0.5)

        except Exception as e:
            print(f"[!] broadcaster: {e}", flush=True)
            await asyncio.sleep(2)


async def clip_handler(request):
    """Serve the last `seconds` of buffered H.264 as an mp4 starting at the
    nearest keyframe.

    Heavy work (buffer join, NAL scan, libx264) runs in a worker thread so the
    live WebSocket broadcaster keeps draining screenrecord without pausing.
    """
    if not CLIP_BUFFER:
        return web.Response(status=404, text="clip buffer disabled (CLIP_BUFFER=false)")
    try:
        seconds = float(request.rel_url.query.get("seconds", "30"))
    except ValueError:
        return web.Response(status=400, text="invalid seconds")
    seconds = max(1.0, min(seconds, CLIP_BUFFER_SECONDS))

    buf = list(_clip_buffer)  # snapshot; broadcaster keeps appending concurrently
    if not buf:
        return web.Response(status=503, text="buffer empty (no stream yet)")

    now_ts = buf[-1][0]
    cutoff = now_ts - seconds
    start_i = next((i for i, (ts, _, _) in enumerate(buf) if ts >= cutoff), 0)
    # Prefer the first keyframe at/after the requested window; if the GOP is
    # longer than the window, fall back to the nearest keyframe before it
    # (clip ends up a bit longer than requested rather than failing).
    idr_i = next((i for i in range(start_i, len(buf)) if buf[i][2]), None)
    if idr_i is None:
        idr_i = next((i for i in range(start_i, -1, -1) if buf[i][2]), None)
    if idr_i is None:
        return web.Response(status=503, text="no keyframe in buffer yet")

    # Trim trailing dead time (e.g. the static post-round stats/retry screen)
    # rather than always serving all the way up to "now" — the request may
    # land well after the screen went static.
    end_i = _find_freeze_cutoff(buf, idr_i)
    headers = _cached_headers

    try:
        mp4_bytes, err, real_duration, rc = await asyncio.to_thread(
            _render_clip_mp4, buf, idr_i, end_i, headers, CLIP_ENCODE_CRF,
        )
    except subprocess.TimeoutExpired:
        return web.Response(status=500, text="remux timed out")
    except Exception as e:
        return web.Response(status=500, text=f"remux failed: {e}")
    if rc != 0 or not mp4_bytes:
        print(f"[!] clip remux failed rc={rc}: "
              f"{err.decode(errors='replace')[:300]}", flush=True)
        return web.Response(status=500, text="remux failed")

    print(f"[*] clip served: {len(mp4_bytes)/1e6:.1f} MB "
          f"(~{seconds:.0f}s requested, {real_duration:.1f}s after freeze trim)", flush=True)
    return web.Response(body=mp4_bytes, content_type="video/mp4")


async def reload_handler(request):
    """Tell all connected browser sessions to reload the page."""
    await _broadcast_reload()
    print("[*] reload broadcast sent", flush=True)
    return web.Response(status=204)


async def ws_handler(request):
    global stream_gen, _last_nonpassive_left
    # ?passive=1: join without triggering a stream restart or IDR nudge.
    # Used by the automator so it doesn't disrupt other connected clients.
    passive = request.rel_url.query.get("passive", "0") not in ("0", "false", "")
    ws = web.WebSocketResponse(heartbeat=10.0)
    await ws.prepare(request)
    # Restart decisions ignore passive clients; only non-passive viewers count.
    non_passive = clients - passive_clients
    was_empty = not non_passive
    now = asyncio.get_event_loop().time()
    recent_return = (
        _last_nonpassive_left is not None
        and (now - _last_nonpassive_left) < VIEWER_REJOIN_SECS
    )
    clients.add(ws)
    if passive:
        passive_clients.add(ws)
    # A mid-stream joiner needs SPS/PPS before it can decode. Inject the
    # cached headers when the stream is staying up. If the cache is empty,
    # restart screenrecord instead of leaving the viewer on a black frame.
    # A restart must not be handed the previous stream's headers.
    #
    # A solo browser counts as was_empty (the automator is passive), so a
    # tab switch used to bump stream_gen and restart screenrecord every
    # time. Within VIEWER_REJOIN_SECS, rejoin the live encoder instead.
    restarting = False
    if not passive:
        stream_down = stream_proc is None or not _cached_headers
        if stream_down or (was_empty and not recent_return):
            stream_gen += 1
            restarting = True
    injected = False
    if not restarting and _cached_headers:
        try:
            await ws.send_bytes(_cached_headers)
            injected = True
        except Exception:
            pass
    if not passive and not restarting:
        _queue_input("input keyevent 224")
    print(f"[*] client connected passive={passive} restarting={restarting} "
          f"headers={injected} ({len(clients)} total, gen={stream_gen})", flush=True)
    # During the startup reload window, tell this client to reload so it picks
    # up any code changes deployed with the container.
    if asyncio.get_event_loop().time() < _reload_until:
        try:
            await ws.send_str(json.dumps({"reload": True}))
        except Exception:
            pass
    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                await _handle_ws_input(msg.data)
    finally:
        clients.discard(ws)
        passive_clients.discard(ws)
        if not passive:
            _last_nonpassive_left = asyncio.get_event_loop().time()
        print(f"[*] client disconnected ({len(clients)} remaining)", flush=True)
    return ws


# ---------------------------------------------------------------------------
# Input handlers
# ---------------------------------------------------------------------------

def _native_size() -> tuple[int, int]:
    """Phone display pixels. Prefer the size detected at startup."""
    w = NATIVE_W or (int(SCREEN_W) if SCREEN_W != "0" else 1080)
    h = NATIVE_H or (int(SCREEN_H) if SCREEN_H != "0" else 2400)
    return w, h


def _stream_size() -> tuple[int, int]:
    """Pixels of the H.264 frame the browser is looking at."""
    if SCREEN_W != "0" and SCREEN_H != "0":
        return int(SCREEN_W), int(SCREEN_H)
    if RES_DIVISOR > 1 and NATIVE_W and NATIVE_H:
        return (NATIVE_W // RES_DIVISOR) & ~1, (NATIVE_H // RES_DIVISOR) & ~1
    return _native_size()


def _clamp_native(x: int, y: int) -> tuple[int, int]:
    nw, nh = _native_size()
    return max(0, min(int(x), nw)), max(0, min(int(y), nh))


def _scale_stream_point(x: int, y: int) -> tuple[int, int]:
    """Map a canvas/stream pixel to native display pixels."""
    sw, sh = _stream_size()
    nw, nh = _native_size()
    if sw <= 0 or sh <= 0:
        return _clamp_native(x, y)
    return _clamp_native(round(x * nw / sw), round(y * nh / sh))


def _point_from_query(q, x_key: str, y_key: str, dx: int, dy: int) -> tuple[int, int]:
    """HTTP coords are native unless space=stream (browser fallbacks)."""
    x = int(q.get(x_key, dx))
    y = int(q.get(y_key, dy))
    if q.get("space") == "stream":
        return _scale_stream_point(x, y)
    return _clamp_native(x, y)


# One worker runs every `adb shell input ...`. Each invocation is its own
# process, so overlapping gestures would otherwise race. Trailing MOVE
# events collapse to the latest position while one command is in flight.
_input_cmds: deque[str] = deque()
_input_ready: asyncio.Event | None = None


def _queue_input(cmd: str) -> None:
    if (cmd.startswith("input motionevent MOVE ")
            and _input_cmds
            and _input_cmds[-1].startswith("input motionevent MOVE ")):
        _input_cmds[-1] = cmd
    else:
        _input_cmds.append(cmd)
    if _input_ready is not None:
        _input_ready.set()


async def _input_worker():
    global _input_ready
    _input_ready = asyncio.Event()
    while True:
        if not _input_cmds:
            _input_ready.clear()
            if not _input_cmds:
                await _input_ready.wait()
            continue
        cmd = _input_cmds.popleft()
        print(f"[input] {cmd}", flush=True)
        await _adb_input(cmd)


async def _adb_input(cmd: str):
    """Fire an adb shell input command, discarding output. Times out in 3s."""
    proc = await asyncio.create_subprocess_exec(
        "adb", "shell", cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()


def _swipe_command(x: int, y: int, amount: int, direction: str, dur: int) -> str:
    _, nh = _native_size()
    amount = max(100, min(int(amount), 1600))
    if direction == "up":
        x1, y1, x2, y2 = x, y, x, max(0, y - amount)
    else:
        x1, y1, x2, y2 = x, y, x, min(nh, y + amount)
    return f"input swipe {x1} {y1} {x2} {y2} {dur}"


_MOTION = {"down": "DOWN", "move": "MOVE", "up": "UP", "cancel": "CANCEL"}


async def _handle_ws_input(raw: str) -> None:
    """Browser pointer and wheel events. Coordinates are stream pixels."""
    try:
        m = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(m, dict):
        return
    kind = m.get("input")
    space = m.get("space")
    if kind == "wheel":
        try:
            x, y = int(m.get("x", 0)), int(m.get("y", 0))
            amount = int(m.get("amount", 400))
        except (TypeError, ValueError):
            return
        if space == "stream":
            x, y = _scale_stream_point(x, y)
        else:
            x, y = _clamp_native(x, y)
        # `amount` is a swipe length in native pixels, not a stream coordinate.
        _queue_input(_swipe_command(x, y, amount, str(m.get("dir", "up")), 80))
        return
    action = _MOTION.get(kind)
    if action is None:
        return
    try:
        x, y = int(m.get("x", 0)), int(m.get("y", 0))
    except (TypeError, ValueError):
        return
    if space == "stream":
        x, y = _scale_stream_point(x, y)
    else:
        x, y = _clamp_native(x, y)
    _queue_input(f"input motionevent {action} {x} {y}")


@web.middleware
async def _token_middleware(request, handler):
    """Cookie or X-Droidctrl-Token header. No-op when DROIDCTRL_TOKEN is unset.
    Query strings are ignored so a token cannot leak into URLs or logs."""
    if not DROIDCTRL_TOKEN:
        return await handler(request)
    got = request.headers.get("X-Droidctrl-Token", "") or request.cookies.get("droidctrl_token", "")
    if len(got) != len(DROIDCTRL_TOKEN) or not hmac.compare_digest(got, DROIDCTRL_TOKEN):
        return web.Response(status=401, text="unauthorized")
    return await handler(request)


async def bitrate_handler(request):
    global BIT_RATE, stream_gen
    val = request.rel_url.query.get("value", "").strip()
    try:
        bps = _parse_bps(val)
        if bps <= 0:
            raise ValueError
    except (ValueError, ZeroDivisionError):
        return web.Response(status=400)
    BIT_RATE = str(bps)
    stream_gen += 1
    print(f"[*] bitrate → {bps:,} bps", flush=True)
    _save_settings()
    msg = json.dumps({"settings": {"bitrate": BIT_RATE, "res_divisor": RES_DIVISOR,
                                   "native_w": NATIVE_W, "native_h": NATIVE_H}})
    for ws in list(clients):
        try: await ws.send_str(msg)
        except Exception: pass
    return web.Response(status=204)


_RES_NAMES = {"full": 1, "half": 2, "quarter": 4}

async def resolution_handler(request):
    global RES_DIVISOR, stream_gen
    val = request.rel_url.query.get("value", "").lower()
    if val not in _RES_NAMES:
        return web.Response(status=400)
    RES_DIVISOR = _RES_NAMES[val]
    stream_gen += 1
    print(f"[*] resolution → {val}", flush=True)
    _save_settings()
    msg = json.dumps({"settings": {"bitrate": BIT_RATE, "res_divisor": RES_DIVISOR,
                                   "native_w": NATIVE_W, "native_h": NATIVE_H}})
    for ws in list(clients):
        try: await ws.send_str(msg)
        except Exception: pass
    return web.Response(status=204)


async def tap_handler(request):
    x, y = _point_from_query(request.rel_url.query, "x", "y", 0, 0)
    _queue_input(f"input tap {x} {y}")
    return web.Response(status=204)


async def swipe_handler(request):
    q = request.rel_url.query
    nw, nh = _native_size()
    cx, cy = _point_from_query(q, "x", "y", nw // 2, nh // 2)
    try:
        amt = int(q.get("amount", 400))
    except ValueError:
        amt = 400
    try:
        dur = int(q.get("duration", "80"))
    except ValueError:
        dur = 80
    _queue_input(_swipe_command(cx, cy, amt, q.get("dir", "up"), dur))
    return web.Response(status=204)


async def item_register(request):
    """Register or update an item. type is 'button', 'toggle', or 'numeric'."""
    q = request.rel_url.query
    iid = q.get("id", "").strip()
    itype = q.get("type", "toggle").lower()
    if not iid or itype not in ("button", "toggle", "numeric"):
        return web.Response(status=400)
    try:
        order = int(q.get("order", items[iid].get("order", 0) if iid in items else 0))
    except ValueError:
        order = 0
    preserve = q.get("preserve_state", "false").lower() in ("true", "1")
    desc = q.get("desc", iid)
    raw = q.get("state", "0" if itype == "numeric" else "false")
    existing = items[iid]["state"] if (preserve and iid in items) else None
    if itype == "numeric":
        try:
            state = existing if existing is not None else float(raw)
        except ValueError:
            state = 0.0
    else:
        state = existing if existing is not None else raw.lower() in ("true", "1")
    items[iid] = {"type": itype, "desc": desc, "state": state, "order": order}
    print(f"[*] item registered: {iid} type={itype}", flush=True)
    _save_settings()
    await _broadcast_item_list()
    return web.Response(status=204)


async def item_set(request):
    """Set an item's state. For numeric, state is a float; for toggle/button, bool."""
    q = request.rel_url.query
    iid = q.get("id", "").strip()
    if iid not in items:
        return web.Response(status=404)
    item = items[iid]
    raw = q.get("state", "")
    if item["type"] == "numeric":
        try:
            item["state"] = float(raw)
        except ValueError:
            return web.Response(status=400)
    else:
        item["state"] = raw.lower() in ("true", "1")
    if iid == "gnirehtet_enabled":
        asyncio.create_task(_gnirehtet_toggle(item["state"]))
    _save_settings()
    await _broadcast_item_states()
    return web.Response(status=204)


async def item_click(request):
    """Browser clicked an item — toggle flips, button sets true."""
    iid = request.rel_url.query.get("id", "").strip()
    if iid not in items:
        return web.Response(status=404)
    item = items[iid]
    if item["type"] == "toggle":
        item["state"] = not item["state"]
    elif item["type"] == "button":
        item["state"] = True
    if iid == "gnirehtet_enabled":
        asyncio.create_task(_gnirehtet_toggle(item["state"]))
    print(f"[*] item clicked: {iid} → {item['state']}", flush=True)
    _save_settings()
    await _broadcast_item_states()
    return web.json_response({"id": iid, "state": item["state"]})


async def item_deregister(request):
    iid = request.rel_url.query.get("id", "").strip()
    if iid not in items:
        return web.Response(status=404)
    del items[iid]
    print(f"[*] item deregistered: {iid}", flush=True)
    _save_settings()
    await _broadcast_item_list()
    return web.Response(status=204)


async def _gnirehtet_toggle(enable: bool):
    """Stop/start the phone-side gnirehtet VPN client without tearing down
    the relay server this container already has running (see start.sh's
    gnirehtet_monitor, which uses the same stop-then-start pattern to
    recover a wedged tunnel)."""
    cmd = "start" if enable else "stop"
    try:
        proc = await asyncio.create_subprocess_shell(
            f"cd /usr/local/bin && gnirehtet {cmd}",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=10)
        print(f"[*] gnirehtet {cmd} — phone network {'enabled' if enable else 'disabled'}", flush=True)
    except Exception as e:
        print(f"[!] gnirehtet {cmd} failed: {e}", flush=True)


async def item_heartbeat(request):
    """Automator check-in — resets the decay timer. Called once per poll
    cycle (~1s) by automator's _poll_items(); does not update item state."""
    global _last_item_heartbeat
    _last_item_heartbeat = time.monotonic()
    return web.Response(status=204)


async def item_decay_guardian():
    """Clears externally-registered items if no automator heartbeat arrives
    for ITEM_DECAY_SECS — a dead/disconnected automator shouldn't leave
    stale buttons/toggles behind indefinitely. Items droidctrl registers
    for itself (_NATIVE_ITEM_IDS) don't depend on automator and are left
    alone."""
    global _last_item_heartbeat
    while True:
        await asyncio.sleep(1)
        stale = [iid for iid in items if iid not in _NATIVE_ITEM_IDS]
        if (_last_item_heartbeat is not None
                and time.monotonic() - _last_item_heartbeat > ITEM_DECAY_SECS
                and stale):
            print(f"[!] no automator heartbeat for {ITEM_DECAY_SECS}s — clearing "
                  f"{len(stale)} item(s)", flush=True)
            for iid in stale:
                del items[iid]
            _last_item_heartbeat = None
            _save_settings()
            await _broadcast_item_list()


async def item_states(request):
    return web.json_response({iid: i["state"] for iid, i in items.items()})


async def item_list(request):
    return web.json_response(_item_list())


async def keyevent_handler(request):
    code = request.rel_url.query.get('code', '').strip()
    if code.isdigit():
        _queue_input(f"input keyevent {code}")
    return web.Response(status=204)


async def key_handler(request):
    text = request.rel_url.query.get('text', '')
    if text:
        # shlex.quote wraps in single quotes so Android shell treats it as a literal
        _queue_input(f"input text {shlex.quote(text)}")
    return web.Response(status=204)


async def drag_handler(request):
    """Straight-line fallback. Live drags use WebSocket motionevent instead.
    Duration is the caller's; real drags are not clamped."""
    q = request.rel_url.query
    nw, nh = _native_size()
    x1, y1 = _point_from_query(q, "x1", "y1", nw // 2, nh // 2)
    x2, y2 = _point_from_query(q, "x2", "y2", x1, y1)
    try:
        dur = max(1, int(q.get("duration", "100")))
    except ValueError:
        dur = 100
    _queue_input(f"input swipe {x1} {y1} {x2} {y2} {dur}")
    return web.Response(status=204)


# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

async def index(request):
    return web.FileResponse("/webcodecs/index.html",
                            headers={"Cache-Control": "no-store"})


async def on_startup(app):
    global _reload_until, NATIVE_W, NATIVE_H
    _reload_until = asyncio.get_event_loop().time() + 30
    # Detect native phone resolution for half-res support.
    try:
        p = await asyncio.create_subprocess_exec(
            "adb", "shell", "wm", "size",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), timeout=5)
        m = re.search(r"(\d+)x(\d+)", out.decode())
        if m:
            NATIVE_W, NATIVE_H = int(m.group(1)), int(m.group(2))
            print(f"[*] native resolution: {NATIVE_W}x{NATIVE_H}", flush=True)
    except Exception:
        pass
    print(f"[*] clip buffer: {'on, ' + str(CLIP_BUFFER_SECONDS) + 's' if CLIP_BUFFER else 'off'}", flush=True)
    if GNIREHTET_AVAILABLE and "gnirehtet_enabled" not in items:
        items["gnirehtet_enabled"] = {"type": "toggle", "desc": "Phone network (gnirehtet)",
                                       "state": True, "order": 5}
        _save_settings()
    _bg_tasks = set()
    for coro in (brightness_guardian(), _phone_state_log(), broadcaster(),
                 item_decay_guardian(), _input_worker()):
        t = asyncio.create_task(coro)
        _bg_tasks.add(t)
        t.add_done_callback(_bg_tasks.discard)


async def main():
    app = web.Application(middlewares=[_token_middleware])
    app.on_startup.append(on_startup)
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/clip", clip_handler)
    app.router.add_get("/reload",   reload_handler)
    app.router.add_get("/settings", lambda r: web.json_response({
        "bitrate": BIT_RATE, "res_divisor": RES_DIVISOR,
        "native_w": NATIVE_W, "native_h": NATIVE_H,
    }))
    app.router.add_get("/resolution", resolution_handler)
    app.router.add_get("/item/register",   item_register)
    app.router.add_get("/item/set",        item_set)
    app.router.add_get("/item/click",      item_click)
    app.router.add_get("/item/deregister", item_deregister)
    app.router.add_get("/item/heartbeat",  item_heartbeat)
    app.router.add_get("/item/states",     item_states)
    app.router.add_get("/item/list",       item_list)
    app.router.add_get("/keyevent", keyevent_handler)
    app.router.add_get("/key", key_handler)
    app.router.add_get("/bitrate", bitrate_handler)
    app.router.add_get("/tap", tap_handler)
    app.router.add_get("/swipe", swipe_handler)   # reached via Caddy :6081 route
    app.router.add_get("/drag", drag_handler)
    app.router.add_static("/", "/webcodecs")

    runner = web.AppRunner(app)
    await runner.setup()
    for port in (6080, 6081):
        await web.TCPSite(runner, "0.0.0.0", port).start()
        print(f"[*] listening on :{port}", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
