#!/usr/bin/env python3
# =============================================================================
# sled_daemon.py — SLED Santa Mailbox daemon (FPP plugin edition)
#
# Architecture: this daemon handles only what FPP cannot do natively:
#   • LD2410 radar serial I/O and car-detection state machine
#   • GPIO letter / donation sensors
#   • MQTT (Home Assistant discovery)
#   • SQLite event/counter persistence
#
# Video playback is delegated entirely to FPP via its local REST API.
# The daemon tells FPP which playlist to start; FPP owns the screen.
# =============================================================================

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
import threading
from collections import deque
import datetime as dt
import urllib.request
import urllib.parse
from typing import Any, Dict, List, Optional

# ── Ensure our scripts/ dir and vendor dir are importable ─────────────────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_VENDOR_DIR  = os.path.join(_SCRIPT_DIR, "vendor")
sys.path.insert(0, _SCRIPT_DIR)
if os.path.isdir(_VENDOR_DIR):
    sys.path.insert(0, _VENDOR_DIR)

from ha import HAMqtt
from sensors import MockInputs, GPIOInputs
from sled_db import SledDB

# Optional DHT11 support
try:
    import adafruit_dht
    import board as adafruit_board
    DHT_AVAILABLE = True
except ImportError:
    DHT_AVAILABLE = False

# ── Paths ──────────────────────────────────────────────────────────────────────
CONFIG_FILE    = "/home/fpp/media/config/sled.json"
# LOGDIR is set by FPP for scripts/daemons it manages; fall back to the
# default media path when it isn't (e.g. run standalone for testing).
_LOGDIR        = os.environ.get("LOGDIR", "/home/fpp/media/logs")
# Same file the install script logs to -- one FPP-conformant log per plugin.
LOG_FILE       = os.path.join(_LOGDIR, "plugin-fpp-sled-mailbox.log")
_STATE_DIR     = "/home/fpp/media/plugins/fpp-sled-mailbox/state"
CMD_QUEUE_FILE = os.path.join(_STATE_DIR, "sled_trigger.cmd")
PID_FILE       = os.path.join(_STATE_DIR, "sled_daemon.pid")
# Live GPIO sensor states for the dashboard diagnostic (written ~2 Hz).
GPIO_STATE_FILE = os.path.join(_STATE_DIR, "sled_gpio.json")

# ── Logging ────────────────────────────────────────────────────────────────────
# Ensure the log directory exists BEFORE opening the FileHandler.
# Without this the daemon dies silently if systemd starts it before
# /home/fpp/media/logs is created (the FileNotFoundError is never logged).
_LOG_DIR = os.path.dirname(LOG_FILE)
try:
    os.makedirs(_LOG_DIR, exist_ok=True)
    os.makedirs(_STATE_DIR, exist_ok=True)
except OSError:
    pass  # best effort; FileHandler fallback below handles the error case

_log_handlers: list = []
try:
    _log_handlers.append(logging.FileHandler(LOG_FILE))
except OSError:
    # Fall back to stderr so there is *some* output (visible in systemd journal)
    _log_handlers.append(logging.StreamHandler(sys.stderr))

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=_log_handlers,
)
log = logging.getLogger("sled")


# =============================================================================
# FPP Player — thin wrapper around FPP's local REST API
# =============================================================================

class FPPPlayer:
    """
    Controls FPP's built-in media player via the local REST API.
    All methods are silent on error — the daemon never dies because FPP is
    slow or restarting.
    """

    _API = "http://localhost"

    def _cmd(self, command: str, args: List[str] = None) -> Optional[str]:
        """GET an FPP command via /api/command/{cmd}/{arg1}/{arg2}/...
        FPP 10.x uses GET with path-based arguments (POST returns 500)."""
        try:
            parts = [urllib.parse.quote(str(command), safe="")]
            for a in (args or []):
                parts.append(urllib.parse.quote(str(a), safe=""))
            url = f"{self._API}/api/command/" + "/".join(parts)
            with urllib.request.urlopen(url, timeout=3) as r:
                return r.read().decode()
        except Exception as exc:
            log.warning("[FPP] command %r failed: %s", command, exc)
            return None

    def _status(self) -> Optional[dict]:
        """GET FPP's current status."""
        try:
            with urllib.request.urlopen(f"{self._API}/api/fppd/status", timeout=3) as r:
                return json.loads(r.read())
        except Exception as exc:
            log.debug("[FPP] status check failed: %s", exc)
            return None

    def current_playlist(self) -> str:
        """Return the name of the currently-playing FPP playlist, or ''."""
        status = self._status()
        if not status:
            return ""
        return status.get("current_playlist", {}).get("playlist", "")

    def _schedule(self) -> Optional[dict]:
        """GET FPP's scheduler state (entries + resolved upcoming items)."""
        try:
            with urllib.request.urlopen(f"{self._API}/api/fppd/schedule", timeout=3) as r:
                return (json.loads(r.read()) or {}).get("schedule")
        except Exception as exc:
            log.debug("[FPP] schedule check failed: %s", exc)
            return None

    def _idle_schedule(self, name: str) -> tuple:
        """Where the idle playlist stands in FPP's schedule right now.

        Returns (state, repeat_arg):
          "unscheduled" — the scheduler is off, or no enabled entry plays this
                          playlist: the plugin owns idle and keeps it running.
          "active"      — a scheduled window for it covers now.  repeat_arg is
                          that item's repeat flag ("true"/"false").
          "inactive"    — it is scheduled, but not for now.
          "unknown"     — the schedule could not be read.

        Uses the scheduler's resolved "items" (absolute start/end epochs), so
        sunrise/sunset offsets, day masks and date ranges are FPP's own
        answer, not re-implemented here.  The item for a scheduled playlist
        that is already playing is included by FPP as well.
        """
        sched = self._schedule()
        if sched is None:
            return "unknown", None
        if not sched.get("enabled", 1):
            return "unscheduled", None
        if not any(e.get("enabled") and e.get("playlist") == name
                   for e in (sched.get("entries") or [])):
            return "unscheduled", None
        now = time.time()
        for item in (sched.get("items") or []):
            args = item.get("args") or []
            if item.get("command") != "Start Playlist" or not args or args[0] != name:
                continue
            try:
                start, end = float(item.get("startTime", 0)), float(item.get("endTime", 0))
            except (TypeError, ValueError):
                continue
            if start <= now < end:
                return "active", (args[1] if len(args) > 1 else None)
        return "inactive", None

    # After an event, how long FPP's own scheduler gets to resume a scheduled
    # idle playlist before the daemon decides what to do.
    _IDLE_RESUME_SETTLE_S = 3.0

    def start_playlist(self, name: str, repeat: bool = False) -> None:
        """Start a named FPP playlist (non-blocking).
        Pass repeat=True for the idle loop so it runs continuously.

        When repeat=True (the idle-resume path), skip the command if FPP has
        already resumed that same playlist on its own after an event video.
        FPP auto-resumes the idle playlist when the event playlist finishes, so
        an unconditional restart here produced a double transition:
            event video → idle → (SLED restart) → idle   (two black flashes).

        The guard only skips when status is "playing" AND current_playlist
        matches the requested name.  If current_playlist is empty — which FPP
        9.x does after ~5 s of playback — the match fails and we fall through
        to the restart, so idle still recovers on those versions.  This is why
        the check is intentionally strict rather than "skip whenever playing".

        If the idle playlist is in FPP's schedule, the schedule owns it and the
        daemon never starts it by hand (see _resume_scheduled_idle).
        """
        if not name:
            return
        if repeat:
            if self._is_playing(name):
                log.info("[FPP] idle playlist already playing: %s — "
                         "skipping restart", name)
                return
            if self._resume_scheduled_idle(name):
                return
        log.info("[FPP] start playlist: %s (repeat=%s)", name, repeat)
        self._cmd("Start Playlist", [name, "true" if repeat else "false"])

    def _is_playing(self, name: str) -> bool:
        status = self._status()
        if status and status.get("status_name") == "playing":
            current = status.get("current_playlist") or {}
            return current.get("playlist") == name
        return False

    def _resume_scheduled_idle(self, name: str) -> bool:
        """Resume idle the schedule's way.  Returns False when idle is not
        schedule-managed (or the schedule can't be read), leaving the caller
        to restart it unconditionally as before.

        Starting idle by hand made it a *manual* playlist.  FPP's scheduler
        only ends playlists it started itself, so a hand-started idle ran past
        the entry's end time all night, and one started after a daytime letter
        ran until something stopped it.  So for a scheduled idle:
          - inside its window, FPP resumes it itself once the event ends; give
            it a moment.  If it hasn't, Start Playlist on an idle player for
            the playlist the schedule wants is handed to the scheduler by
            fppd, so it stays scheduled and still stops at the end time.
          - outside its window, leave the player idle.
          - if anything else started meanwhile, leave it alone.
        """
        state, _ = self._idle_schedule(name)
        if state not in ("active", "inactive"):
            return False

        deadline = time.monotonic() + self._IDLE_RESUME_SETTLE_S
        while True:
            status = self._status()
            if status and status.get("status_name") != "idle":
                current = (status.get("current_playlist") or {}).get("playlist", "")
                if current == name:
                    log.info("[FPP] idle playlist resumed by FPP's scheduler: %s", name)
                else:
                    log.info("[FPP] player busy (%s %s) — not resuming idle %s",
                             status.get("status_name"), current or "?", name)
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)

        state, sched_repeat = self._idle_schedule(name)
        if state == "inactive":
            log.info("[FPP] idle playlist %s is outside its scheduled window — "
                     "leaving player idle", name)
            return True
        if state == "active":
            log.info("[FPP] start playlist: %s (inside its scheduled window; "
                     "FPP's scheduler takes it)", name)
            self._cmd("Start Playlist", [name, sched_repeat or "true"])
            return True
        return False

    def stop(self) -> None:
        """Stop FPP playback immediately."""
        log.info("[FPP] stop")
        self._cmd("Stop Now")

    # Name of the temporary single-item playlist the daemon writes for events
    _TEMP_PLAYLIST = "sled_event"
    _PLAYLIST_DIR  = "/home/fpp/media/playlists"

    def play_file(self, filename: str, timeout_s: int = 120, should_interrupt=None) -> None:
        """
        Play a single video file by writing a minimal FPP playlist JSON file
        and then calling Start Playlist (which we know works in all FPP versions).

        The temp playlist 'sled_event' is overwritten each time so no manual
        setup is required — just configure video filenames in the SLED UI.

        should_interrupt — optional zero-arg callable polled while the video
        plays.  When it returns True the video is stopped early and control
        returns to the caller.  Used so a higher-priority letter/donation event
        can preempt a lower-priority visitor greeting.  Letter and donation
        playback pass no callback and are therefore never interrupted.
        """
        if not filename:
            return

        playlist_path = os.path.join(self._PLAYLIST_DIR, f"{self._TEMP_PLAYLIST}.json")

        # Build a minimal FPP playlist with one media entry
        playlist_json = {
            "playlistInfo": {
                "name":      self._TEMP_PLAYLIST,
                "repeat":    0,
                "loopCount": 0,
                "desc":      "Auto-generated by SLED daemon — do not edit",
            },
            "leadIn":       [],
            "mainPlaylist": [
                {
                    "type":      "media",
                    "enabled":   1,
                    "playOnce":  0,
                    "mediaName": filename,
                    "videoOut":  "",
                }
            ],
            "leadOut": [],
        }

        try:
            os.makedirs(self._PLAYLIST_DIR, exist_ok=True)
            tmp = playlist_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(playlist_json, f, indent=2)
            os.replace(tmp, playlist_path)
            log.info("[FPP] wrote temp playlist %s → %s", self._TEMP_PLAYLIST, filename)
        except Exception as exc:
            log.error("[FPP] Failed to write temp playlist: %s", exc)
            return

        # Start the playlist
        self._cmd("Start Playlist", [self._TEMP_PLAYLIST, "false"])

        # Wait up to 3 s for FPP to begin playing
        t0 = time.time()
        while time.time() - t0 < 3.0 and not _shutdown.is_set():
            raw = self._status()
            if raw and raw.get("status_name") == "playing":
                break
            time.sleep(0.2)

        # Wait for the event video to finish.
        #
        # Two completion signals are watched:
        #   1. status_name == "idle"  — clean finish, nothing else queued.
        #   2. seconds_played resets to near zero after meaningful playback —
        #      FPP resumed the idle playlist (or any other playlist), meaning
        #      our event video is done.
        #
        # We do NOT rely on current_playlist.playlist — in FPP 9.x that field
        # drops to "" after ~5 s of media-level playback, giving a false signal.
        # seconds_played is stable and resets cleanly on every video transition.
        #
        # The peak > 5.0 guard prevents a false positive during the initial
        # buffering window before the video is actually rolling.
        deadline     = time.time() + timeout_s
        seconds_peak = 0.0
        while time.time() < deadline and not _shutdown.is_set():
            # Preempt for a higher-priority event (e.g. a letter arriving
            # during a visitor greeting) before polling FPP status.
            if should_interrupt is not None and should_interrupt():
                log.info("[FPP] play_file preempted by higher-priority event: %s", filename)
                self.stop()
                return
            raw   = self._status()
            sname = (raw or {}).get("status_name", "idle")
            secs  = float((raw or {}).get("seconds_played", 0))
            log.debug("[FPP] play_file status: %s  seconds_played: %.1f", sname, secs)

            if sname == "idle":
                log.info("[FPP] play_file finished (idle): %s", filename)
                return

            if sname == "playing":
                if secs > seconds_peak:
                    seconds_peak = secs
                # seconds_played reset → FPP started a new video (idle playlist
                # resumed after our event video ended)
                if seconds_peak > 5.0 and secs < 1.0:
                    log.info("[FPP] play_file finished (playlist resumed): %s", filename)
                    return

            time.sleep(0.5)

        log.warning("[FPP] play_file timeout for %r — stopping", filename)
        self.stop()

    def play_once(self, name: str, timeout_s: int = 120) -> None:
        """
        Start a playlist and block until it finishes (or timeout/shutdown).
        Polls FPP status every 0.5 s.  After the playlist ends (or on timeout)
        control returns to the caller, which decides whether to restart idle.

        FPP 9.x bug: current_playlist.playlist drops to "" after ~5 s of
        media-level playback, so current_playlist() is unreliable for detecting
        completion.  Use status_name == "idle" instead, matching play_file().
        """
        if not name:
            return
        self.start_playlist(name)

        # Wait up to 3 s for FPP to begin playing
        t0 = time.time()
        while time.time() - t0 < 3.0 and not _shutdown.is_set():
            raw = self._status()
            if raw and raw.get("status_name") == "playing":
                break
            time.sleep(0.2)

        # Wait for status to return to idle (playlist finished)
        deadline = time.time() + timeout_s
        while time.time() < deadline and not _shutdown.is_set():
            raw   = self._status()
            sname = (raw or {}).get("status_name", "idle")
            if sname == "idle":
                log.info("[FPP] play_once finished: %s", name)
                return
            time.sleep(0.5)

        # Timeout — stop gracefully so we don't get stuck
        if (self._status() or {}).get("status_name") == "playing":
            log.warning("[FPP] play_once timeout for %r — stopping", name)
            self.stop()


# =============================================================================
# Config helpers
# =============================================================================

def load_cfg() -> Dict[str, Any]:
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        log.warning("Config file not found (%s) — using defaults", CONFIG_FILE)
        return {}
    except json.JSONDecodeError as exc:
        log.error("Config file is invalid JSON (%s) — using defaults: %s", CONFIG_FILE, exc)
        return {}



# =============================================================================
# DHT11 background thread (optional)
# =============================================================================

def start_dht_thread(cfg: Dict[str, Any], ha: HAMqtt) -> None:
    dcfg = cfg.get("dht11", {})
    if not dcfg.get("enabled", False):
        return
    if not DHT_AVAILABLE:
        log.warning("[DHT11] adafruit_dht not installed — DHT11 disabled")
        return

    pin_num  = int(dcfg.get("pin", 4))
    interval = int(dcfg.get("interval_s", 60))

    pin_map = {4: "D4", 17: "D17", 27: "D27"}
    board_pin_name = pin_map.get(pin_num)
    if not board_pin_name or not hasattr(adafruit_board, board_pin_name):
        log.warning("[DHT11] Unsupported pin GPIO%d", pin_num)
        return

    dht_pin = getattr(adafruit_board, board_pin_name)
    dht = adafruit_dht.DHT11(dht_pin, use_pulseio=False)

    def loop() -> None:
        while True:
            try:
                temp_c = dht.temperature
                hum    = dht.humidity
                if temp_c is not None and hum is not None:
                    ha.set_env(temp_c, hum)
                    log.debug("[DHT11] temp=%.1f°C hum=%.1f%%", temp_c, hum)
            except RuntimeError as exc:
                log.debug("[DHT11] Read error: %s", exc)
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True, name="DHT11").start()
    log.info("[DHT11] Started on GPIO%d, interval=%ds", pin_num, interval)


# =============================================================================
# Command queue  (trigger.php → daemon IPC)
# =============================================================================

def poll_cmd_queue() -> Optional[str]:
    """
    Check CMD_QUEUE_FILE for a pending command written by trigger.php.
    Returns the command string (consuming the file), or None.

    Commands:
      letter         — inject letter event
      donation       — inject donation event
      stop           — shut daemon down
      cleanup        — remove HA discovery entities
      diag_start_a/b — enter radar diagnostic mode
      diag_stop      — exit radar diagnostic mode
      diag_set_a/b:  — write radar config JSON
    """
    if not os.path.isfile(CMD_QUEUE_FILE):
        return None
    try:
        with open(CMD_QUEUE_FILE) as f:
            cmd = f.read().strip()
        os.unlink(CMD_QUEUE_FILE)
        return cmd if cmd else None
    except Exception as exc:
        log.warning("[CmdQueue] Read error: %s", exc)
        return None


# =============================================================================
# GPIO live-state snapshot (dashboard diagnostic)
# =============================================================================

def write_gpio_state(ins) -> None:
    """Write the current GPIO sensor states to GPIO_STATE_FILE (atomic).

    gpio_live.php serves this so the dashboard can show each sensor's live
    level — letting the user confirm, e.g., that a PIR goes LOW→HIGH on motion.
    Silent on any error; this is a best-effort diagnostic, never fatal.
    """
    try:
        sensors = ins.snapshot_gpio() if hasattr(ins, "snapshot_gpio") else []
    except Exception:
        return
    snapshot = {"ts": time.time(), "sensors": sensors}
    try:
        tmp = GPIO_STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(snapshot, f)
        os.replace(tmp, GPIO_STATE_FILE)
    except Exception:
        pass


# =============================================================================
# Signal handling
# =============================================================================

_shutdown = threading.Event()


def _handle_signal(signum, frame) -> None:
    log.info("Signal %s received — shutting down", signum)
    _shutdown.set()


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT,  _handle_signal)


# =============================================================================
# Parked-car state tracker
# =============================================================================

class ParkedState:
    """
    Tracks continuous radar presence. Once presence exceeds parked_timeout_s
    the radar is considered 'parked' and further car events are suppressed
    until the car leaves and a new rising edge arrives.
    """

    def __init__(self, side: str, timeout_s: float) -> None:
        self.side      = side
        self.timeout_s = float(timeout_s)
        self._parked   = False
        self._since: Optional[float] = None

    def on_presence(self, now: float) -> None:
        if self._since is None:
            self._since = now
        self._parked = False

    def on_absence(self, now: float) -> None:
        self._since  = None
        self._parked = False

    def tick(self, now: float, db: SledDB) -> None:
        if self._since is None or self._parked:
            return
        if (now - self._since) >= self.timeout_s:
            self._parked = True
            log.info("[Parked] Radar %s parked after %.0f s continuous presence",
                     self.side, self.timeout_s)
            db.log_event("parked", {"radar": self.side})

    @property
    def is_parked(self) -> bool:
        return self._parked

    def allow_trigger(self) -> bool:
        return not self._parked


# =============================================================================
# Main
# =============================================================================

def main() -> None:
    log.info("=== SLED Santa Mailbox daemon starting ===")

    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))

    cfg = load_cfg()
    if not cfg.get("enabled", True):
        log.info("Plugin disabled in config — exiting")
        return

    # ── Direction config ───────────────────────────────────────────────────────
    dir_cfg    = cfg.get("direction", {})
    toward_ref = (dir_cfg.get("toward_reference") or "AB").upper()
    label_tow  = dir_cfg.get("label_toward", "Inbound")
    label_away = dir_cfg.get("label_away",   "Outbound")

    def label_for(seq: str) -> str:
        return label_tow if seq == toward_ref else label_away

    # ── Radar tracking mode ──────────────────────────────────────────────────
    # "cars"   — two-sensor directional counting (A/B sequence → inbound/outbound)
    # "people" — single-sensor presence count: each new presence = one person,
    #            no direction. Works with one radar (e.g. counting visitors).
    tracking_mode = (cfg.get("tracking", {}).get("mode") or "cars").lower()
    people_mode   = (tracking_mode == "people")

    # ── Timings ────────────────────────────────────────────────────────────────
    car_cfg          = cfg.get("car", {})
    seq_window_s     = float(car_cfg.get("direction_window_s",
                             car_cfg.get("sequence_window_s", 10.0)))
    car_cooldown_s   = float(car_cfg.get("cooldown_s", 1.5))

    ld_cfg           = cfg.get("ld2410", {}) or {}
    parked_timeout_s = float(ld_cfg.get("parked_car_timeout", 180))

    letter_cd_s   = float(cfg.get("letter",   {}).get("cooldown_s", 3.0))
    donation_cd_s = float(cfg.get("donation", {}).get("cooldown_s", 5.0))

    # ── Special message slot config ────────────────────────────────────────────
    specials_cfg   = cfg.get("specials", {})
    special1_cfg   = specials_cfg.get("special_1", {})
    special2_cfg   = specials_cfg.get("special_2", {})
    special1_label = special1_cfg.get("label",     "Special Message 1")
    special2_label = special2_cfg.get("label",     "Special Message 2")
    special1_cd_s  = float(special1_cfg.get("cooldown_s", 5.0))
    special2_cd_s  = float(special2_cfg.get("cooldown_s", 5.0))

    # ── Playback config ────────────────────────────────────────────────────────
    pl_cfg    = cfg.get("playlists", {})
    pl_idle   = pl_cfg.get("idle", "sled_idle")
    pl_timeout = int(pl_cfg.get("play_timeout_s", 120))

    # Video files for letter/donation events (preferred — no playlist needed)
    vid_cfg       = cfg.get("videos", {})
    ev_letters    = vid_cfg.get("letter",   [])
    ev_donations  = vid_cfg.get("donation", [])

    if isinstance(ev_letters,   str): ev_letters   = [ev_letters]
    if isinstance(ev_donations, str): ev_donations = [ev_donations]

    # Filter out blanks
    ev_letters   = [f for f in ev_letters   if f]
    ev_donations = [f for f in ev_donations if f]

    # Legacy fallback: if no video files configured, fall back to playlist names
    pl_letters   = pl_cfg.get("letter",   ["sled_letter"])
    pl_donations = pl_cfg.get("donation", [])
    if isinstance(pl_letters,   str): pl_letters   = [pl_letters]
    if isinstance(pl_donations, str): pl_donations = [pl_donations]
    pl_letters   = [p for p in pl_letters   if p]
    pl_donations = [p for p in pl_donations if p]
    # Fallback: donation uses letter list if none configured
    if not pl_donations:
        pl_donations = pl_letters[:1]

    # Special message video files (same pattern as letter/donation)
    ev_specials1 = vid_cfg.get("special_1", [])
    ev_specials2 = vid_cfg.get("special_2", [])
    if isinstance(ev_specials1, str): ev_specials1 = [ev_specials1]
    if isinstance(ev_specials2, str): ev_specials2 = [ev_specials2]
    ev_specials1 = [f for f in ev_specials1 if f]
    ev_specials2 = [f for f in ev_specials2 if f]

    # What actually runs for letter/donation events
    use_video_letter   = bool(ev_letters)
    use_video_donation = bool(ev_donations)
    log.info("Letter mode: %s  Donation mode: %s",
             f"video({ev_letters})"   if use_video_letter   else f"playlist({pl_letters})",
             f"video({ev_donations})" if use_video_donation else f"playlist({pl_donations})")
    log.info("Special1 (%s) videos: %s", special1_label, ev_specials1 or "(none — disabled)")
    log.info("Special2 (%s) videos: %s", special2_label, ev_specials2 or "(none — disabled)")

    # ── Subsystems ─────────────────────────────────────────────────────────────
    fpp = FPPPlayer()
    ha  = HAMqtt(cfg)
    db  = SledDB()

    start_dht_thread(cfg, ha)

    # Restore persisted counters to MQTT
    snap = db.snapshot()
    ha.set_car_total(snap["car_total"])
    ha.set_car_today(snap["car_today"])
    ha.set_inbound_today(snap["inbound_today"])
    ha.set_outbound_today(snap["outbound_today"])
    ha.set_people_total(snap.get("people_total", 0))
    ha.set_people_today(snap.get("people_today", 0))
    ha.set_letter_total(snap["letter_total"])
    ha.set_donation_total(snap["donation_total"])

    letter_today_count:   int = db.get_today_count("letter")
    donation_today_count: int = db.get_today_count("donation")
    ha.set_letter_today(letter_today_count)
    ha.set_donation_today(donation_today_count)

    special1_today_count: int = db.get_today_count("special_1")
    special2_today_count: int = db.get_today_count("special_2")
    ha.set_special_total(1, snap.get("special1_total", 0))
    ha.set_special_total(2, snap.get("special2_total", 0))
    ha.set_special_today(1, special1_today_count)
    ha.set_special_today(2, special2_today_count)

    # ── Sensors ────────────────────────────────────────────────────────────────
    debug_cfg = cfg.get("debug", {})
    use_mock  = bool(debug_cfg.get("use_mock_inputs", False))
    if use_mock:
        ins = MockInputs()
        log.info("Using mock inputs")
    else:
        pins_cfg     = cfg.get("pins", {})
        letter_pin   = int(pins_cfg.get("letter", 17))
        donation_raw = pins_cfg.get("donation")
        # Guard against None, empty string, or "null" saved from the UI
        donation_pin = int(donation_raw) if donation_raw not in (None, "", "null") else None

        # Special message slots — both default disabled (null pin)
        s1_raw = pins_cfg.get("special_1")
        s2_raw = pins_cfg.get("special_2")
        special1_pin = int(s1_raw) if s1_raw not in (None, "", "null") else None
        special2_pin = int(s2_raw) if s2_raw not in (None, "", "null") else None

        # Per-slot polarity: active-LOW (default) for beam breaks, active-HIGH
        # for PIR-style sensors.  Letter/donation are always active-LOW.
        special1_active_high = bool(special1_cfg.get("active_high", False))
        special2_active_high = bool(special2_cfg.get("active_high", False))

        sp_pins: List[tuple] = []
        if special1_pin is not None:
            sp_pins.append((special1_pin, "s1", special1_label, special1_active_high))
        if special2_pin is not None:
            sp_pins.append((special2_pin, "s2", special2_label, special2_active_high))

        ins = GPIOInputs(letter_pin, donation_pin, cfg, special_pins=sp_pins or None)
        log.info("Using GPIO inputs (letter=GPIO%d, donation=%s, special1=%s, special2=%s)",
                 letter_pin,
                 f"GPIO{donation_pin}"  if donation_pin  else "none",
                 f"GPIO{special1_pin}[{'active-HIGH' if special1_active_high else 'active-LOW'}]"
                     if special1_pin else "none",
                 f"GPIO{special2_pin}[{'active-HIGH' if special2_active_high else 'active-LOW'}]"
                     if special2_pin else "none")

    # ── FSM / timing state ─────────────────────────────────────────────────────
    tA: Optional[float] = None
    tB: Optional[float] = None
    last_car_time:       float = 0.0
    last_person_time:    float = 0.0
    last_letter_time:    float = 0.0
    last_donation_time:  float = 0.0
    last_special1_time:  float = 0.0
    last_special2_time:  float = 0.0
    next_letter_idx:     int   = 0
    next_donation_idx:   int   = 0
    next_special1_idx:   int   = 0
    next_special2_idx:   int   = 0

    parked_a = ParkedState("A", parked_timeout_s)
    parked_b = ParkedState("B", parked_timeout_s)

    # Events noticed while a visitor greeting video is playing are buffered
    # here.  Letter/donation events are pushed to the front so they are handled
    # before any deferred lower-priority events.
    pending_events: "deque[str]" = deque()

    # Throttle for the GPIO live-state diagnostic snapshot (~2 Hz).
    last_gpio_write: float = 0.0

    log.info("Radar tracking mode: %s", "people (presence count)" if people_mode else "cars (directional)")
    log.info("SLED daemon running (PID=%d)  idle_playlist=%s",
             os.getpid(), pl_idle)

    try:
        while not _shutdown.is_set():
            now_ts = time.time()

            # ── Midnight reset ─────────────────────────────────────────────────
            if db.check_midnight_reset():
                log.info("Midnight reset: today counters cleared")
                letter_today_count    = 0
                donation_today_count  = 0
                special1_today_count  = 0
                special2_today_count  = 0
                ha.set_car_today(0)
                ha.set_inbound_today(0)
                ha.set_outbound_today(0)
                ha.set_people_today(0)
                ha.set_letter_today(0)
                ha.set_donation_today(0)
                ha.set_special_today(1, 0)
                ha.set_special_today(2, 0)

            # ── Parked-car timeout ticks ───────────────────────────────────────
            parked_a.tick(now_ts, db)
            parked_b.tick(now_ts, db)

            # ── Command queue ──────────────────────────────────────────────────
            queued = poll_cmd_queue()
            if queued:
                queued_lower = queued.lower()

                if queued_lower == "letter":
                    ins._q.put_nowait("l") if hasattr(ins, "_q") else None  # type: ignore

                elif queued_lower == "donation":
                    ins._q.put_nowait("d") if hasattr(ins, "_q") else None  # type: ignore

                elif queued_lower == "special_1":
                    ins._q.put_nowait("s1") if hasattr(ins, "_q") else None  # type: ignore

                elif queued_lower == "special_2":
                    ins._q.put_nowait("s2") if hasattr(ins, "_q") else None  # type: ignore

                elif queued_lower == "stop":
                    log.info("[CmdQueue] STOP — shutting down")
                    _shutdown.set()
                    break

                elif queued_lower == "cleanup":
                    log.info("[CmdQueue] CLEANUP — removing HA discovery entities")
                    ha.remove_discovery()

                elif queued_lower in ("diag_start_a", "diag_start_b"):
                    side   = "A" if queued_lower.endswith("_a") else "B"
                    reader = ins.get_reader(side) if hasattr(ins, "get_reader") else None
                    if reader:
                        reader.set_diag_mode(True)
                        log.info("[Diag] Entered diagnostic mode for Radar %s", side)
                    else:
                        log.warning("[Diag] No reader for Radar %s", side)

                elif queued_lower == "diag_stop":
                    for side in ("A", "B"):
                        reader = ins.get_reader(side) if hasattr(ins, "get_reader") else None
                        if reader and reader.in_diag_mode:
                            reader.set_diag_mode(False)
                    log.info("[Diag] Exited diagnostic mode")

                elif (queued_lower.startswith("diag_set_a:")
                      or queued_lower.startswith("diag_set_b:")):
                    side       = "A" if queued.lower().startswith("diag_set_a:") else "B"
                    prefix_len = len("diag_set_a:") if side == "A" else len("diag_set_b:")
                    try:
                        from sled_ld2410 import Ld2410Config
                        cfg_dict = json.loads(queued[prefix_len:])
                        new_cfg  = Ld2410Config.from_dict(cfg_dict)
                        reader   = ins.get_reader(side) if hasattr(ins, "get_reader") else None
                        if reader:
                            reader.request_config_write(new_cfg)
                            log.info("[Diag] Config write queued for Radar %s", side)
                        else:
                            log.warning("[Diag] No reader for Radar %s", side)
                    except Exception as exc:
                        log.warning("[Diag] diag_set parse error: %s", exc)

            # ── GPIO live-state snapshot (dashboard diagnostic, ~2 Hz) ─────────
            if (now_ts - last_gpio_write) >= 0.5:
                last_gpio_write = now_ts
                write_gpio_state(ins)

            # ── Poll hardware inputs ───────────────────────────────────────────
            # Buffered higher-priority events (letter/donation deferred during a
            # visitor greeting) are drained before reading new hardware events.
            ev = pending_events.popleft() if pending_events else ins.get_event(timeout=0.1)
            if not ev:
                continue

            if ev == "q":
                log.info("Quit via mock input")
                break

            # ── LETTER ────────────────────────────────────────────────────────
            if ev == "l":
                if now_ts - last_letter_time < letter_cd_s:
                    log.debug("[Letter] Ignored duplicate (cooldown)")
                    continue
                last_letter_time = now_ts

                fpp.stop()
                if use_video_letter:
                    media = ev_letters[next_letter_idx % len(ev_letters)]
                    next_letter_idx += 1
                    log.info("[Letter] Playing video file: %s", media)
                    fpp.play_file(media, timeout_s=pl_timeout)
                    event_meta: dict = {"file": media}
                else:
                    pl = pl_letters[next_letter_idx % len(pl_letters)] if pl_letters else pl_idle
                    next_letter_idx += 1
                    log.info("[Letter] Playing playlist: %s", pl)
                    fpp.play_once(pl, timeout_s=pl_timeout)
                    event_meta = {"playlist": pl}

                now_iso = dt.datetime.now(dt.timezone.utc).astimezone().isoformat()
                ha.pulse_letter()
                ha.set_last_letter(now_iso)
                ha.event("letter", {**event_meta, "ts": now_iso})

                lt = db.increment_counter("letter_total")
                letter_today_count += 1
                ha.set_letter_total(lt)
                ha.set_letter_today(letter_today_count)
                db.log_event("letter", event_meta)

                # Resume idle after the event.  start_playlist() skips the
                # command if FPP already auto-resumed this same playlist (see
                # its docstring) — on FPP 9.x, where current_playlist reports
                # empty, the guard falls through and idle restarts as before.
                # A scheduled idle is only resumed inside its window.
                fpp.start_playlist(pl_idle, repeat=True)
                continue

            # ── DONATION ──────────────────────────────────────────────────────
            if ev == "d":
                if now_ts - last_donation_time < donation_cd_s:
                    log.debug("[Donation] Ignored duplicate (cooldown)")
                    continue
                last_donation_time = now_ts

                fpp.stop()
                if use_video_donation:
                    media = ev_donations[next_donation_idx % len(ev_donations)]
                    next_donation_idx += 1
                    log.info("[Donation] Playing video file: %s", media)
                    fpp.play_file(media, timeout_s=pl_timeout)
                    don_meta: dict = {"file": media}
                elif ev_letters:
                    # No donation videos set — fall back to letter videos
                    media = ev_letters[next_donation_idx % len(ev_letters)]
                    next_donation_idx += 1
                    log.info("[Donation] Playing letter video (fallback): %s", media)
                    fpp.play_file(media, timeout_s=pl_timeout)
                    don_meta = {"file": media}
                else:
                    pl = pl_donations[next_donation_idx % len(pl_donations)] if pl_donations else pl_idle
                    next_donation_idx += 1
                    log.info("[Donation] Playing playlist: %s", pl)
                    fpp.play_once(pl, timeout_s=pl_timeout)
                    don_meta = {"playlist": pl}

                now_iso = dt.datetime.now(dt.timezone.utc).astimezone().isoformat()
                ha.pulse_donation()
                ha.set_last_donation(now_iso)
                ha.event("donation", {**don_meta, "ts": now_iso})

                dt_ = db.increment_counter("donation_total")
                donation_today_count += 1
                ha.set_donation_total(dt_)
                ha.set_donation_today(donation_today_count)
                db.log_event("donation", don_meta)

                fpp.start_playlist(pl_idle, repeat=True)
                continue

            # ── SPECIAL 1 ────────────────────────────────────────────────────
            if ev == "s1":
                if not ev_specials1:
                    log.debug("[%s] No videos configured — ignoring event", special1_label)
                    continue
                if now_ts - last_special1_time < special1_cd_s:
                    log.debug("[%s] Ignored duplicate (cooldown)", special1_label)
                    continue
                last_special1_time = now_ts

                fpp.stop()
                media = ev_specials1[next_special1_idx % len(ev_specials1)]
                next_special1_idx += 1
                log.info("[%s] Playing video file: %s", special1_label, media)

                def _visitor_preempt() -> bool:
                    # Polled by play_file while the greeting plays.  Drains any
                    # events that arrive during playback: letter/donation take
                    # priority — queued to the front and used to preempt the
                    # greeting; duplicate visitor triggers are dropped; anything
                    # else (radar) is deferred in order.  Runs in the daemon's
                    # own thread (play_file's poll loop), never a GPIO callback,
                    # so no second FPP playback is ever started.
                    urgent = False
                    for _ in range(50):   # bounded drain
                        incoming = ins.get_event(timeout=0)
                        if incoming is None:
                            break
                        if incoming in ("l", "d"):
                            pending_events.appendleft(incoming)
                            urgent = True
                        elif incoming == "s1":
                            continue   # drop repeat greetings while one is active
                        else:
                            pending_events.append(incoming)
                    return urgent

                fpp.play_file(media, timeout_s=pl_timeout,
                              should_interrupt=_visitor_preempt)

                now_iso = dt.datetime.now(dt.timezone.utc).astimezone().isoformat()
                sp1_meta: dict = {"file": media, "label": special1_label}
                ha.pulse_special(1)
                ha.set_last_special(1, now_iso)
                ha.event("special_1", {**sp1_meta, "ts": now_iso})

                sp1t = db.increment_counter("special1_total")
                special1_today_count += 1
                ha.set_special_total(1, sp1t)
                ha.set_special_today(1, special1_today_count)
                db.log_event("special_1", sp1_meta)

                # Resume idle — unless a letter/donation preempted the greeting
                # and is waiting at the front of the queue; that handler plays
                # next and restarts idle itself, so don't flash idle in between.
                if not (pending_events and pending_events[0] in ("l", "d")):
                    fpp.start_playlist(pl_idle, repeat=True)
                continue

            # ── SPECIAL 2 ────────────────────────────────────────────────────
            if ev == "s2":
                if not ev_specials2:
                    log.debug("[%s] No videos configured — ignoring event", special2_label)
                    continue
                if now_ts - last_special2_time < special2_cd_s:
                    log.debug("[%s] Ignored duplicate (cooldown)", special2_label)
                    continue
                last_special2_time = now_ts

                fpp.stop()
                media = ev_specials2[next_special2_idx % len(ev_specials2)]
                next_special2_idx += 1
                log.info("[%s] Playing video file: %s", special2_label, media)
                fpp.play_file(media, timeout_s=pl_timeout)

                now_iso = dt.datetime.now(dt.timezone.utc).astimezone().isoformat()
                sp2_meta: dict = {"file": media, "label": special2_label}
                ha.pulse_special(2)
                ha.set_last_special(2, now_iso)
                ha.event("special_2", {**sp2_meta, "ts": now_iso})

                sp2t = db.increment_counter("special2_total")
                special2_today_count += 1
                ha.set_special_total(2, sp2t)
                ha.set_special_today(2, special2_today_count)
                db.log_event("special_2", sp2_meta)

                fpp.start_playlist(pl_idle, repeat=True)
                continue

            # ── RADAR A ───────────────────────────────────────────────────────
            if ev == "a":
                parked_a.on_presence(now_ts)
                tA = now_ts
                if people_mode:
                    # Single-sensor presence count: each new presence = 1 person.
                    # Shared cooldown across both sensors avoids double-counting
                    # one person who crosses A and B.
                    if ((now_ts - last_person_time) > car_cooldown_s
                            and parked_a.allow_trigger()):
                        last_person_time = now_ts
                        _record_person(db, ha, "A")
                    continue
                if (tB is not None
                        and 0 < (tA - tB) <= seq_window_s
                        and (now_ts - last_car_time) > car_cooldown_s
                        and parked_a.allow_trigger()):
                    last_car_time = now_ts
                    _record_car(db, ha, label_for("BA"), label_tow, "BA")
                continue

            if ev == "a_off":
                parked_a.on_absence(now_ts)
                continue

            # ── RADAR B ───────────────────────────────────────────────────────
            if ev == "b":
                parked_b.on_presence(now_ts)
                tB = now_ts
                if people_mode:
                    if ((now_ts - last_person_time) > car_cooldown_s
                            and parked_b.allow_trigger()):
                        last_person_time = now_ts
                        _record_person(db, ha, "B")
                    continue
                if (tA is not None
                        and 0 < (tB - tA) <= seq_window_s
                        and (now_ts - last_car_time) > car_cooldown_s
                        and parked_b.allow_trigger()):
                    last_car_time = now_ts
                    _record_car(db, ha, label_for("AB"), label_tow, "AB")
                continue

            if ev == "b_off":
                parked_b.on_absence(now_ts)
                continue

    finally:
        log.info("SLED daemon shutting down...")
        fpp.stop()
        ha.close()
        db.close()
        try:
            os.unlink(PID_FILE)
        except Exception:
            pass
        try:
            os.unlink(GPIO_STATE_FILE)
        except Exception:
            pass
        log.info("=== SLED daemon stopped ===")


def _record_car(db: SledDB, ha: HAMqtt, friendly: str, label_tow: str, dir_seq: str) -> None:
    snap = db.snapshot()
    ct   = db.increment_counter("car_total")
    ctd  = db.increment_counter("car_today")
    if friendly == label_tow:
        itd = db.increment_counter("inbound_today")
        otd = snap["outbound_today"]
    else:
        otd = db.increment_counter("outbound_today")
        itd = snap["inbound_today"]

    now_iso = dt.datetime.now(dt.timezone.utc).astimezone().isoformat()
    ha.set_last_car_time(now_iso)
    ha.set_last_dir(friendly)
    ha.set_car_total(ct)
    ha.set_car_today(ctd)
    ha.set_inbound_today(itd)
    ha.set_outbound_today(otd)
    ha.event("car", {"dir_seq": dir_seq, "dir": friendly, "ts": now_iso})
    db.log_event("car", {"dir_seq": dir_seq, "dir": friendly})

    log.info("[Car] %s  total=%d today=%d (in=%d out=%d)",
             friendly, ct, ctd, itd, otd)


def _record_person(db: SledDB, ha: HAMqtt, side: str) -> None:
    """Record one person detection (single-sensor presence-count mode).

    Mirrors _record_car: people_total and people_today are DB counters
    (people_today is zeroed by the midnight reset), so the analytics page reads
    the same source of truth after a daemon restart.
    """
    pt      = db.increment_counter("people_total")
    ptd     = db.increment_counter("people_today")
    now_iso = dt.datetime.now(dt.timezone.utc).astimezone().isoformat()
    ha.set_people_total(pt)
    ha.set_people_today(ptd)
    ha.set_last_person_time(now_iso)
    ha.event("person", {"radar": side, "ts": now_iso})
    db.log_event("person", {"radar": side})
    log.info("[People] +1 (radar %s)  total=%d today=%d", side, pt, ptd)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Log the full traceback so it appears in the plugin log rather than
        # disappearing silently.  This catches any unhandled crash in main().
        import traceback
        msg = traceback.format_exc()
        try:
            log.critical("UNHANDLED EXCEPTION — daemon exiting:\n%s", msg)
        except Exception:
            sys.stderr.write(f"SLED daemon UNHANDLED EXCEPTION:\n{msg}\n")
        sys.exit(1)
