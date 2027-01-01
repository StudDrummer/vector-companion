"""Always-on companion: keeps a Python-SDK connection to Vector and does what wire-pod can't.

Reliability first:
  * every robot call has a time limit; a call that hangs (Wi-Fi drop) marks the link dead,
    the companion reconnects within seconds, and the caller gets a clear error instead of a freeze
  * one lock with a timeout around behavior control, so nothing can block everything else
  * dock lock (default on): no driving, no leave-the-charger actions, and if he rolls off he's
    sent straight back
  * safe driving: wheels stop on a cliff (desk edge) or an obstacle closer than ~6 cm ahead

Features: hearts when petted, greetings + morning briefing, focus timer on his face, face badges
for notifications, homework/text scanning, precise head/lift, animations, live sensors, desk map.

Local HTTP API on 127.0.0.1:47801. Run: python -m vector_companion.companion
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import wave
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, face_art, settings as S, vision

config.load_env()
os.environ.setdefault("GRPC_VERBOSITY", "ERROR")
os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "0")
import logging  # noqa: E402
logging.basicConfig(level=logging.WARNING)
for _name in ("anki_vector", "connection", "connection.Connection", "util", "util.AudioComponent", "grpc"):
    logging.getLogger(_name).setLevel(logging.WARNING)
PORT = int(os.environ.get("COMPANION_PORT", "47801"))
WIREPOD = os.environ.get("WIREPOD_URL", "http://127.0.0.1:8080").rstrip("/")
OWNER = os.environ.get("VECTOR_OWNER", "Rushil")

# per-call time limits (seconds); anything slower means the link is gone
# An action that hangs (e.g. an animation waiting for something that never happens) blocks every later
# action in his queue. After one of these times out, we hand control back, which clears his queue.
QUEUED_ACTIONS = {"pickup_object", "roll_cube", "pop_a_wheelie", "place_object_on_ground_here", "look_around_in_place",
                  "turn_towards_face", "drive_off_charger", "play_animation_trigger", "play_animation", "set_lift_height", "set_head_angle", "say_text",
                  "drive_straight", "turn_in_place", "drive_on_charger"}
# actions that can legitimately run long (searching for the charger, speaking): a timeout there isn't a stale link
LONG_ACTIONS = {"drive_on_charger", "say_text", "pickup_object", "roll_cube", "look_around_in_place",
                "place_object_on_ground_here", "pop_a_wheelie"}
TIMEOUTS = {"say_text": 45, "play_animation_trigger": 20, "drive_on_charger": 120, "drive_off_charger": 30,
            "capture_single_image": 12, "request_control": 8, "release_control": 5,
            "set_screen_with_image_data": 6, "get_battery_state": 6, "connect": 20, "drive_straight": 20,
            "turn_in_place": 20}
DEFAULT_TIMEOUT = 10
SAFE_STOP_MM = 60  # stop driving forward when something is closer than this


def play_trigger(r, name: str):
    """Play an animation trigger by name without the SDK first downloading his whole animation list
    (that download times out over Wi-Fi, which made animations fail)."""
    try:
        from anki_vector.messaging import protocol
        trig = protocol.AnimationTrigger(name=name)
    except Exception:  # noqa: BLE001  (older SDKs: fall back to the name)
        trig = name
    # He stays docked (dock lock), so never let an animation spin his wheels on the charger.
    try:
        return r.anim.play_animation_trigger(trig, ignore_body_track=True)
    except TypeError:
        return r.anim.play_animation_trigger(trig)


def vector_ip(serial: str) -> str | None:
    """His IP from the SDK config (wire-pod keeps it up to date)."""
    import configparser
    from .sdk_setup import CONFIG
    try:
        c = configparser.ConfigParser(strict=False)
        c.read(CONFIG)
        for sec in c.sections():
            if sec.lower() == (serial or "").lower():
                return c[sec].get("ip")
    except Exception:  # noqa: BLE001
        pass
    return None


def rediscover_ip(serial: str, old_ip: str) -> str | None:
    """Christmas 2026: his router gave him a new address (192.168.12.131 -> .130). The Mac and the home
    keeper both kept knocking on the old one for four days, nobody was in charge of him, and his own
    personality drove him around and across the desk. He announces his name on the network
    (Vector-XXXX.local), so look that up, check he answers there, and fix the SDK config.
    Throttled to once a minute."""
    import configparser
    import socket
    from .sdk_setup import CONFIG
    now = time.time()
    if now - getattr(rediscover_ip, "last", 0) < 60:
        return None
    rediscover_ip.last = now
    try:
        c = configparser.ConfigParser(strict=False)
        c.read(CONFIG)
        sec = next(x for x in c.sections() if x.lower() == (serial or "").lower())
        name = c[sec].get("name")
        if not name:
            return None
        ip = socket.gethostbyname(f"{name}.local")
        if not ip or ip == old_ip or not port_open(ip, 443, 2.5):
            return None
        c[sec]["ip"] = ip
        tmp = CONFIG.with_name(CONFIG.name + ".tmp")
        with open(tmp, "w") as f:
            c.write(f)
        tmp.replace(CONFIG)
        return ip
    except Exception:  # noqa: BLE001
        return None


def port_open(host: str, port: int, timeout: float) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class VectorOffline(RuntimeError):
    pass


def mentions_claude(text: str) -> bool:
    return bool(re.search(r"\bclaude\b", text or "", re.I))


def claude_picture(text: str):
    """What to draw while he says this: Duet's picture, Claude's logo, or None."""
    if re.search(r"\bclaude duet\b", text or "", re.I):
        return face_art.duet_logo
    return face_art.claude_logo if mentions_claude(text) else None


def jarvis_mode() -> bool:
    """Jarvis mode: Vector's own personality is switched off and he's purely the AI's body.
    Vector mode: his playful self, with all of Jarvis's skills still a voice command away."""
    st = S.load()
    return (st.get("mode") or st.get("persona", {}).get("style", "vector")) == "jarvis"


def prefs() -> dict:
    return S.load()["companion"]


# things that move him or make sound; refused in night mode (stop, dock, reconnect stay available)
NIGHT_BLOCKED = {"/head", "/lift", "/drive", "/anim", "/scan", "/greet_test", "/play", "/quiz", "/cube",
                 "/announce"}
VOLUME_NAMES = ["low", "medium-low", "medium", "medium-high", "high"]  # the SDK's levels, 0-4


def set_robot_volume(r, level: int) -> bool:
    """Set his master volume (SDK levels 0 = low ... 4 = high). Tested 2026-12-11: this SDK can't read
    the volume back (no PullJdocs) and can't send MUTE (it is the protobuf default, so it never leaves
    the Mac); LOW is the quietest level it can set. Night mode relies on holding him at normal priority
    so his sounds don't start; the volume is the backup."""
    from anki_vector.audio import RobotVolumeLevel
    level = max(0, min(4, int(level)))
    try:
        r.audio.set_master_volume(RobotVolumeLevel(level))
        return True
    except Exception:  # noqa: BLE001
        return False


def safety() -> dict:
    return S.load()["safety"]


def log(msg: str) -> None:
    S.log("companion", msg)


def mac_notify(title: str, body: str) -> None:
    body = body.replace('"', "'")[:220]
    try:
        subprocess.run(["osascript", "-e", f'display notification "{body}" with title "{title}"'],
                       capture_output=True, timeout=5)
    except Exception:  # noqa: BLE001
        pass


class _Guard:
    """Wraps the SDK robot so every method call runs with a time limit."""

    def __init__(self, target, comp: "Companion"):
        object.__setattr__(self, "_t", target)
        object.__setattr__(self, "_c", comp)

    def __getattr__(self, name):
        attr = getattr(self._t, name)
        if callable(attr):
            def call(*a, **k):
                return self._c.call(lambda: attr(*a, **k), TIMEOUTS.get(name, DEFAULT_TIMEOUT), name)
            return call
        mod = type(attr).__module__ or ""
        if mod.startswith("anki_vector") and not isinstance(attr, (int, float, str, bool)):
            return _Guard(attr, self._c)  # nested component (behavior, anim, screen, ...)
        return attr


class Companion:
    def __init__(self):
        self._robot = None
        self.serial = None
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="vector-call")
        self.error = "starting"
        self.triggers: list[str] = []
        self.last_greet: dict[str, float] = {}
        self.briefed_on = None
        self.focus = None  # {"end": ts, "total": min, "id": n}
        self.focus_id = 0
        self.last_pet = 0.0
        self.scanning = False
        self.drive_cmd = {"lw": 0.0, "rw": 0.0, "at": 0.0}
        self.safety_event = None
        self.returning = False
        self._wake = threading.Event()
        self.speaking_until = 0.0
        self.audio_broken_until = 0.0
        self.ctl_held = False
        self.ctl_last = 0.0
        self.hb_misses = 0
        self.unstick = False
        self.move_target: dict = {}
        self.move_busy: dict = {}
        self.cube_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vector-cube")
        self.stats = {"since": time.time(), "drops": [], "wake_words": [], "intents": [], "taps": 0}
        self.guard = None  # {"since": ts, "events": [...]} while desk guard is on
        self.deaths: list[float] = []
        self.reserve = None  # second connection holding RESERVE_CONTROL: no idle wandering while docked
        self.still_paused_until = 0.0  # built-in behaviors (actions, learn face) need the hold released
        from .actions import Actions
        self.actions = Actions(self)
        self.quiz = None
        self.presence = {"since": 0.0, "last": 0.0, "reminded": 0.0}
        self.mirror_on = False
        self.mirror_thread = None
        self.mirror_stop = threading.Event()
        self.cube_connected = False
        self._taps: list[float] = []
        for fn in (self._connect_loop, self._pet_loop, self._watch_loop, self._drive_loop, self._release_loop):
            threading.Thread(target=fn, daemon=True).start()

    # ------------------------------------------------------------ connection
    @property
    def connected(self) -> bool:
        return self._robot is not None

    @property
    def robot(self):
        if self._robot is None:
            raise VectorOffline(f"Vector isn't connected ({self.error or 'reconnecting'})")
        return _Guard(self._robot, self)

    @property
    def raw(self):
        return self._robot

    def call(self, fn, timeout: float, name: str = "call", kill_link: bool = False):
        """Run one robot call with a time limit. A slow call only fails itself; deciding that the whole
        link is dead is the heartbeat's job (tearing everything down on one slow call caused reconnect storms)."""
        fut = self.pool.submit(fn)
        try:
            res = fut.result(timeout=timeout)
            if name in QUEUED_ACTIONS or name == "capture_single_image":
                self.action_fails = []
                self.last_action_ok = time.time()
            return res
        except FutTimeout:
            if (name in QUEUED_ACTIONS and name not in LONG_ACTIONS) or name == "capture_single_image":
                # Measured on the robot 2026-12-10: the link can go bad so that every action hangs while
                # status and battery reads still work (so the heartbeat never noticed). A fresh connection
                # fixed it at once (10 s timeouts -> 0.6 s). Two hung actions in a minute = reconnect.
                now = time.time()
                self.action_fails = [t for t in getattr(self, "action_fails", []) if now - t < 60] + [now]
                if len(self.action_fails) >= 2:
                    self.action_fails = []
                    self.mark_dead(f"actions stopped answering ({name}); fresh connection")
                    raise VectorOffline("Vector's link went stale; reconnecting now. Try again in a moment.") from None
            if kill_link:
                self.mark_dead(f"{name} got no answer in {timeout:.0f}s")
                raise VectorOffline("Vector didn't answer. He may have dropped off Wi-Fi; reconnecting now.") from None
            log(f"slow: {name} took over {timeout:.0f}s")
            if name in QUEUED_ACTIONS:
                self.unstick = True
            self._wake.set()  # check the link now instead of in 10 s
            raise VectorOffline(f"Vector was slow to answer ({name}). Try again in a moment.") from None

    def halt(self):
        """Stop button: end whatever he is doing, including our own return-home trip and any behavior
        (like his find-the-charger search) still running on the robot after our side gave up on it."""
        self.halt_at = time.time()
        c = getattr(self, "home_cancel", None)
        if c is not None:
            c.set()
        r = self._robot
        if r is None:
            return
        for fn in (lambda: r.conn._cancel_active(), lambda: r.behavior._abort_behavior(),
                   lambda: r.motors.stop_all_motors()):
            try:
                f = self.pool.submit(fn)
                f.result(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        log("stop: halted everything")

    def mark_dead(self, why: str):
        if self._robot is not None:
            log(f"link lost: {why}")
            self.stats["drops"] = [t for t in self.stats["drops"] if time.time() - t < 86400] + [time.time()]
        self.cube_connected = False
        self.ctl_held = False
        self.error = why
        self.deaths = [t for t in self.deaths if time.time() - t < 120] + [time.time()]
        # hung calls keep their worker threads busy; start a fresh pool so new commands aren't stuck behind them
        old, self.pool = self.pool, ThreadPoolExecutor(max_workers=12, thread_name_prefix="vector-call")
        old.shutdown(wait=False, cancel_futures=True)
        self._drop_reserve()
        r, self._robot = self._robot, None
        if r is not None:
            threading.Thread(target=self._safe_disconnect, args=(r,), daemon=True).start()
        self._wake.set()

    @staticmethod
    def _safe_disconnect(r):
        try:
            r.disconnect()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _fd_check():
        """Safety net: if connections ever leak, restart cleanly (launchd brings us back) instead of dying slowly."""
        try:
            n = len(os.listdir("/dev/fd"))
        except OSError:
            return
        if n > 700:
            log(f"too many open connections ({n}); restarting the companion cleanly")
            os._exit(3)

    def _connect_loop(self):
        while True:
            self._fd_check()
            if self._robot is None and time.time() < getattr(self, "handed_over_until", 0):
                self.error = "handed over to the home keeper"
                self._wake.wait(5)
                self._wake.clear()
                continue
            if self._robot is None:
                if len([t for t in self.deaths if time.time() - t < 120]) >= 4:
                    self.error = "connection keeps dropping; waiting 30 s before trying again"
                    self._wake.wait(30)
                    self._wake.clear()
                    self.deaths = []
                try:
                    self._connect()
                    self.error = None
                    log(f"connected to {self.serial}")
                    threading.Thread(target=self._connect_cube, daemon=True).start()
                except Exception as e:  # noqa: BLE001
                    self.error = f"{e.__class__.__name__}: {e}"[:200]
                    if "Too many open files" in str(e):
                        log("out of file handles; restarting the companion cleanly")
                        os._exit(3)
                    self._wake.wait(5)
                    self._wake.clear()
                    continue
            # heartbeat
            try:
                r = self._robot
                self.call(lambda: r.get_battery_state(), 10, "heartbeat")
                self.hb_misses = 0
            except Exception as e:  # noqa: BLE001
                self.hb_misses += 1
                # dropping the link frees him (his personality comes back until we reconnect), so only after
                # three misses in a row (~40 s of silence), not a slow Wi-Fi moment
                if self.hb_misses >= 3:
                    self.hb_misses = 0
                    self.mark_dead(f"heartbeat failed three times: {str(e)[:80]}")
                    continue
                self._wake.wait(2)
                self._wake.clear()
                continue
            self._sync_reserve()
            self._wake.wait(10)
            self._wake.clear()

    # ------------------------------------------------------------ keep him still while docked
    def _sync_reserve(self):
        # Hold him still whenever he's on the charger (or the dock lock is on): his idle behaviors otherwise
        # move his head and lift away from where you put them, and fight every command (that was the lag).
        on_dock = False
        try:
            on_dock = bool(self._robot and self._robot.status.is_on_charger)
        except Exception:  # noqa: BLE001
            pass
        m = getattr(getattr(self, "actions", None), "motion", None)
        want = (safety().get("keep_still", True) and self.connected and time.time() >= self.still_paused_until
                and (bool(safety().get("dock_lock")) or jarvis_mode() or bool(m and m.busy) or S.in_quiet_hours()))
        if want and self.reserve is None:
            def hold():
                from anki_vector.behavior import ReserveBehaviorControl
                rc = ReserveBehaviorControl(self.serial, behavior_activation_timeout=8)
                rc.__enter__()
                return rc
            try:
                self.reserve = self.call(hold, 15, "reserve_control", kill_link=False)
                log("holding him still on the dock (no idle wandering)")
                if jarvis_mode() or S.in_quiet_hours():
                    # opening the still-hold takes his body away from our main link without telling it
                    # (tested 2026-12-11), so take it straight back now instead of on the next loop
                    threading.Thread(target=self._grab_now, daemon=True).start()
                if not S.in_quiet_hours():  # no head tilt at night: nothing moves
                    threading.Thread(target=self._look_up, daemon=True).start()
            except Exception as e:  # noqa: BLE001
                log(f"couldn't reserve control: {e.__class__.__name__}")
        elif not want and self.reserve is not None:
            self._drop_reserve()
            log("released: idle behaviors back on")

    # ------------------------------------------------------------ camera on his face
    def start_mirror(self, seconds: float = 120) -> None:
        """Show what his camera sees on his face. Needs control the whole time, so the companion holds it."""
        self.stop_mirror()
        self.mirror_stop = threading.Event()
        self.mirror_thread = threading.Thread(target=self._mirror_loop, args=(min(float(seconds), 600),), daemon=True)
        self.mirror_thread.start()

    def stop_mirror(self) -> None:
        self.mirror_stop.set()
        t = self.mirror_thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=8)

    def _mirror_loop(self, seconds: float):
        try:
            with self.control(wait=8) as r:
                self.mirror_on = True
                r.vision.enable_display_camera_feed_on_face(True)
                log("camera on his face")
                end = time.time() + seconds
                while time.time() < end and not self.mirror_stop.is_set() and self.connected:
                    time.sleep(0.3)
                try:
                    r.vision.enable_display_camera_feed_on_face(False)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log(f"camera on face failed: {e}")
        finally:
            self.mirror_on = False

    def pause_still(self, seconds: float, keep_control: bool = False) -> None:
        """Release the hold so a built-in behavior can run; it comes back by itself afterwards.
        keep_control: for our own motions, which take control straight away anyway (letting go here gave
        his own personality a moment to show, even in Jarvis mode)."""
        self.still_paused_until = max(self.still_paused_until, time.time() + max(5.0, min(float(seconds), 900)))
        if not keep_control:
            self.release_now()  # his own behavior (learning a face) needs his body too
        if self.reserve is not None:
            rc, self.reserve = self.reserve, None
            try:
                self.call(lambda: rc.__exit__(None, None, None), 4, "release_reserve", kill_link=False)
            except Exception:  # noqa: BLE001
                pass
            log(f"released the hold for {seconds:.0f} s so he can run a built-in behavior")
        threading.Timer(self.still_paused_until - time.time() + 0.5, self._sync_reserve).start()

    def _look_up(self):
        """While he sits still, tilt his head up so he can see (and recognize) you, unless you've just
        put his head somewhere yourself."""
        if time.time() - getattr(self, "user_pose_at", 0) < 1800:
            return
        try:
            from anki_vector.util import degrees
            with self.control(wait=5) as r:
                r.behavior.set_head_angle(degrees(float(prefs().get("dock_head_angle", 25))))
        except Exception:  # noqa: BLE001
            pass

    def _drop_reserve(self):
        rc, self.reserve = self.reserve, None
        if rc is not None:
            threading.Thread(target=lambda: _quiet(rc.__exit__, None, None, None), daemon=True).start()

    def _connect(self):
        import anki_vector
        from anki_vector.events import Events
        from .sdk_setup import ensure_config
        self.serial = ensure_config(WIREPOD)
        ip = vector_ip(self.serial)
        if ip and not port_open(ip, 443, 2.5):
            new_ip = rediscover_ip(self.serial, ip)
            if new_ip:
                log(f"Vector's address changed: {ip} -> {new_ip} (found by name); config updated")
                ip = new_ip
        if ip and not port_open(ip, 443, 2.5):
            # He's off, asleep, or this Mac is on another network (at school). A full SDK connect attempt here
            # leaks a few sockets each time; every 5 s for a whole school day that forced restarts every ~2 h.
            raise VectorOffline(f"Vector isn't reachable at {ip} (is this Mac on the same Wi-Fi?)")
        r = anki_vector.Robot(self.serial, behavior_control_level=None, enable_face_detection=True,
                              enable_nav_map_feed=True, cache_animation_lists=False)
        fut = self.pool.submit(lambda: r.connect(timeout=15))
        try:
            fut.result(timeout=20)
        except BaseException as e:
            # a failed attempt still opened sockets and threads: close them, or they pile up while he's
            # off/asleep (that's what forced a restart every two hours overnight)
            threading.Thread(target=self._safe_disconnect, args=(r,), daemon=True).start()
            if isinstance(e, FutTimeout):
                raise VectorOffline("connect timed out") from None
            raise
        if jarvis_mode() or S.in_quiet_hours():
            # Ask for his body the moment the link is up, before the slower setup below. Night report
            # 2026-12-13: in the few seconds between a reconnect and taking control, his own behavior
            # started (one animation + movement at 22:49).
            try:
                r.conn.request_control(timeout=5)
            except Exception:  # noqa: BLE001
                pass
        try:
            fut2 = self.pool.submit(r.anim.load_animation_trigger_list)
            fut2.result(timeout=15)
            self.triggers = list(r.anim.anim_trigger_list)
        except Exception:  # noqa: BLE001
            self.triggers = self.triggers or []
        r.events.subscribe(self._on_face, Events.robot_observed_face)
        for ev, fn in (("wake_word", self._on_wake_word), ("user_intent", self._on_intent),
                       ("object_tapped", self._on_cube_tap)):
            if hasattr(Events, ev):
                r.events.subscribe(fn, getattr(Events, ev))
        self._robot = r

    # ------------------------------------------------------------ control
    class _Control:
        def __init__(self, outer: "Companion", wait: float):
            self.o, self.wait = outer, wait

        def __enter__(self):
            if self.o.mirror_on and threading.current_thread() is not self.o.mirror_thread:
                self.o.mirror_stop.set()  # anything else he needs to do ends the camera-on-face mode
            if not self.o.lock.acquire(timeout=self.wait):
                raise RuntimeError("Vector is busy with something else; try again in a moment.")
            try:
                r = self.o.robot
                if not self.o.has_control():  # asking for control takes ~1 s; keep it between commands
                    self.o.ensure_control()
                elif time.time() - getattr(self.o, "last_action_ok", 0) > 30:
                    # at the start of a command (never in the middle of one: re-asking mid-action cancelled
                    # a cube pick-up in testing), make sure the robot really still gives us his body
                    self.o._reassert_control()
                    self.o.last_action_ok = time.time()
                self.o.ctl_last = time.time()
                return r
            except Exception:
                self.o.lock.release()
                raise

        def __exit__(self, *exc):
            self.o.ctl_last = time.time()  # released by _release_loop after a quiet moment, not right away
            try:
                if self.o.unstick:
                    self.o._clear_queue()
            finally:
                self.o.lock.release()
            return False

    CONTROL_IDLE = 15.0  # seconds of quiet before handing his body back to him

    def ensure_control(self, timeout: float = 6.0):
        """Ask for his body and WAIT until he actually hands it over. (The SDK's request returns at once;
        commands sent before the grant hang, which is what 'slow to answer' mostly was.) If he never
        grants it twice in a row while nothing is holding him, the control channel itself is stuck:
        reconnect instead of limping on."""
        r = self._robot
        if r is None:
            raise VectorOffline("Vector isn't connected")
        ev = r.conn._control_events
        if ev.has_control:
            self.ctl_held = True
            return
        r.conn.request_control(timeout=timeout)
        t0 = time.time()
        while time.time() - t0 < timeout:
            if ev.has_control:
                self.ctl_held = True
                self.control_fails = 0
                return
            time.sleep(0.05)
        try:
            st = r.status
            held = st.is_picked_up or getattr(st, "is_being_held", False)
            # Night of 2026-12-13: off the charger with a low battery, his own go-home behavior (which
            # outranks us) had his body; treating that as a stuck link meant reconnecting every 13 s for
            # 4 minutes. When he's off the charger and busy with his own thing, wait instead.
            his_own = (not st.is_on_charger) and (st.is_animating or st.are_wheels_moving)
        except Exception:  # noqa: BLE001
            held, his_own = False, False
        if not held and not his_own:
            self.control_fails = getattr(self, "control_fails", 0) + 1
            if self.control_fails >= 2:
                self.control_fails = 0
                log("he stopped handing over control (control channel stuck): reconnecting")
                self.mark_dead("control channel stuck")
        raise VectorOffline("Vector didn't hand over control. Try again in a moment.")

    def _search_dock(self, r, cancel):
        """His own charger search, the way that docked him by itself on the robot (keeper tests,
        2026-12-11): turn around if the charger isn't in sight (he drives off it forwards, so it's behind
        him), then search, and if that misses, turn 90 degrees and search once more."""
        from anki_vector.util import degrees
        try:
            ch = r.world.charger
            seen = ch is not None and ch.time_since_last_seen < 20
        except Exception:  # noqa: BLE001
            seen = False
        if not seen and not cancel.is_set():
            self.call(lambda: r.behavior.turn_in_place(degrees(180)), 15, "turn_in_place")
        for attempt in (1, 2):
            if cancel.is_set() or r.status.is_on_charger:
                return
            try:
                self.call(lambda: r.behavior.drive_on_charger(), 60, "drive_on_charger")
            except Exception:  # noqa: BLE001
                # the search keeps running on the robot after we stop waiting: stop it, or the next
                # command queues behind it and hangs (seen on the Jetson, 2026-12-10)
                raw = self._robot
                for fn in (lambda: raw.conn._cancel_active(), lambda: raw.behavior._abort_behavior()):
                    try:
                        self.pool.submit(fn).result(timeout=4)
                    except Exception:  # noqa: BLE001
                        pass
            if r.status.is_on_charger or attempt == 2 or cancel.is_set():
                return
            self.call(lambda: r.behavior.turn_in_place(degrees(90)), 15, "turn_in_place")

    def _on_stuck(self, raw):
        """Wheels spinning without getting anywhere (his own behavior or one of ours): take his body
        (that alone ends his own behaviors), stop the wheels, then try different slow moves."""
        from . import stuck
        c = getattr(self, "home_cancel", None)
        if c is not None:
            c.set()  # end a return-home trip that got him stuck
        mo = getattr(getattr(self, "actions", None), "motion", None)
        if mo and mo.busy:
            mo.stop()
        if self.has_control():
            stuck.halt(raw, log)  # stop the wheels first, even before the task thread lets go
        try:
            with self.control(wait=8) as r:
                stuck.halt(raw, log)
                # tested 2026-12-14: after cancelling his behavior every next command hung 8 s; asking
                # for control again first makes the recovery moves answer normally
                self._reassert_control()
                try:
                    from . import deskmap
                    p = deskmap.get().where(raw)
                    arms_first = bool(p and deskmap.get().arms_needed(*p))
                except Exception:  # noqa: BLE001
                    arms_first = False
                freed = stuck.recover(r, log, run=lambda fn, t: self.call(fn, t, "stuck_recovery"),
                                      arms_first=arms_first)
        except Exception as e:  # noqa: BLE001
            log(f"stuck: couldn't take control to free him ({e.__class__.__name__}); his reflex has him")
            return
        if not freed and not S.in_quiet_hours():
            self.say("I'm stuck, sir. Could you help me?" if jarvis_mode() else "I'm stuck. Can you help me?")

    # ------------------------------------------------------------ teach mode
    def teach(self, on: bool) -> dict:
        """You drive him around the desk from the app (and raise his arms where he needs them). Every
        spot he drives over is marked as safe floor; every spot where his arms are up is marked as an
        'arms up' spot (the desk mat's edge), which map driving then always does with arms up. Start on
        the charger, so his position is measured from it."""
        from . import deskmap
        m = deskmap.get()
        if not on:
            self.teaching = False
            self._teach_restore_lock()
            m.save()
            n = len(m.arms)
            log(f"teach: done ({n} arms-up cells on the map)")
            return {"ok": True, "arms_cells": n}
        r = self._robot
        if r is None:
            raise VectorOffline("Vector isn't connected")
        if not r.status.is_on_charger or m.where(r) is None:
            raise RuntimeError("Put him on his charger first, so his position is measured from it.")
        self.teaching = True
        # the app's drive controls refuse to move him while dock lock is on: lift it for the lesson only
        # (remembered in settings, so even a restart mid-lesson puts it back)
        sf = S.load()["safety"]
        if sf.get("dock_lock"):
            S.save({"safety": {"dock_lock": False}, "teach_restore_lock": True})
        log("teach: started (drive him with the app; raise his arms wherever he needs them)")
        threading.Thread(target=self._teach_loop, daemon=True).start()
        return {"ok": True}

    def _teach_restore_lock(self):
        if S.load().get("teach_restore_lock"):
            S.save({"safety": {"dock_lock": True}, "teach_restore_lock": False})
            log("teach: dock lock back on")

    def _teach_loop(self):
        from . import deskmap
        m = deskmap.get()
        last, marked, arms_logged = None, 0, False
        started = time.time()
        while getattr(self, "teaching", False):
            time.sleep(0.2)
            r = self._robot
            if r is None:
                continue
            try:
                if r.status.is_picked_up:
                    self.teaching = False
                    self._teach_restore_lock()
                    log("teach: he was picked up, so his position is lost: stopped. Put him on the charger and start again.")
                    m.save()
                    return
                p = m.where(r)
                lift = r.lift_height_mm
            except Exception:  # noqa: BLE001
                continue
            if p is None:
                continue
            x, y, th = p
            if last is not None:
                m.mark_path(last[0], last[1], x, y)
            last = (x, y)
            if lift > 55:
                m.mark_arms(x, y)
                marked += 1
                if not arms_logged:
                    log(f"teach: arms up at ({x:.0f}, {y:.0f}) mm from the dock: marking an arms-up spot")
                    arms_logged = True
            else:
                arms_logged = False
            if time.time() - started > 1800:
                self.teaching = False
                self._teach_restore_lock()
                log("teach: stopped after 30 minutes")
        m.save()

    def _grab_now(self):
        t0 = time.time()
        for _ in range(3):
            try:
                with self.control(wait=3):
                    pass
                log(f"took his body at normal priority ({time.time() - t0:.1f} s)")
                return
            except Exception:  # noqa: BLE001
                time.sleep(1)

    def _reassert_control(self):
        """Found and reproduced 2026-12-11: when another program (the home keeper restarting, a test
        script) takes his body and lets go, this connection is never told. It still reports control, and
        every command hangs. Asking for control again fixes it (measured: hang -> 0.67 s). So at the start of
        a command after 30 quiet seconds, ask again and wait briefly for the robot's grant."""
        r = self._robot
        if r is None:
            return
        try:
            ev = r.conn._control_events
            ev.granted_event.clear()
            r.conn.request_control(timeout=3)
            t0 = time.time()
            while time.time() - t0 < 1.5 and not ev.granted_event.is_set():
                time.sleep(0.03)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _granted(ev) -> bool:
        try:
            return ev.granted_event.is_set()
        except Exception:  # noqa: BLE001
            return True

    def has_control(self) -> bool:
        if not self.ctl_held or self._robot is None:
            return False
        try:
            return bool(self._robot.conn._control_events.has_control)
        except Exception:  # noqa: BLE001
            return self.ctl_held

    def _clear_queue(self):
        """Something got stuck. Cancel what we sent and hand control back once, which makes him drop
        the stuck action, so the next command runs at once instead of waiting behind it."""
        self.unstick = False
        r = self._robot
        if r is None:
            return
        try:
            r.conn._cancel_active()
        except Exception:  # noqa: BLE001
            pass
        m = getattr(getattr(self, "actions", None), "motion", None)
        try:
            off_dock = not r.status.is_on_charger
        except Exception:  # noqa: BLE001
            off_dock = True
        if off_dock or jarvis_mode() or (m and m.busy):
            # handing control back here is what let him wander off mid-task: keep it, just cancel
            try:
                r.motors.set_wheel_motors(0, 0)
            except Exception:  # noqa: BLE001
                pass
            log("cancelled a stuck action (kept control)")
            return
        try:
            self.call(lambda: r.conn.release_control(timeout=4), 6, "release_control")
        except Exception:  # noqa: BLE001
            pass
        self.ctl_held = False
        log("cleared a stuck action")

    def release_now(self):
        """Hand his body back immediately instead of after the idle timeout."""
        if not self.ctl_held or not self.lock.acquire(timeout=2):
            return
        try:
            if self.connected:
                self.robot.conn.release_control(timeout=4)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.ctl_held = False
            self.lock.release()

    def _release_loop(self):
        while True:
            time.sleep(1)
            if not self.ctl_held or time.time() - self.ctl_last < self.CONTROL_IDLE or self.mirror_on:
                continue
            m = getattr(self.actions, "motion", None)
            if (jarvis_mode() or S.in_quiet_hours()) and not (m and m.busy):
                continue  # Jarvis mode (and night mode) keeps control: no "him" coming back between commands, no re-asking (faster)
            if self.actions.bj and self.actions.bj.active and time.time() - self.ctl_last < 180:
                continue  # keep the cards on his face while you think
            if not self.lock.acquire(blocking=False):
                continue
            try:
                if self.connected and time.time() - self.ctl_last >= self.CONTROL_IDLE:
                    self.robot.conn.release_control(timeout=4)
            except Exception:  # noqa: BLE001
                pass
            finally:
                self.ctl_held = False
                self.lock.release()

    def _jarvis_face_loop(self):
        """In Jarvis mode his eyes are replaced by the Jarvis display (with the time), so nothing of
        Vector's own character shows. Anything else on his face (cards, timers, icons) takes priority."""
        last = 0.0
        while True:
            time.sleep(2)
            try:
                if not (jarvis_mode() and self.connected) or self.mirror_on:
                    continue
                # Jarvis mode holds his body at normal priority all the time (above 'Hey Vector' and his
                # idle personality). Anything that took it (a reflex, a reconnect) gets it taken back.
                mo = getattr(self.actions, "motion", None)
                if not self.has_control() and not (mo and mo.busy):
                    try:
                        with self.control(wait=2):
                            pass
                        log("Jarvis mode: took control back")
                        last = 0.0  # and put the Jarvis face back right away
                    except Exception:  # noqa: BLE001
                        pass
                if time.time() < getattr(self, "screen_until", 0) or time.time() < self.speaking_until:
                    last = 0.0
                    continue
                m = getattr(self.actions, "motion", None)
                if (m and m.busy) or (self.actions.bj and self.actions.bj.active):
                    continue
                if time.time() - last < 540:
                    continue
                img = face_art.jarvis_idle("")
                with self.control(wait=2) as r:
                    self._idle_drawing = True
                    try:
                        self.put_screen(r, img, 600)
                    finally:
                        self._idle_drawing = False
                last = time.time()
            except Exception:  # noqa: BLE001
                last = time.time() - 15  # try again soon

    def control(self, wait: float = 12):
        return Companion._Control(self, wait)

    # ------------------------------------------------------------ basic actions
    def show(self, img, seconds: float = 3.0, with_control=None):
        from anki_vector import screen as scr
        size = tuple(scr.dimensions()) if hasattr(scr, "dimensions") else (184, 96)
        img = img.convert("RGB")
        if img.size != size:
            img = img.resize(size)
        data = scr.convert_image_to_screen_data(img)

        self.screen_until = time.time() + seconds

        def _do(r):
            r.screen.set_screen_with_image_data(data, seconds, interrupt_running=True)
            time.sleep(seconds)
        if with_control is not None:
            _do(with_control)
        else:
            with self.control() as r:
                _do(r)

    def put_screen(self, r, img, seconds: float):
        """Put an image on his face without waiting (caller holds control)."""
        from anki_vector import screen as scr
        size = tuple(scr.dimensions()) if hasattr(scr, "dimensions") else (184, 96)
        img = img.convert("RGB")
        if img.size != size:
            img = img.resize(size)
        r.screen.set_screen_with_image_data(scr.convert_image_to_screen_data(img), seconds, interrupt_running=True)
        if not getattr(self, "_idle_drawing", False):
            self.screen_until = time.time() + seconds

    def face(self, icon: str = "", text: str = "", seconds: float = 3.0):
        """Put an icon or words on his face and return right away (doesn't hold him up)."""
        img = face_art.text(text) if text else face_art.ICONS.get(icon, face_art.question)()
        with self.control(wait=4) as r:
            self.put_screen(r, img, seconds)
        self.ctl_last = time.time() + seconds  # keep control while it's showing

    def say(self, text: str):
        if S.in_quiet_hours():
            log(f"night mode: not speaking ({(text or '')[:60]!r})")
            return
        if self.voice_output() == "mac" and self.voice_engine() != "robot":
            self.speak(None, text)  # the Mac speaks: no need to wait for (or even reach) the robot
            return
        with self.control() as r:
            self.speak(r, text)

    # ------------------------------------------------------------ voice
    def voice_engine(self) -> str:
        """'piper' (neural Jarvis voice), 'mac' (a built-in Mac voice) or 'robot' (his own voice)."""
        from . import tts
        v = S.load()["voice"]
        eng = v.get("engine", "auto")
        if eng == "auto":
            jarvis = S.load().get("persona", {}).get("style") == "jarvis"
            eng = ("piper" if tts.ready() else "mac") if jarvis else "robot"
        if eng == "piper" and not tts.ready():
            eng = "mac"
        if eng == "mac" and not shutil.which("say"):
            eng = "robot"
        if eng != "robot" and self.voice_output() != "mac" and time.time() < self.audio_broken_until:
            eng = "robot"
        return eng

    def voice_output(self) -> str:
        """Where the voice comes out: 'mac' (Mac speakers, best sound), 'vector' (his speaker) or 'both'."""
        out = str(S.load()["voice"].get("output") or "mac")
        out = out if out in ("mac", "vector", "both") else "mac"
        if out != "vector" and not shutil.which("afplay"):
            out = "vector"  # no Mac audio player here
        return out

    def play_wav(self, path: str):
        """Play a sound file through his speaker (16 kHz mono WAV)."""
        with wave.open(path, "rb") as w:
            secs = w.getnframes() / float(w.getframerate())
        vol = max(0, min(100, int(S.load()["voice"].get("volume") or 80)))
        with self.control() as r:
            raw = self.raw
            self.speaking_until = time.time() + secs + 1
            self.call(lambda: raw.audio.stream_wav_file(path, vol), secs + 15, "play_sound")

    def _render(self, text: str, engine: str):
        """Text -> (int16 audio, sample rate) in the chosen voice."""
        import numpy as np
        if engine == "piper":
            from . import tts
            return tts.synth(text)
        v = S.load()["voice"]
        path = os.path.join(tempfile.gettempdir(), f"vector-say-{threading.get_ident()}.wav")
        subprocess.run(["say", "-v", str(v.get("mac_voice") or "Daniel"), "-r", str(int(v.get("rate") or 190)),
                        "-o", path, "--file-format=WAVE", "--data-format=LEI16@22050", text],
                       capture_output=True, timeout=30, check=True)
        with wave.open(path, "rb") as w:
            return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16), w.getframerate()

    def _mac_wav(self, text: str) -> tuple[str, float]:
        """16 kHz WAV for his speaker (kept for callers that stream a file themselves)."""
        from . import tts
        audio, sr = self._render(text, "piper" if self.voice_engine() == "piper" else "mac")
        path = os.path.join(tempfile.gettempdir(), f"vector-say16-{threading.get_ident()}.wav")
        return path, tts.write_wav(path, tts.resample(audio, sr, 16000), 16000)

    def speak(self, r, text: str):
        """Say something in the chosen voice and place. Pass the robot from `with control()` when he should
        speak through his own speaker; with Mac output r may be None."""
        from . import tts
        text = (text or "").strip()
        if not text:
            return
        if S.in_quiet_hours():
            log(f"night mode: not speaking ({text[:60]!r})")
            return
        self.speaking_until = time.time() + 2 + len(text) / 12
        logo = claude_picture(text) if self.connected and not self._face_busy() else None
        spoken = threading.Event()
        try:
            eng, out = self.voice_engine(), self.voice_output()
            if eng == "robot":
                def own_voice(rb):
                    if logo:  # his own voice animates his face, so keep putting the logo back until he's done
                        self._claude_logo(rb, logo, 2.5, until=spoken)
                    rb.behavior.say_text(text)
                if r is None:
                    with self.control() as r2:
                        own_voice(r2)
                else:
                    own_voice(r)
                return
            t0 = time.time()
            audio, sr = self._render(text, eng)
            t_synth = time.time() - t0
            secs = len(audio) / float(sr)
            self.speaking_until = time.time() + secs + 1
            player = None
            mac_done = False
            if logo:
                self._claude_logo(r, logo, max(secs + 0.5, 2.5))
            if out in ("mac", "both"):
                vol = max(0.0, min(2.0, float(S.load()["voice"].get("mac_volume") or 1.0)))
                if out == "mac" and not logo and self.connected and not self._face_busy():
                    threading.Thread(target=lambda: _safe(self.face, "talking", "", secs + 0.3), daemon=True).start()
                if out == "mac" and tts.play_on_mac(audio, sr, vol):
                    mac_done = True  # played in-process, device kept warm between sentences
                else:
                    hi = os.path.join(tempfile.gettempdir(), f"jarvis-{threading.get_ident()}.wav")
                    tts.write_wav(hi, audio, sr)
                    player = subprocess.Popen(["afplay", "-v", f"{vol:.2f}", hi],
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if not mac_done and out in ("vector", "both") and (r is not None or self.connected):
                try:
                    lo = os.path.join(tempfile.gettempdir(), f"vector-say16-{threading.get_ident()}.wav")
                    tts.write_wav(lo, tts.resample(audio, sr, 16000), 16000)
                    vol = max(0, min(100, int(S.load()["voice"].get("volume") or 80)))
                    raw = self.raw
                    self.call(lambda: raw.audio.stream_wav_file(lo, vol), secs + 15, "stream_wav_file")
                except VectorOffline:
                    if player is None:
                        raise
                except Exception as e:  # noqa: BLE001
                    if player is None:
                        self.audio_broken_until = time.time() + 90  # one hiccup (e.g. mid-drive) shouldn't cost 10 min
                        log(f"voice through his speaker failed, using his own voice for 90 s: {e!r}"[:300])
                        (r or self.robot).behavior.say_text(text)
            if player is not None:
                try:
                    player.wait(timeout=secs + 10)
                except subprocess.TimeoutExpired:
                    player.kill()
            log(f"speech timing: voice {t_synth:.2f}s, total {time.time() - t0:.1f}s for {secs:.1f}s of audio ({eng} -> {out})")
        finally:
            spoken.set()
            self.speaking_until = time.time() + 0.6

    def _claude_logo(self, r, picture, seconds: float, until: threading.Event | None = None):
        """Claude's logo (or Duet's) on his face while he talks about Claude, without holding up the voice. r: the robot
        when the caller already holds control (its lock belongs to that thread), else None.
        until: keep re-sending the picture until this is set."""
        def draw():
            img = picture()
            while True:
                if r is None:
                    with self.control(wait=4) as r2:
                        self.put_screen(r2, img, seconds)
                    self.ctl_last = time.time() + seconds  # keep control while it's showing
                else:
                    self.put_screen(r, img, seconds)
                if until is None or until.wait(1.5):
                    return
        threading.Thread(target=lambda: _safe(draw), daemon=True).start()

    def _face_busy(self) -> bool:
        """Don't cover the cards, the camera view or a quiz with the talking face."""
        bj = self.actions.bj if getattr(self, "actions", None) else None
        return bool(self.mirror_on or (bj and bj.active) or (self.quiz and self.quiz.active))

    def announce(self, text: str, icon: str = "check"):
        duet = claude_picture(text) is face_art.duet_logo  # Duet's picture replaces the badge, start to finish
        img = (face_art.duet_logo if duet else face_art.ICONS.get(icon, face_art.check))()
        with self.control() as r:
            self.show(img, 1.4, with_control=r)
            self.speak(r, text)
            self.show(img, 2.0, with_control=r)

    STUCK_FILE = S.DATA_DIR / "stuck_animations.json"

    def find_trigger(self, *keywords: str) -> str | None:
        """First trigger that exists, skipping any that have hung on him before."""
        stuck = self.stuck_anims()
        for k in keywords:
            if k in self.triggers and k not in stuck:
                return k
        for k in keywords:
            for t in self.triggers:
                if k.lower() in t.lower() and t not in stuck:
                    return t
        return None

    def stuck_anims(self) -> set:
        if not hasattr(self, "_stuck"):
            self._stuck = set(_load(self.STUCK_FILE, []))
        return self._stuck

    def note_stuck(self, trig: str):
        self.stuck_anims().add(trig)
        log(f"animation {trig} hung on him; won't use it again")
        try:
            self.STUCK_FILE.write_text(json.dumps(sorted(self._stuck)))
        except OSError:
            pass

    def anim(self, name: str):
        if S.in_quiet_hours():
            raise PermissionError("Night mode: he stays still and silent on his charger until it ends "
                                  "(change the hours in Settings, Quiet hours).")
        trig = name if name in self.triggers else self.find_trigger(name)
        if not trig:
            raise ValueError(f"no animation matching {name!r}")
        if safety()["dock_lock"] and any(w in trig for w in DRIVING_ANIMS):
            raise PermissionError(f"{trig} drives him around; it's blocked while the dock lock is on.")
        with self.control() as r:
            play_trigger(r, trig)
        return trig

    def head(self, deg: float, wait: bool = True):
        if not wait:
            return self._move_later("head", max(-22.0, min(45.0, float(deg))))
        from anki_vector.util import degrees
        with self.control() as r:
            r.behavior.set_head_angle(degrees(max(-22.0, min(45.0, float(deg)))))

    def lift(self, height: float, wait: bool = True):
        if not wait:
            return self._move_later("lift", max(0.0, min(1.0, float(height))))
        with self.control() as r:
            r.behavior.set_lift_height(max(0.0, min(1.0, float(height))), duration=0.6)

    def pose_now(self) -> dict | None:
        """Where his head and lift really are (from his last status message, no extra round trip)."""
        r = self._robot
        if r is None:
            return None
        try:
            import math
            head = math.degrees(r.head_angle_rad)
            lift = (r.lift_height_mm - 32.0) / (92.0 - 32.0)
            return {"head_deg": round(head, 1), "lift": round(max(0.0, min(1.0, lift)), 2),
                    "on_charger": bool(r.status.is_on_charger)}
        except Exception:  # noqa: BLE001
            return None

    def _move_later(self, part: str, value: float):
        self.user_pose_at = time.time()
        return self._move_later2(part, value)

    def _move_later2(self, part: str, value: float):
        """Slider moves from the app: answer at once, and if you drag fast only the latest position is used."""
        self.move_target[part] = value
        if not self.move_busy.get(part):
            self.move_busy[part] = True
            threading.Thread(target=self._move_worker, args=(part,), daemon=True).start()

    def _move_worker(self, part: str):
        try:
            while part in self.move_target:
                v = self.move_target.pop(part)
                try:
                    (self.head if part == "head" else self.lift)(v)
                except Exception as e:  # noqa: BLE001
                    log(f"{part} move failed: {e}")
        finally:
            self.move_busy[part] = False

    def capture(self, high: bool = True) -> bytes:
        r = self.robot
        try:
            img = r.camera.capture_single_image(enable_high_resolution=high)
        except TypeError:
            img = r.camera.capture_single_image()
        buf = io.BytesIO()
        img.raw_image.convert("RGB").save(buf, "JPEG", quality=92)
        return buf.getvalue()

    # ------------------------------------------------------------ sensors & map
    def sensors(self) -> dict:
        r = self.raw
        if r is None:
            raise VectorOffline(f"Vector isn't connected ({self.error})")
        out = {}
        try:
            st = r.status
            out.update(on_charger=bool(st.is_on_charger), cliff=bool(st.is_cliff_detected),
                       picked_up=bool(st.is_picked_up), held=bool(getattr(st, "is_being_held", False)),
                       calm=bool(getattr(st, "is_in_calm_power_mode", False)))
        except Exception:  # noqa: BLE001
            pass
        try:
            p = r.proximity.last_sensor_reading
            out["distance_mm"] = round(p.distance.distance_mm) if p.found_object else None
            out["lift_in_view"] = bool(p.is_lift_in_fov)
        except Exception:  # noqa: BLE001
            out["distance_mm"] = None
        try:
            pose = r.pose
            out["pose"] = {"x": round(pose.position.x), "y": round(pose.position.y),
                           "deg": round(pose.rotation.angle_z.degrees)}
        except Exception:  # noqa: BLE001
            pass
        out["safety_event"] = self.safety_event
        return out

    def map_png(self, px: int = 360) -> bytes:
        """Top-down drawing of Vector's own navigation map: clear floor, obstacles, cliffs, him."""
        from PIL import Image, ImageDraw
        r = self.raw
        if r is None:
            raise VectorOffline("Vector isn't connected")
        grid = r.nav_map.latest_nav_map
        size, cx, cy = grid.size, grid.center.x, grid.center.y
        im = Image.new("RGB", (px, px), (18, 18, 20))
        d = ImageDraw.Draw(im)
        scale = px / size

        def to_px(x, y):
            return (px / 2 + (x - cx) * scale, px / 2 - (y - cy) * scale)

        colors = {"NAV_NODE_CLEAR_OF_CLIFF": (44, 60, 48), "NAV_NODE_CLEAR_OF_OBSTACLE": (34, 44, 40),
                  "NAV_NODE_CLIFF": (255, 69, 58), "NAV_NODE_OBSTACLE_PROXIMITY": (255, 159, 10),
                  "NAV_NODE_OBSTACLE_PROXIMITY_EXPLORED": (255, 159, 10),
                  "NAV_NODE_OBSTACLE_UNRECOGNIZED": (255, 159, 10), "NAV_NODE_OBSTACLE_CUBE": (100, 210, 255),
                  "NAV_NODE_INTERESTING_EDGE": (255, 214, 10)}
        try:
            from anki_vector.messaging import protocol
            namer = protocol.NavNodeContentType.Name
        except Exception:  # noqa: BLE001
            namer = str

        def walk(node):
            kids = getattr(node, "children", None)
            if kids:
                for k in kids:
                    walk(k)
                return
            try:
                name = namer(node.content)
            except Exception:  # noqa: BLE001
                name = str(node.content)
            col = colors.get(name)
            if col:
                x0, y0 = to_px(node.center.x - node.size / 2, node.center.y + node.size / 2)
                x1, y1 = to_px(node.center.x + node.size / 2, node.center.y - node.size / 2)
                d.rectangle([x0, y0, x1, y1], fill=col)
        walk(grid.root_node)
        try:  # Vector: dot + heading
            pose = r.pose
            x, y = to_px(pose.position.x, pose.position.y)
            a = pose.rotation.angle_z.radians
            d.ellipse([x - 7, y - 7, x + 7, y + 7], fill=(47, 214, 201))
            d.line([x, y, x + 18 * math.cos(a), y - 18 * math.sin(a)], fill=(47, 214, 201), width=3)
        except Exception:  # noqa: BLE001
            pass
        # 10 cm scale bar
        bar = 100 * scale
        d.line([10, px - 14, 10 + bar, px - 14], fill=(200, 200, 205), width=2)
        d.text((14 + bar, px - 22), "10 cm", fill=(200, 200, 205))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()

    # ------------------------------------------------------------ driving (safe)
    def drive(self, lw: float, rw: float):
        if safety()["dock_lock"] and (lw or rw) and not getattr(self, "teaching", False):
            raise PermissionError("The dock lock is on: driving is off until his new battery is in.")
        self.drive_cmd = {"lw": max(-220.0, min(220.0, float(lw))), "rw": max(-220.0, min(220.0, float(rw))),
                          "at": time.time()}

    def _drive_loop(self):
        """Applies wheel commands at 10 Hz; stops on watchdog, cliffs and obstacles ahead."""
        applied = (0.0, 0.0)
        holding = False
        while True:
            time.sleep(0.1)
            r = self._robot
            cmd = self.drive_cmd
            want = (cmd["lw"], cmd["rw"]) if time.time() - cmd["at"] < 0.6 else (0.0, 0.0)
            sw = getattr(self, "stuck_watch", None)
            if sw is not None and (sw.recovering or time.time() - sw.last_fire < 3):
                # stuck: the recovery owns the wheels; drop manual driving until you press again
                self.drive_cmd = {"lw": 0.0, "rw": 0.0, "at": 0}
                want = (0.0, 0.0)
            if r is None:
                applied, holding = (0.0, 0.0), False
                continue
            if want != (0.0, 0.0):
                forward = want[0] + want[1] > 0
                try:
                    st = r.status
                    if st.is_cliff_detected and forward:
                        self.safety_event = {"at": time.time(), "why": "edge ahead"}
                        want = (0.0, 0.0)
                    elif forward:
                        p = r.proximity.last_sensor_reading
                        if p.found_object and p.distance.distance_mm < SAFE_STOP_MM:
                            self.safety_event = {"at": time.time(), "why": f"obstacle {p.distance.distance_mm:.0f} mm ahead"}
                            want = (0.0, 0.0)
                except Exception:  # noqa: BLE001
                    pass
            try:
                if want != (0.0, 0.0) and not holding:
                    if self.lock.acquire(timeout=2):
                        try:
                            self.ensure_control()
                            holding = True
                        except Exception:  # noqa: BLE001
                            self.lock.release()
                if want != applied and holding:
                    self.robot.motors.set_wheel_motors(want[0], want[1])
                    applied = want
                if holding and want == (0.0, 0.0) and time.time() - cmd["at"] > 3:
                    self.robot.conn.release_control(timeout=4)
                    holding = False
                    self.lock.release()
            except Exception:  # noqa: BLE001
                if holding:
                    holding = False
                    try:
                        self.lock.release()
                    except RuntimeError:
                        pass
                applied = (0.0, 0.0)

    # ------------------------------------------------------------ desk map upkeep + desk fence
    def desk_changed(self):
        self.desk_objects_for = None  # re-tell his own planner where things are

    # ------------------------------------------------------------ link probe
    def _probe_loop(self):
        """Measured 2026-12-11: after a couple of idle hours the link can go stale (status still flows,
        every action and camera request hangs), so the first command you give fails twice before the
        watchdog reconnects. Every 3 idle minutes, ask for one camera frame (no movement, no sound);
        if that doesn't answer within 6 s, reconnect quietly before you ever notice."""
        while True:
            time.sleep(180)
            try:
                if self._robot is None or time.time() < self.speaking_until or self.returning:
                    continue
                m = getattr(getattr(self, "actions", None), "motion", None)
                if (m and m.busy) or time.time() - self.ctl_last < 60:
                    continue
                if not self.has_control():
                    continue  # (the camera needs control; without it there's nothing of ours to go stale)
                r = self._robot
                f = self.pool.submit(lambda: r.camera.capture_single_image())
                try:
                    f.result(timeout=6)
                    self.link_probe_ok = time.time()
                except FutTimeout:
                    self.mark_dead("link probe: camera didn't answer; fresh connection")
            except VectorOffline:
                pass
            except Exception as e:  # noqa: BLE001
                log(f"link probe: {e.__class__.__name__}")

    # ------------------------------------------------------------ night mode
    def _night_loop(self):
        """Quiet hours (default 9 pm - 9 am): his own sleep sounds (snoring) play even while we hold him
        still, so at night his speaker is muted on the robot itself, and the day volume comes back at the
        end. Checked every 30 s, and again after every reconnect."""
        while True:
            time.sleep(30)
            try:
                self._night_step()
            except Exception as e:  # noqa: BLE001
                if str(e) != getattr(self, "_night_err", ""):
                    log(f"night mode: {e.__class__.__name__}: {e}")
                    self._night_err = str(e)

    def _night_watch(self):
        """Proof for the morning: every 30 s at night, read his own status flags (is he playing an
        animation or a sound, are his motors moving, is he off the charger). Anything seen is logged with
        the time and counted; at 9 am a one-line night report goes in the log."""
        try:
            st = self._robot.status
            flags = {"animating (sound/face/motion)": bool(st.is_animating),
                     "motors moving": bool(st.are_motors_moving or st.are_wheels_moving),
                     "off the charger": not st.is_on_charger}
        except Exception:  # noqa: BLE001
            return
        counts = self.__dict__.setdefault("night_counts", {})
        self.night_samples = getattr(self, "night_samples", 0) + 1
        for k, v in flags.items():
            if v:
                counts[k] = counts.get(k, 0) + 1
                log(f"night watch: {k}")
        m = getattr(getattr(self, "actions", None), "motion", None)
        if flags["off the charger"] and not (m and m.busy) and not self.returning:
            # Night of 2026-12-13 he spent 9:00-9:47 pm off the charger: two quick docking tries at
            # 8:28 pm had failed and he was left there. At night, keep trying every 10 minutes (it's the
            # one movement night mode allows), and let his own go-home behavior run if it starts.
            if time.time() - getattr(self, "night_dock_at", 0) > 600:
                self.night_dock_at = time.time()
                self.home_tries, self.home_asked = 0, True  # (no spoken "put me on it" at night)
                threading.Thread(target=self._return_home, daemon=True).start()
            return
        if (flags["animating (sound/face/motion)"] or flags["motors moving"]) and not (m and m.busy) \
                and not self.returning:
            # he's doing something of his own while we think we hold him: our hold was taken without
            # notice, so take it back right away
            self._reassert_control()
            log("night watch: re-took his body")

    def _settle_head_for_night(self):
        """Just before night mode starts, lower his head to where it rests when he's idle on the charger.
        If the hold is ever lost at night (a restart, a reconnect), his own firmware drops his head to
        that rest position, which is a visible move; settling it before 9 pm means nothing changes then.
        Seen 2026-12-25: a companion restart at 22:55 dropped his head from 32 to -2 degrees."""
        today = datetime.now().strftime("%Y-%m-%d")
        if getattr(self, "head_settled_on", "") == today:
            return
        self.head_settled_on = today
        try:
            from anki_vector.util import degrees
            with self.control(wait=8) as r:
                r.behavior.set_head_angle(degrees(-2))
            log("before night mode: head lowered to its resting angle so nothing moves overnight")
        except Exception as e:  # noqa: BLE001
            log(f"couldn't lower his head before night mode: {e.__class__.__name__}")

    def _night_step(self):
        if self._robot is None:
            return
        night = S.in_quiet_hours()
        if night:
            self._night_watch()
            # Hold his body at normal priority all night: under that his own behaviors (falling asleep,
            # snoring, wandering) can't run. Re-take it if it was lost; if he moves anyway while we hold
            # him and nothing of ours is running, the link has gone stale: reconnect.
            m = getattr(getattr(self, "actions", None), "motion", None)
            busy = bool(m and m.busy) or self.returning
            try:
                st = self._robot.status
                moving = bool(st.are_motors_moving or st.are_wheels_moving)
            except Exception:  # noqa: BLE001
                moving = False
            if moving and not busy and self.has_control() and time.time() - self.ctl_last > 20:
                self.mark_dead("night mode: he moved while held; fresh connection")
                return
            if not self.has_control() and not busy:
                with self.control(wait=10):
                    pass
                log("night mode: holding him (normal priority) so his own behaviors stay off")
        if not night and S.in_quiet_hours(now=datetime.now() + timedelta(minutes=3)):
            self._settle_head_for_night()
        ns = S.load().get("night_state") or {}
        day = int(ns.get("day_volume", 2))
        day = day if 0 <= day <= 4 else 2
        if night and not ns.get("muted"):
            with self.control(wait=10) as r:
                ok = set_robot_volume(r, 0)
            if not ok:
                raise RuntimeError("couldn't turn his volume down; trying again in 30 s")
            S.save({"night_state": {"muted": True, "day_volume": day}})
            log("night mode: volume to lowest")
        elif not night and ns.get("muted"):
            with self.control(wait=10) as r:
                ok = set_robot_volume(r, day)
            if ok:
                S.save({"night_state": {"muted": False, "day_volume": day}})
                log(f"night over: volume back to {VOLUME_NAMES[day]}")
                nw = getattr(self, "night_counts", None) or {}
                n = getattr(self, "night_samples", 0)
                if n < 60:
                    log(f"night report: only {n} checks this night (the Mac was away, asleep or restarted), "
                        "so it can't vouch for the whole night")
                log("night report: " + (", ".join(f"{k} {v}x" for k, v in nw.items()) if nw
                                         else f"on the charger, no animation, no movement in {n} checks"))
                self.night_counts, self.night_samples = {}, 0

    def _keeper_loop(self):
        """Every 20 s, tell the home keeper (if there is one) that this Mac is connected and in charge,
        and which mode/safety settings to enforce if we go quiet. It takes over 75 s after we stop."""
        while True:
            time.sleep(20)
            self.keeper_sync_now()
            self._lost_alarm()

    def _lost_alarm(self):
        """Christmas 2026: for four days neither this Mac nor the home keeper could reach him (his address
        had changed) and nothing told anyone; he ran on his own and wrecked the desk. If the keeper, which
        never leaves home, can't reach him for 10 minutes while we can't either, say so loudly, hourly."""
        ks = getattr(self, "keeper_status", None) or {}
        st = str(ks.get("status") or "")
        home_lost = bool(ks.get("ok")) and ("not reachable" in st or "connect failed" in st)
        if self.connected or not home_lost:
            self._lost_since = None
            return
        now = time.time()
        self._lost_since = getattr(self, "_lost_since", None) or now
        if now - self._lost_since > 600 and now - getattr(self, "_lost_alarm_at", 0) > 3600:
            self._lost_alarm_at = now
            mins = int((now - self._lost_since) / 60)
            log(f"ALARM: nobody can reach Vector for {mins} min (keeper: {ks.get('status')}); he is on his own")
            mac_notify("Vector is on his own",
                       f"Neither this Mac nor the home keeper can reach him ({mins} min). He may leave the "
                       "charger. Check he's on and on Wi-Fi, or switch him off.")

    def keeper_sync_now(self):
        import urllib.request
        last_err = getattr(self, "_keeper_err", "")
        if True:
            try:
                k = S.load().get("keeper") or {}
                url = (k.get("url") or "").rstrip("/")
                if not url:
                    return
                sf = safety()
                body = json.dumps({"mode": "jarvis" if jarvis_mode() else "vector", "token": k.get("token", ""),
                                   "mac_connected": bool(self.connected) and time.time() >= getattr(self, "handed_over_until", 0),
                                   "quiet_hours": S.load().get("quiet_hours"),
                                   "safety": {"dock_lock": bool(sf.get("dock_lock")),
                                              "free_roam": bool(sf.get("free_roam"))}}).encode()
                req = urllib.request.Request(url + "/sync", data=body, method="POST",
                                             headers={"Content-Type": "application/json",
                                                      "X-Keeper-Token": k.get("token", "")})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.keeper_status = json.loads(resp.read() or b"{}")
                    self.keeper_status["at"] = time.time()
                self.keeper_ok_at = time.time()
                self._keeper_err = ""
            except Exception as e:  # noqa: BLE001
                msg = f"{e.__class__.__name__}"
                if msg != last_err:
                    log(f"home keeper unreachable ({msg})")
                self._keeper_err = msg
                self.keeper_status = {"error": msg, "at": time.time()}

    def _desk_loop(self):
        """Keeps the desk map tied to his dock, adds what he finds whenever he drives (even on his own in
        Vector mode), and is the desk fence: if his own wandering heads at an edge, a keep-out zone or
        something on the desk, it takes over, backs him off and turns him away."""
        from . import deskmap
        m = deskmap.get()
        dock_since, last = None, None
        last_save = last_fence = last_seen_charger = 0.0
        self.desk_objects_for = None
        while True:
            time.sleep(0.2)
            r = self._robot
            if r is None or not self.connected:
                last = None
                continue
            now = time.time()
            try:
                st = r.status
                od = deskmap.Map.odom(r)
                held = st.is_picked_up or getattr(st, "is_being_held", False)
                mov = getattr(self.actions, "motion", None)
                busy = bool(mov and mov.busy)
                # 1. on the dock and still: that's the map's origin (this also undoes odometry drift)
                if st.is_on_charger and not held and not getattr(st, "are_wheels_moving", False):
                    dock_since = dock_since or now
                    a = m.anchor
                    if now - dock_since > 2 and not busy and (
                            not a or a[0] != od[0] or math.hypot(a[1] - od[1], a[2] - od[2]) > 3):
                        m.set_anchor(od)
                        m.remember_charger(r)
                        self.desk_objects_for = None
                else:
                    dock_since = None
                # 2. moved by hand: find the dock again by seeing the charger
                if not m.anchored(r) and not held and now - last_seen_charger > 1:
                    last_seen_charger = now
                    if m.anchor_from_charger(r):
                        log("desk map: found my charger, back on the map")
                        self.desk_objects_for = None
                if not m.anchored(r) or held:
                    last = None
                    continue
                # 3. his own planner should know the map too (edges, obstacles, zones)
                key = (od[0], m.scanned_at, len(m.zones), tuple((z["id"], z.get("present")) for z in m.zones))
                if m.scanned and self.desk_objects_for != key and not busy:
                    self.desk_objects_for = key
                    threading.Thread(target=self._sync_desk_objects, daemon=True).start()
                p = m.where(r)
                if st.is_on_charger or busy or p is None:
                    last = p
                    continue
                # 4. learning: floor under him, edges, what the distance sensor sees
                m.mark_floor(p[0], p[1])
                if st.is_cliff_detected:
                    m.mark_edge(*p)
                try:
                    pr = r.proximity.last_sensor_reading
                    if pr is not None and not pr.is_lift_in_fov:
                        m.mark_prox(*p, bool(pr.found_object), float(pr.distance.distance_mm))
                except Exception:  # noqa: BLE001
                    pass
                # 5. the fence (Vector mode: his own driving; Jarvis mode holds him still anyway)
                fwd = last is not None and ((p[0] - last[0]) * math.cos(p[2]) + (p[1] - last[1]) * math.sin(p[2])) > 2
                last = p
                if (fwd and m.scanned and safety().get("desk_fence", True) and self.reserve is None
                        and now - last_fence > 4):
                    why = m.danger(*p)
                    if why:
                        last_fence = now
                        threading.Thread(target=self._fence_turn, args=(why,), daemon=True).start()
            except Exception:  # noqa: BLE001
                continue
            finally:
                if m.dirty and now - last_save > 60 and not (getattr(self.actions, "motion", None) and self.actions.motion.busy):
                    last_save = now
                    try:
                        m.save()
                    except Exception:  # noqa: BLE001
                        pass

    def _fence_turn(self, why: str):
        from anki_vector.util import degrees, distance_mm, speed_mmps
        log(f"desk fence: {why} ahead, turning him away")
        self.safety_event = {"at": time.time(), "why": f"desk fence: {why} ahead"}
        try:
            with self.control(wait=3) as r:
                r.motors.set_wheel_motors(0, 0)
                self.call(lambda: r.behavior.drive_straight(distance_mm(-50), speed_mmps(60), should_play_anim=False),
                          10, "drive_straight")
                self.call(lambda: r.behavior.turn_in_place(degrees(150)), 10, "turn_in_place")
        except Exception as e:  # noqa: BLE001
            log(f"desk fence: couldn't turn him ({e})")

    def _sync_desk_objects(self):
        """Tell his own path planner (used by his wandering, cube pick-ups, docking) about the map, as
        invisible boxes: keep-out zones, obstacles and the desk edges."""
        from anki_vector.util import Pose, degrees
        from . import deskmap
        m = deskmap.get()
        r = self._robot
        if r is None or not m.anchor:
            return
        boxes = [(z["x0"], z["y0"], z["x1"], z["y1"]) for z in m.zones
                 if z.get("kind") == "keepout" or (z.get("kind") == "sometimes" and z.get("present", True))]
        boxes += m.blocks("obstacle", 25) + m.blocks("edge", 30)

        def go():
            r.world.delete_custom_objects(delete_custom_marker_objects=False, delete_fixed_custom_objects=True,
                                          delete_custom_object_archetypes=False)
            n = 0
            for x0, y0, x1, y1 in boxes:
                ox, oy, oth = m.to_odom((x0 + x1) / 2, (y0 + y1) / 2, 0.0)
                r.world.create_custom_fixed_object(Pose(ox, oy, 0, angle_z=degrees(math.degrees(oth))),
                                                   max(10, abs(x1 - x0)), max(10, abs(y1 - y0)), 60)
                n += 1
            return n
        try:
            n = self.call(go, 30, "desk_objects")
            log(f"desk map: told his planner about {n} boxes")
        except Exception as e:  # noqa: BLE001
            log(f"desk map: couldn't add the boxes to his planner ({e.__class__.__name__})")

    def _watch_loop(self):
        """He never wanders the desk on his own (that's how he pushed a frame and fell off): if he's off
        the charger and nobody asked him to be (no task running, nobody driving him for a minute), he's
        sent back. Dock lock: straight away. 'Free roam' in Drive & Camera turns this off."""
        off_since = None
        log("off-charger watch running")
        while True:
            time.sleep(0.5)
            try:
                off_since = self._watch_step(off_since)
            except Exception as e:  # noqa: BLE001  (a half-written settings file once killed this for good)
                log(f"off-charger watch hiccup: {e.__class__.__name__}")
                off_since = None
                time.sleep(2)

    def _watch_step(self, off_since):
        r = self._robot
        sf = safety()
        # Vector mode may play off the dock if you allow it; Jarvis mode never wanders, whatever the setting
        allowed = sf.get("free_roam") and not sf["dock_lock"] and not jarvis_mode() and not S.in_quiet_hours()
        if r is None or self.returning or allowed:
            return None
        st = r.status
        if st.is_on_charger or st.is_picked_up or getattr(st, "is_being_held", False):
            if st.is_on_charger or st.is_picked_up:
                self.home_tries, self.home_asked = 0, False
            return None
        m = getattr(getattr(self, "actions", None), "motion", None)
        now = time.time()
        if (m and m.busy) or now - self.drive_cmd.get("at", 0) < 60:
            return None
        off_since = off_since or now
        wait = 1.0 if sf["dock_lock"] else (60.0 if now - getattr(self, "motion_ended", 0) < 70 else 3.0)
        if now - off_since > wait:
            if not self._may_drive_home():
                return off_since
            threading.Thread(target=self._return_home, daemon=True).start()
            return None
        return off_since

    def _may_drive_home(self) -> bool:
        """Only one program may steer him home at a time (found on the robot: the keeper and this companion
        both docking him at once fought for control and jammed his actions). With a home keeper set up,
        this Mac waits while the keeper reports it is docking him; the keeper backs off whenever this Mac
        takes control (tested on the robot)."""
        k = S.load().get("keeper") or {}
        if not (k.get("url") or "").strip():
            return True
        ks = getattr(self, "keeper_status", None) or {}
        fresh = time.time() - getattr(self, "keeper_ok_at", 0) < 60
        # the keeper is docking him right now: wait. Otherwise this Mac does it (if the keeper can't hear us,
        # it backs off by itself the moment we take control, which is how the two never fight)
        return not (fresh and ks.get("driving"))

    def _return_home(self):
        if getattr(self, "teaching", False):
            return  # you're walking him around the desk: he's off the charger on purpose
        sw = getattr(self, "stuck_watch", None)
        if sw is not None and (sw.recovering or time.time() - sw.last_fire < 30):
            return  # the stuck recovery has him; don't burn a docking try on top of it
        """Back to the dock along the desk map when he knows where he is (his own 'find the charger'
        drives around searching, blind to the map). Two tries, then he stays put and says so, instead of
        searching the desk over and over."""
        from . import deskmap
        self.returning = True
        tries = getattr(self, "home_tries", 0)
        try:
            if tries >= 2:
                if not getattr(self, "home_asked", False):
                    self.home_asked = True
                    log("couldn't find the charger twice: staying put")
                    self.say("I can't find my charger, sir. Please put me on it." if jarvis_mode()
                             else "I can't find my charger. Can you put me on it?")
                return
            self.home_tries = tries + 1
            log("he's off the charger with nothing to do: sending him back")
            started = time.time()
            self.home_cancel = cancel = threading.Event()
            with self.control(wait=5) as r:
                mo = getattr(getattr(self, "actions", None), "motion", None)
                if getattr(self, "halt_at", 0) > started or (mo and mo.busy) or r.status.is_on_charger:
                    self.home_tries = tries  # (a docking command or the user got there first; not a failed try)
                    return
                m = deskmap.get()
                if not m.anchored(r):
                    m.anchor_from_charger(r)
                if m.anchored(r):
                    def regain():
                        self.ensure_control()
                    d = deskmap.Driver(m, r, self.call, cancel, log, self.has_control, regain)
                    deskmap.go_home(m, d, r, self.call, log)
                    if not cancel.is_set() and not r.status.is_on_charger:
                        log("map route didn't get him home: using his own charger search")
                        self._search_dock(r, cancel)
                else:
                    deskmap.prep_dock(r, self.call, log)
                    if not cancel.is_set():
                        self._search_dock(r, cancel)
        except InterruptedError:
            log("return home stopped (stop button)")
            self.home_tries = 2  # don't start again by itself right after being told to stop
            self.home_asked = True
        except Exception as e:  # noqa: BLE001
            log(f"couldn't drive back to the charger ({e})")
        finally:
            self.returning = False

    # ------------------------------------------------------------ scanning
    def scan(self, mode="explain", question="", countdown=True, delay: float = 0) -> dict:
        if self.scanning:
            raise RuntimeError("Already scanning; give it a moment.")
        self.scanning = True
        try:
            if delay:
                time.sleep(min(float(delay), 10))
            with self.control() as r:
                from anki_vector.util import degrees
                r.behavior.set_head_angle(degrees(10))
                if countdown:
                    self.speak(r, "Hold it up in front of me. Three, two, one.")
                self.show(face_art.camera(), 0.8, with_control=r)
            jpeg = self.capture()
            try:
                with self.control(wait=4) as r:
                    t = self.find_trigger("KnowledgeGraphSearchingGetIn")
                    if t:
                        play_trigger(r, t)
            except Exception:  # noqa: BLE001
                pass
            # No control held while the AI thinks: Vector stays fully usable.
            res = vision.ask(jpeg, mode, question)
            res = vision.save(jpeg, res)
            mac_notify("Vector scanned it", res["say"])
            try:
                with self.control() as r:
                    t = self.find_trigger("KnowledgeGraphSearchingGetOutSuccess")
                    if t:
                        play_trigger(r, t)
                    self.show(face_art.check(), 1.2, with_control=r)
                    self.speak(r, res["say"])
            except Exception:  # noqa: BLE001
                pass
            log(f"scan {mode}: {res['say']}")
            return res
        except Exception as e:  # noqa: BLE001
            log(f"scan failed: {e}")
            try:
                t = self.find_trigger("KnowledgeGraphSearchingFail")
                if t:
                    self.anim(t)
                self.say("Sorry, I couldn't scan that." + (" " + str(e)[:120] if "vision AI" in str(e) else ""))
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            self.scanning = False

    # ------------------------------------------------------------ focus timer
    def start_focus(self, minutes: int | None = None, goal: str = ""):
        minutes = max(1, int(minutes or prefs()["focus_minutes"]))
        self.focus_id += 1
        fid = self.focus_id
        self.focus = {"end": time.time() + minutes * 60, "total": minutes, "id": fid, "goal": goal.strip(),
                      "start": time.time()}
        threading.Thread(target=self._focus_loop, args=(fid, minutes), daemon=True).start()
        self._save_focus()
        return {k: v for k, v in self.focus.items() if k != "id"}

    FOCUS_FILE = S.DATA_DIR / "focus.json"

    def _save_focus(self):
        try:
            f = self.focus
            self.FOCUS_FILE.write_text(json.dumps({k: v for k, v in f.items() if k != "id"} if f else {}))
        except OSError:
            pass

    def resume_focus(self):
        """A restart (update, crash, Mac sleep) shouldn't lose a study session that's still running."""
        f = _load(self.FOCUS_FILE, {})
        left = f.get("end", 0) - time.time()
        if left > 30:
            self.focus_id += 1
            fid = self.focus_id
            self.focus = {**f, "id": fid, "resumed": True}
            threading.Thread(target=self._focus_loop, args=(fid, int(f.get("total", 25))), daemon=True).start()
            log(f"resumed a focus timer with {int(left // 60)} min left")

    def stop_focus(self):
        f = self.focus
        if f:
            done = (time.time() - f["start"]) / 60
            if done >= 5:
                log_study(int(done), f.get("goal", ""), finished=False)
        self.focus = None
        self.focus_id += 1
        self._save_focus()

    def _focus_loop(self, fid: int, total: int):
        goal = (self.focus or {}).get("goal", "")
        jarvis = S.load().get("persona", {}).get("style") == "jarvis"
        try:
            if (self.focus or {}).get("resumed"):
                raise StopIteration  # picked up after a restart: no new announcement
            with self.control() as r:
                self.show(face_art.timer(total, total), 3, with_control=r)
                self.speak(r, f"{total} minutes on {goal}. Go get it." if goal else f"{total} minute focus timer. Go get it.")
        except StopIteration:
            pass
        except Exception as e:  # noqa: BLE001
            log(f"focus start display failed: {e}")
        shown = total
        halfway_said = total < 10
        while self.focus and self.focus["id"] == fid:
            left = self.focus["end"] - time.time()
            if left <= 0:
                break
            mins = int((left + 59) // 60)
            frac = left / (total * 60)
            color = "green" if frac > 0.5 else "yellow" if frac > 0.2 else "red"
            if self.cube_connected and color != getattr(self, "_cube_shown", None):
                self._cube_shown = color
                self.cube_color(color)
            if not halfway_said and left <= total * 30:
                halfway_said = True
                line = (f"Halfway there{', sir' if jarvis else ''}. " +
                        (f"How's {goal} going? " if goal else "") + "Keep it up.")
                threading.Thread(target=lambda: _quiet(self.say, line), daemon=True).start()
            if prefs()["focus_checkins"] and mins % 5 == 0 and mins != shown:
                shown = mins
                try:
                    self.show(face_art.timer(mins, total), 3)
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(1)
        self._cube_shown = None
        if not (self.focus and self.focus["id"] == fid):
            return
        self.focus = None
        self._save_focus()
        if self.cube_connected:
            threading.Thread(target=self._cube_celebrate, daemon=True).start()
        for attempt in range(3):  # Wi-Fi blips shouldn't eat the end of a timer
            try:
                with self.control() as r:
                    for name in ("TimerRing", "BlackJack_VictorWin"):
                        trig = self.find_trigger(name)
                        if trig:
                            play_trigger(r, trig)
                    self.show(face_art.check(), 2, with_control=r)
                    today = log_study(total, goal, finished=True)
                    self.speak(r, f"Time's up{', sir' if jarvis else ' ' + OWNER}! {total} minute{'s' if total != 1 else ''} "
                                  + (f"on {goal} " if goal else "") + f"done. That's {today} minute{'s' if today != 1 else ''} today. "
                                  + ("Did you finish it? " if goal else "") + "Take a five minute break.")
                break
            except Exception as e:  # noqa: BLE001
                log(f"focus end attempt {attempt + 1} failed: {e}")
                time.sleep(6)
        mac_notify("Focus timer done", f"{total} minutes. Take a break.")

    def _cube_celebrate(self):
        for _ in range(4):
            self.cube_color("white")
            time.sleep(0.4)
            self.cube_color(None)
            time.sleep(0.3)

    # ------------------------------------------------------------ petting
    def _pet_loop(self):
        touching_since = None
        while True:
            time.sleep(0.15)
            r = self._robot
            if r is None or not prefs()["pet_hearts"] or jarvis_mode():
                touching_since = None
                continue
            try:
                touched = r.touch.last_sensor_reading.is_being_touched
            except Exception:  # noqa: BLE001
                continue
            now = time.time()
            if not touched:
                touching_since = None
                continue
            touching_since = touching_since or now
            if now - touching_since > 1.3 and now - self.last_pet > 25 and not self.scanning and not self.focus:
                self.last_pet = now
                threading.Thread(target=self._pet_reaction, daemon=True).start()

    def _pet_reaction(self):
        try:
            with self.control(wait=3) as r:
                for s in (0.8, 1.0, 1.1, 1.0):
                    self.show(face_art.heart(s), 0.35, with_control=r)
                trig = self.find_trigger("PettingLevel4", "PettingLevel3", "Feedback_GoodRobot")
                if trig:
                    play_trigger(r, trig)
            log("pet: hearts")
        except Exception as e:  # noqa: BLE001
            log(f"pet reaction skipped: {e}")

    # ------------------------------------------------------------ hearing + network stats
    def _on_wake_word(self, robot, event_type, event, *a):
        try:
            if getattr(event, "WhichOneof", None) and event.WhichOneof("wake_word_type") == "wake_word_end":
                return
        except Exception:  # noqa: BLE001
            pass
        self.stats["wake_words"] = [t for t in self.stats["wake_words"] if time.time() - t < 86400] + [time.time()]

    def _on_intent(self, robot, event_type, event, *a):
        name = str(getattr(event, "intent_id", "") or getattr(event, "intent", "") or "")
        self.stats["intents"] = (self.stats["intents"] + [(time.time(), name)])[-50:]

    def stats_summary(self) -> dict:
        now = time.time()
        drops = [t for t in self.stats["drops"] if now - t < 86400]
        wakes = [t for t in self.stats["wake_words"] if now - t < 86400]
        hour = [t for t in drops if now - t < 3600]
        verdict = ("Connection looks steady." if not hour else
                   f"He dropped off Wi-Fi {len(hour)} time{'s' if len(hour) != 1 else ''} in the last hour. "
                   "Move his charger closer to the router, or run WirePod on a wired computer.")
        return {"connected": self.connected, "drops_24h": len(drops), "drops_1h": len(hour),
                "last_drops": [datetime.fromtimestamp(t).strftime("%-I:%M %p") for t in drops[-6:]],
                "wake_words_24h": len(wakes),
                "last_wake": datetime.fromtimestamp(wakes[-1]).strftime("%-I:%M:%S %p") if wakes else None,
                "cube": self.cube_connected, "cube_taps": self.stats["taps"],
                "voice": self.voice_engine(), "verdict": verdict,
                "uptime_min": int((now - self.stats["since"]) / 60)}

    # ------------------------------------------------------------ cube as a desk button
    def _connect_cube(self):
        if not prefs().get("cube_button", True) or self.cube_connected:
            return
        if time.time() < getattr(self, "cube_retry_at", 0):
            return  # a failed Bluetooth search also slows his Wi-Fi, so don't retry on every reconnect
        time.sleep(8)
        m = getattr(getattr(self, "actions", None), "motion", None)
        if (m and m.busy) or S.in_quiet_hours():
            # a Bluetooth search during a task took control away mid-pick-up (tested 2026-12-11)
            self.cube_retry_at = time.time() + 120
            return
        try:
            raw = self.raw
            with self.control(wait=6):
                pass  # just make sure we hold control; don't block every other command during the search
            try:
                self.cube_pool.submit(raw.world.connect_cube).result(timeout=25)
            finally:
                # tested 2026-12-14: right after a cube connection his next commands hung 8 s each
                # (the same silent loss of control); make the next command re-ask for his body
                self.last_action_ok = 0
            cube = raw.world.connected_light_cube
            self.cube_connected = bool(cube and cube.is_connected)
            if self.cube_connected:
                log("cube connected: tap = focus timer, double tap = status report")
                self.cube_color("blue", 2)
        except Exception as e:  # noqa: BLE001
            self.cube_retry_at = time.time() + 600
            log(f"cube not connected ({e.__class__.__name__}); will try again in 10 min (or tap Connect on the Desk Guard & Cube page)")

    def cube_color(self, color: str | None, seconds: float = 0):
        """Light the cube: green/yellow/red/blue/white, or None for off."""
        try:
            from anki_vector import lights
            cube = self.raw.world.connected_light_cube if self.raw else None
            if not cube or not cube.is_connected:
                return
            if color is None:
                self.cube_pool.submit(cube.set_lights_off).result(timeout=8)
            else:
                light = getattr(lights, f"{color}_light", lights.white_light)
                self.cube_pool.submit(cube.set_lights, light).result(timeout=8)
                if seconds:
                    threading.Timer(seconds, lambda: self.cube_color(None) if not self.focus else None).start()
        except Exception:  # noqa: BLE001
            pass

    def _on_cube_tap(self, robot, event_type, event, *a):
        now = time.time()
        m = getattr(self.actions, "motion", None)
        if (m and m.busy) or now < getattr(self, "cube_handled_until", 0):
            return  # he's carrying or rolling the cube himself: those bumps aren't you tapping it
        if self._taps and now - self._taps[-1] < 0.25:
            return  # one physical tap often reports twice
        self._taps.append(now)
        self.stats["taps"] += 1
        if len(self._taps) == 1:
            threading.Thread(target=self._resolve_taps, daemon=True).start()

    def _resolve_taps(self):
        time.sleep(0.8)
        taps, self._taps = len(self._taps), []
        try:
            if self.actions.bj and self.actions.bj.active:  # in a game: tap = hit, double tap = stand
                self.actions.run("bj_stand" if taps >= 2 else "bj_hit")
                return
            if taps >= 2:
                from .brain import status_report
                self.say(status_report())
            elif self.focus:
                left = int((self.focus["end"] - time.time() + 59) // 60)
                self.stop_focus()
                self.cube_color(None)
                self.say(f"Focus timer stopped with {left} minute{'s' if left != 1 else ''} left.")
            else:
                self.start_focus()
        except Exception as e:  # noqa: BLE001
            log(f"cube tap action failed: {e}")

    # ------------------------------------------------------------ desk guard
    def start_guard(self) -> dict:
        if self.guard:
            return self.guard_info()
        self.guard = {"since": time.time(), "events": [], "id": int(time.time())}
        threading.Thread(target=self._guard_loop, args=(self.guard["id"],), daemon=True).start()
        try:
            from anki_vector.util import degrees
            jarvis = S.load().get("persona", {}).get("style") == "jarvis"
            with self.control(wait=5) as r:
                r.behavior.set_head_angle(degrees(8))
                self.show(face_art.text("GUARD ON"), 1.5, with_control=r)
                self.speak(r, "Desk guard on. I'll keep watch, sir." if jarvis else "Guard mode on. I'll watch your desk.")
        except Exception as e:  # noqa: BLE001
            log(f"guard start announce skipped: {e}")
        log("desk guard on")
        return self.guard_info()

    def stop_guard(self, report: bool = False) -> dict:
        g, self.guard = self.guard, None
        if not g:
            return {"on": False}
        n = len(g["events"])
        log(f"desk guard off ({n} events)")
        if report:
            jarvis = S.load().get("persona", {}).get("style") == "jarvis"
            if n == 0:
                msg = "Welcome back, sir. All quiet while you were away." if jarvis else f"Welcome back {OWNER}! All quiet while you were gone."
            else:
                first = datetime.fromtimestamp(g["events"][0]["at"]).strftime("%-I:%M")
                msg = (f"Welcome back{', sir' if jarvis else ' ' + OWNER}. I saw movement at your desk {n} "
                       f"time{'s' if n != 1 else ''}, first at {first}. The photos are in the app.")
            try:
                self.say(msg)
            except Exception:  # noqa: BLE001
                pass
        return {"on": False, "events": g["events"]}

    def guard_info(self) -> dict:
        g = self.guard
        return {"on": bool(g), "since": g["since"] if g else None, "events": g["events"][-20:] if g else []}

    GUARD_DIR = S.DATA_DIR / "guard"

    def _guard_loop(self, gid: int):
        from PIL import Image, ImageChops, ImageStat
        prev, last_alert, fails = None, 0.0, 0
        while self.guard and self.guard["id"] == gid:
            time.sleep(1.5)
            g = self.guard
            if not g or g["id"] != gid:
                return
            if time.time() - g["since"] > 12 * 3600:
                log("desk guard: 12 hours up, turning it off")
                self.stop_guard()
                return
            if fails >= 3:
                log("desk guard paused: his camera isn't answering (he may be asleep)")
                mac_notify("Vector desk guard", "Paused: his camera stopped answering. Turn it on again from the app.")
                self.stop_guard()
                return
            if not self.connected or time.time() < self.speaking_until:
                prev = None
                continue
            raw = self.raw
            try:
                st = raw.status
                if getattr(st, "are_motors_moving", False) or getattr(st, "is_animating", False):
                    prev = None  # he's moving his own head: not an intruder
                    continue
                img = self.call(lambda: raw.camera.capture_single_image().raw_image, 8, "guard_capture",
                                kill_link=False)
                fails = 0
            except VectorOffline:
                fails += 1
                prev = None
                continue
            except Exception:  # noqa: BLE001
                prev = None
                continue
            small = img.convert("L").resize((64, 36))
            if prev is not None:
                diff = ImageStat.Stat(ImageChops.difference(small, prev)).mean[0]
                if diff > 10 and time.time() - last_alert > 20:
                    last_alert = time.time()
                    ev = {"at": time.time(), "kind": "motion", "score": round(diff, 1), "photo": None}
                    if S.load()["guard"].get("save_photos", True):
                        self.GUARD_DIR.mkdir(parents=True, exist_ok=True)
                        name = datetime.now().strftime("%Y%m%d-%H%M%S") + ".jpg"
                        img.convert("RGB").save(self.GUARD_DIR / name, quality=85)
                        ev["photo"] = name
                    if self.guard and self.guard["id"] == gid:
                        self.guard["events"].append(ev)
                    log(f"guard: movement (score {diff:.0f})")
                    if S.load()["guard"].get("notify", True):
                        mac_notify("Vector desk guard", f"Movement at your desk at {datetime.now():%-I:%M %p}")
            prev = small

    # ------------------------------------------------------------ greetings
    def _on_face(self, robot, event_type, event, *a):
        try:
            name = (getattr(event, "name", "") or "").strip()
        except Exception:  # noqa: BLE001
            return
        if time.time() < self.still_paused_until and not (self.actions.bj and self.actions.bj.active) \
                and not (self.quiz and self.quiz.active):
            return  # one of his own behaviors is running (e.g. learning a face): don't talk over it
        self._presence()
        if self.guard and name.lower() == OWNER.lower():
            self.last_greet[name] = time.time()
            threading.Thread(target=self.stop_guard, args=(True,), daemon=True).start()
            return
        if not name or not prefs()["greetings"] or self.scanning or self.focus:
            return
        now = time.time()
        if now - self.last_greet.get(name, 0) < 4 * 3600:
            return
        self.last_greet[name] = now
        threading.Thread(target=self._greet, args=(name,), daemon=True).start()

    def _presence(self):
        """Seeing a face at the desk = you're there. Long stretches get a stand-up reminder; late nights a nudge."""
        now = time.time()
        p = self.presence
        if now - p["last"] > 600:  # away 10+ minutes: a new sitting starts
            p["since"] = now
        p["last"] = now
        c = prefs()
        busy = (self.focus or (self.quiz and self.quiz.active) or (self.actions.bj and self.actions.bj.active)
                or now < self.speaking_until or self.guard or S.in_quiet_hours())
        if busy:
            return
        jarvis = S.load().get("persona", {}).get("style") == "jarvis"
        mins = int(c.get("stretch_minutes", 50))
        if c.get("stretch_reminders", True) and now - p["since"] > mins * 60 and now - p["reminded"] > mins * 60:
            p["reminded"] = now
            msg = (f"You've been at your desk for {mins} minutes{', sir' if jarvis else ''}. "
                   "Stand up, stretch, and grab some water.")
            threading.Thread(target=lambda: _quiet(self.say, msg), daemon=True).start()
            log("stretch reminder")
            return
        hour = datetime.now().hour
        if c.get("bedtime_nudge", True) and (hour >= 23 or hour < 4) and p.get("nudged") != datetime.now().date():
            p["nudged"] = datetime.now().date()
            msg = ("It's getting late, sir. Shall we wrap up for tonight?" if jarvis
                   else "It's getting late. Maybe wrap up soon so you're fresh tomorrow?")
            threading.Thread(target=lambda: _quiet(self.say, msg), daemon=True).start()

    def greeting_text(self, name: str) -> str:
        now = datetime.now()
        is_owner = name.lower() == OWNER.lower()
        if is_owner and prefs()["morning_briefing"] and 5 <= now.hour < 11 and self.briefed_on != now.date():
            self.briefed_on = now.date()
            from .brain import briefing
            return briefing()
        style = S.load().get("persona", {}).get("style", "vector")
        if is_owner and style == "jarvis":
            return "Welcome back, sir." + (" Shall I start a focus timer?" if 17 <= now.hour < 23 else "")
        if 17 <= now.hour < 23:
            return f"Welcome back {name}!" + (" Want me to start a focus timer?" if is_owner else "")
        return f"Hi {name}!"

    def _greet(self, name: str):
        try:
            text = self.greeting_text(name)
            with self.control(wait=4) as r:
                trig = self.find_trigger("GreetAfterLongTime", "OnboardingReactToFaceHappy", "ReactToGreeting")
                if trig and len(text) < 40:
                    play_trigger(r, trig)
                self.speak(r, text)
            log(f"greet {name}: {text}")
        except Exception as e:  # noqa: BLE001
            log(f"greet skipped: {e}")


# animations that drive him off the charger (blocked while the dock lock is on)
DRIVING_ANIMS = ("Drive", "Explore", "Pounce", "Wheelie", "FetchCube", "RollBlock", "PickupCube",
                 "ComeHere", "PlaceCube", "DanceBeat", "BumpObject")


def _load(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return default


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


REMINDERS_FILE = S.DATA_DIR / "reminders.json"


class Reminders:
    """Spoken reminders and timers ('remind me to email Mr. K in 20 minutes', 'set a timer for 10 minutes').
    Saved to disk so a restart doesn't lose them. Also gives a heads-up in the evening about Canvas work due
    tomorrow (once a day, off in quiet hours)."""

    def __init__(self, comp: "Companion"):
        self.c = comp
        self.items = _load(REMINDERS_FILE, [])
        self.lock = threading.Lock()
        self.nudged_on = None
        threading.Thread(target=self._loop, daemon=True).start()

    def _save(self):
        try:
            REMINDERS_FILE.write_text(json.dumps(self.items))
        except OSError:
            pass

    def add(self, text: str, at: float) -> dict:
        r = {"id": int(time.time() * 1000), "text": text.strip()[:200], "at": float(at)}
        with self.lock:
            self.items = sorted(self.items + [r], key=lambda x: x["at"])
            self._save()
        log(f"reminder set for {datetime.fromtimestamp(at):%a %-I:%M %p}: {r['text']}")
        return r

    def clear(self):
        with self.lock:
            self.items = []
            self._save()

    def _loop(self):
        while True:
            time.sleep(5)
            now = time.time()
            with self.lock:
                due = [r for r in self.items if r["at"] <= now]
                if due:
                    self.items = [r for r in self.items if r["at"] > now]
                    self._save()
            for r in due:
                self._fire(r)
            try:
                self._evening_heads_up()
            except Exception as e:  # noqa: BLE001
                log(f"heads-up skipped: {e}")

    def _fire(self, r: dict):
        jarvis = S.load().get("persona", {}).get("style") == "jarvis"
        text = r["text"]
        msg = (f"{text}, sir." if text.lower().startswith("timer") else f"Reminder{', sir' if jarvis else ''}: {text}.")
        mac_notify("Jarvis" if jarvis else "Vector", msg)
        late = time.time() - r["at"] > 600  # Mac was asleep: say it happened, don't pretend it's on time
        try:
            self.c.announce(("Earlier: " if late else "") + msg, "check")
        except Exception:  # noqa: BLE001
            _quiet(self.c.say, msg)

    def _evening_heads_up(self):
        c = prefs()
        if not c.get("due_heads_up", True) or S.in_quiet_hours():
            return
        now = datetime.now()
        at = str(c.get("due_heads_up_at", "19:30"))
        hh, mm = (int(x) for x in at.split(":"))
        if self.nudged_on == now.date() or (now.hour, now.minute) < (hh, mm) or now.hour >= 22:
            return
        self.nudged_on = now.date()
        from . import canvas
        if not canvas.connected():
            return
        tomorrow = canvas.now().date() + timedelta(days=1)
        items = [i for i in canvas.upcoming(2) if not i["done"] and not i.get("overdue") and i["due"].date() == tomorrow]
        if not items:
            return
        jarvis = S.load().get("persona", {}).get("style") == "jarvis"
        names = "; ".join(canvas._clean_title(i["title"]) for i in items[:3])
        msg = (f"A heads-up{', sir' if jarvis else ''}: due tomorrow on Canvas, {names}."
               + (f" Plus {len(items) - 3} more." if len(items) > 3 else ""))
        log("evening Canvas heads-up")
        mac_notify("Due tomorrow", names)
        _quiet(self.c.say, msg)


def upcoming_reminders(days: int = 3) -> list[str]:
    """Memory notes that mention today, tomorrow, or a weekday/date in the next few days."""
    out = []
    today = datetime.now().date()
    soon = {(today + timedelta(d)) for d in range(days + 1)}
    names = {WEEKDAYS[d.weekday()] for d in soon} | {"today", "tomorrow"}
    for m in _load(S.DATA_DIR / "memory.json", []):
        t = m.get("text", "")
        low = t.lower()
        if any(w in low for w in names) or any(d.strftime("%b %-d").lower() in low for d in soon):
            out.append(t)
    return out


COMP: Companion = None  # created in main()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "http://127.0.0.1:47800")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}") if n else {}
        except ValueError:
            return {}

    def _err(self, e: Exception):
        code = 423 if isinstance(e, PermissionError) else 503
        return self._send(code, {"ok": False, "error": str(e), "offline": isinstance(e, VectorOffline)})

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path == "/health":
                f = COMP.focus
                return self._send(200, {"connected": COMP.connected, "serial": COMP.serial, "error": COMP.error,
                                        "scanning": COMP.scanning, "triggers": len(COMP.triggers),
                                        "focus": {"left_s": int(f["end"] - time.time()), "total": f["total"], "goal": f.get("goal", "")} if f else None,
                                        "mirror": COMP.mirror_on, "holding_still": COMP.reserve is not None,
                                        "quiz": bool(COMP.quiz and COMP.quiz.active),
                                        "quiz_state": ({"q": COMP.quiz.i + 1, "of": len(COMP.quiz.qs), "score": COMP.quiz.score,
                                                        "topic": COMP.quiz.topic} if COMP.quiz and COMP.quiz.active else None),
                                        "blackjack": bool(COMP.actions.bj and COMP.actions.bj.active),
                                        "game": COMP.actions.bj.state() if COMP.actions.bj else None,
                                        "prefs": prefs(), "safety": safety(), "guard": bool(COMP.guard),
                                        "speaking": time.time() < COMP.speaking_until, "voice": COMP.voice_engine(),
                                        "cube": COMP.cube_connected, "pose": COMP.pose_now(),
                                        "mode": "jarvis" if jarvis_mode() else "vector",
                                        "keeper": getattr(COMP, "keeper_status", None),
                                        "stuck": {"recovering": bool(getattr(getattr(COMP, "stuck_watch", None),
                                                                              "recovering", False)),
                                                  "last": getattr(getattr(COMP, "stuck_watch", None),
                                                                  "last_fire", 0)},
                                        "busy": (COMP.actions.motion.busy if getattr(COMP.actions, "motion", None) else None)})
            if u.path == "/reminders":
                return self._send(200, {"reminders": COMP.reminders.items})
            if u.path == "/stats":
                return self._send(200, COMP.stats_summary())
            if u.path == "/guard":
                return self._send(200, COMP.guard_info())
            if u.path.startswith("/guard_photo/"):
                return self._send(200, (Companion.GUARD_DIR / os.path.basename(u.path)).read_bytes(), "image/jpeg")
            if u.path == "/sensors":
                return self._send(200, COMP.sensors())
            if u.path in ("/enrolled_faces", "/robot_photos", "/robot_photo"):
                # straight from our own link, for when wire-pod can't reach him (stale address, or macOS
                # blocking WirePod from the local network): the app falls back to these
                if not COMP.connected or COMP._robot is None:
                    return self._send(503, {"error": "not connected"})
                rb = COMP._robot
                if u.path == "/enrolled_faces":
                    res = COMP.call(lambda: rb.faces.request_enrolled_names(), 8, "enrolled_names")
                    return self._send(200, [{"face_id": int(f.face_id), "name": f.name} for f in res.faces])
                if u.path == "/robot_photos":
                    res = COMP.call(lambda: rb.photos.load_photo_info(), 8, "photo_info")
                    return self._send(200, [int(p.photo_id) for p in res.photo_infos])
                q = urllib.parse.parse_qs(u.query)
                pid = int((q.get("id") or ["0"])[0])
                thumb = (q.get("thumb") or [""])[0] not in ("", "0")
                fn = (lambda: rb.photos.get_thumbnail(pid)) if thumb else (lambda: rb.photos.get_photo(pid))
                res = COMP.call(fn, 15, "photo")
                return self._send(200, bytes(res.image), "image/jpeg")
            if u.path == "/battery":
                # straight from our own link, so the app still shows him when wire-pod has an old address
                if not COMP.connected or COMP._robot is None:
                    return self._send(503, {"error": "not connected"})
                rb = COMP._robot
                b = COMP.call(lambda: rb.get_battery_state(), 5, "battery_state")
                ip = ""
                try:
                    from . import sdk_setup
                    ip = sdk_setup.current_ip(COMP.serial) or ""
                except Exception:  # noqa: BLE001
                    pass
                return self._send(200, {"battery_level": int(b.battery_level), "battery_volts": float(b.battery_volts),
                                        "is_charging": bool(b.is_charging),
                                        "is_on_charger_platform": bool(b.is_on_charger_platform), "ip": ip})
            if u.path == "/deskmap":
                from . import deskmap
                return self._send(200, deskmap.get().view(COMP._robot if COMP.connected else None))
            if u.path == "/map.png":
                png = None
                if time.time() - getattr(COMP, "map_failed_at", 0) > 120:  # don't ask him every 3 s when there's no map
                    try:
                        png = COMP.call(COMP.map_png, 4, "map")
                    except Exception:  # noqa: BLE001  (no map until he drives around)
                        COMP.map_failed_at = time.time()
                png = png or _no_map_png()
                return self._send(200, png, "image/png")
            if u.path == "/capture":
                high = urllib.parse.parse_qs(u.query).get("low") is None
                return self._send(200, COMP.call(lambda: COMP.capture(high), 15 if high else 8, "capture"), "image/jpeg")
            if u.path == "/anims":
                lock = safety()["dock_lock"]
                return self._send(200, [t for t in COMP.triggers if not (lock and any(w in t for w in DRIVING_ANIMS))])
            if u.path == "/scans":
                return self._send(200, vision.history())
            if u.path.startswith("/scan_image/"):
                sid = os.path.basename(u.path)
                return self._send(200, (vision.SCANS / f"{sid}.jpg").read_bytes(), "image/jpeg")
            return self._send(404, {"error": "not found"})
        except Exception as e:  # noqa: BLE001
            return self._err(e)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        b = self._body()
        if u.path in NIGHT_BLOCKED and S.in_quiet_hours():
            return self._send(423, {"ok": False, "error": "Night mode: he stays still and silent on his charger "
                                                           "until it ends (Settings, Night mode)."})
        try:
            if u.path == "/heads_up":
                # Claude is asking Rushil to approve something: a Mac notification always, and Vector
                # says it out loud in the daytime only (night mode keeps him silent).
                what = str(b.get("text", "Claude needs your OK on something."))[:200]
                mac_notify("Claude needs your OK", what)
                spoken = False
                if not S.in_quiet_hours():
                    threading.Thread(target=lambda: _safe(COMP.announce, "Claude needs your OK. " + what, "ai_input"),
                                     daemon=True).start()
                    spoken = True
                log(f"heads-up from Claude: {what!r} (spoken={spoken})")
                return self._send(200, {"ok": True, "spoken": spoken})
            if u.path == "/say":
                COMP.say(str(b.get("text", ""))[:400])
            elif u.path == "/face":
                if not prefs()["face_icons"] and b.get("source") == "notify":
                    return self._send(200, {"ok": True, "skipped": True})
                COMP.face(b.get("icon", ""), b.get("text", ""), float(b.get("seconds", 3)))
            elif u.path == "/hud":
                lines = [(str(t)[:22], tuple(c)) for t, c in b.get("lines", [])][:4]
                threading.Thread(target=lambda: _safe(COMP.show, face_art.status(lines), float(b.get("seconds", 6))),
                                 daemon=True).start()
            elif u.path == "/announce":
                COMP.announce(str(b.get("text", ""))[:400], b.get("icon", "check"))
            elif u.path == "/head":
                COMP.head(b.get("deg", 10), wait=bool(b.get("wait", False)))
            elif u.path == "/lift":
                COMP.lift(b.get("height", 0), wait=bool(b.get("wait", False)))
            elif u.path == "/drive":
                COMP.drive(b.get("lw", 0), b.get("rw", 0))
            elif u.path == "/stop":
                if COMP.drive_cmd.get("lw") or COMP.drive_cmd.get("rw"):
                    COMP.drive_cmd = {"lw": 0.0, "rw": 0.0, "at": time.time()}
                if b.get("all"):
                    if getattr(COMP.actions, "motion", None):
                        COMP.actions.motion.stop()
                    COMP.halt()  # also ends a return-home trip and anything still running on the robot
            elif u.path == "/deskmap":
                from . import deskmap
                m, op = deskmap.get(), b.get("op")
                if op == "zone":
                    z = m.add_zone(b.get("zone") or {})
                    COMP.desk_changed()
                    return self._send(200, {"ok": True, "zone": z})
                if op in ("teach_start", "teach_stop"):
                    return self._send(200, COMP.teach(op == "teach_start"))
                if op == "zone_delete":
                    m.remove_zone(str(b.get("id")))
                elif op == "present_name":
                    n = m.set_present(str(b.get("name", "")), bool(b.get("present")))
                    COMP.desk_changed()
                    return self._send(200, {"ok": True, "changed": n})
                elif op == "present":
                    for z in m.zones:
                        if z["id"] == b.get("id"):
                            z["present"] = bool(b.get("present"))
                    m.save()
                elif op == "clear":
                    with m.lock:
                        m.clear_layers()
                        m.scanned_at = 0
                        if not b.get("keep_zones", True):
                            m.zones = []
                        m.save()
                else:
                    return self._send(400, {"error": "unknown op"})
                COMP.desk_changed()
            elif u.path == "/dock":
                with COMP.control() as r:
                    r.behavior.drive_on_charger()
            elif u.path == "/anim":
                return self._send(200, {"ok": True, "played": COMP.anim(str(b.get("name", "")))})
            elif u.path == "/scan":
                args = (b.get("mode", "explain"), b.get("question", ""), b.get("countdown", True), b.get("delay", 0))
                if b.get("async"):
                    threading.Thread(target=lambda: _safe(COMP.scan, *args), daemon=True).start()
                    return self._send(200, {"ok": True, "started": True})
                return self._send(200, {"ok": True, "result": COMP.scan(*args)})
            elif u.path == "/focus":
                if b.get("stop"):
                    COMP.stop_focus()
                    return self._send(200, {"ok": True})
                return self._send(200, {"ok": True, "focus": COMP.start_focus(b.get("minutes"), str(b.get("goal", "")))})
            elif u.path == "/greet_test":
                return self._send(200, {"ok": True, "text": COMP.greeting_text(OWNER)})
            elif u.path == "/guard":
                info = COMP.start_guard() if b.get("on", True) else COMP.stop_guard(bool(b.get("report")))
                return self._send(200, {"ok": True, **info})
            elif u.path == "/cube":
                if b.get("connect"):
                    COMP.cube_connected = False
                    COMP.cube_retry_at = 0
                    threading.Thread(target=COMP._connect_cube, daemon=True).start()
                else:
                    COMP.cube_color(b.get("color"), float(b.get("seconds", 3)))
            elif u.path == "/play":
                path = str(b.get("path", ""))
                threading.Thread(target=lambda: _safe(COMP.play_wav, path), daemon=True).start()
            elif u.path == "/quiz":
                from .quiz import Quiz
                COMP.quiz = Quiz(COMP, str(b.get("topic", "")))
                threading.Thread(target=lambda: _safe(COMP.quiz.start), daemon=True).start()
            elif u.path == "/quiz_answer":
                q = COMP.quiz
                if not (q and q.active):
                    return self._send(200, {"ok": True, "active": False})
                threading.Thread(target=lambda: _safe(q.answer, str(b.get("text", ""))), daemon=True).start()
            elif u.path == "/do":
                return self._send(200, {"ok": True, **COMP.actions.run(str(b.get("action", "")))})
            elif u.path == "/mirror":
                if b.get("on", True):
                    COMP.start_mirror(float(b.get("seconds", 120)))
                else:
                    COMP.stop_mirror()
            elif u.path == "/still":
                COMP.pause_still(float(b.get("pause", 45)))
            elif u.path == "/mode_changed":
                def switch(mode=str(b.get("mode"))):
                    COMP._wake.set()  # take (or drop) the still-hold right away
                    try:
                        if mode == "jarvis":
                            COMP.announce("Jarvis online.", "jarvis")
                        else:
                            COMP.ctl_last = 0.0  # hand him back to himself
                            with COMP.control(wait=5) as r:
                                trig = COMP.find_trigger("GreetAfterLongTime", "OnboardingReactToFaceHappy") or "CelebrateSuccess"
                                COMP.call(lambda: play_trigger(r, trig), 8, "greet")  # never hang the switch on it
                            COMP.release_now()
                    except Exception as e:  # noqa: BLE001
                        log(f"mode switch effect skipped: {e}")
                threading.Thread(target=switch, daemon=True).start()
            elif u.path == "/remind":
                if b.get("clear"):
                    COMP.reminders.clear()
                    return self._send(200, {"ok": True})
                return self._send(200, {"ok": True, **COMP.reminders.add(str(b.get("text", "")), float(b["at"]))})
            elif u.path == "/relaunch_app":
                pid, app = int(b.get("pid", 0)), str(b.get("app", "/Applications/Vector.app"))
                if not app.endswith(".app"):
                    return self._send(400, {"error": "bad app"})

                def relaunch():
                    for _ in range(100):  # up to 20 s for the old window to close
                        try:
                            os.kill(pid, 0)
                        except OSError:
                            break
                        time.sleep(0.2)
                    time.sleep(0.8)
                    for attempt in range(3):
                        r = subprocess.run(["open", app], capture_output=True, text=True, timeout=20)
                        log(f"reopened the app (try {attempt + 1}): rc={r.returncode} {r.stderr.strip()[:120]}")
                        if r.returncode == 0:
                            break
                        time.sleep(2)
                threading.Thread(target=relaunch, daemon=True).start()
            elif u.path == "/reconnect":
                COMP.handed_over_until = 0
                COMP.mark_dead("manual reconnect")
            elif u.path == "/stuck_try":
                # testing: run one recovery move (0 back off, 1 arms up + push, 2 arms up + back + turn)
                from . import stuck
                stuck.recover.only = int(b.get("move", 0))
                try:
                    COMP.last_action_ok = 0
                    with COMP.control(wait=8) as r:
                        freed = stuck.recover(r, log, run=lambda fn, t: COMP.call(fn, t, "stuck_recovery"))
                finally:
                    stuck.recover.only = None
                return self._send(200, {"ok": True, "freed": freed})
            elif u.path == "/handover":
                # let the home keeper look after him (e.g. before closing the laptop): disconnect now and
                # tell the keeper at once, instead of it noticing 75 s later. /reconnect ends it early.
                mins = max(1.0, min(float(b.get("minutes", 60)), 24 * 60))
                COMP.handed_over_until = time.time() + mins * 60
                COMP.mark_dead("handed over to the home keeper")
                threading.Thread(target=COMP.keeper_sync_now, daemon=True).start()
            else:
                return self._send(404, {"error": "not found"})
            return self._send(200, {"ok": True})
        except Exception as e:  # noqa: BLE001
            return self._err(e)


STUDY_LOG = S.DATA_DIR / "study_log.json"


def log_study(minutes: int, goal: str = "", finished: bool = True) -> int:
    """Add a study session; returns today's total minutes."""
    data = _load(STUDY_LOG, {})
    day = datetime.now().strftime("%Y-%m-%d")
    d = data.setdefault(day, {"minutes": 0, "sessions": []})
    d["minutes"] += int(minutes)
    d["sessions"].append({"at": datetime.now().strftime("%H:%M"), "minutes": int(minutes), "goal": goal,
                          "finished": finished})
    try:
        STUDY_LOG.write_text(json.dumps(data, indent=1))
    except OSError:
        pass
    return d["minutes"]


def study_today() -> int:
    return int(_load(STUDY_LOG, {}).get(datetime.now().strftime("%Y-%m-%d"), {}).get("minutes", 0))


_NO_MAP = None


def _no_map_png() -> bytes:
    global _NO_MAP
    if _NO_MAP is None:
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (360, 360), (28, 28, 30))
        d = ImageDraw.Draw(im)
        f = face_art._font(17)
        for i, line in enumerate(("No map yet", "He maps your desk as he drives.", "Driving is off until his new battery.")):
            w = d.textlength(line, font=f)
            d.text(((360 - w) / 2, 150 + i * 26), line, fill=(235, 235, 240) if i == 0 else (150, 150, 158), font=f)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        _NO_MAP = buf.getvalue()
    return _NO_MAP


def _quiet(fn, *a):
    try:
        fn(*a)
    except Exception:  # noqa: BLE001
        pass


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception:  # noqa: BLE001
        log(traceback.format_exc(limit=3))


def _quiet_sdk_logs():
    """The SDK adds its own INFO handlers (every sound it plays); keep only warnings, and keep the
    launch agent's .out files from growing forever (one had reached 1.8 GB)."""
    for name in list(logging.root.manager.loggerDict):
        if not name.startswith("vector_companion"):
            lg = logging.getLogger(name)
            lg.setLevel(logging.WARNING)
            for h in lg.handlers:
                h.setLevel(logging.WARNING)
    for f in (S.ROOT / "logs").glob("*.out"):
        try:
            if f.stat().st_size > 20_000_000:
                with open(f, "rb") as fh:
                    fh.seek(-500_000, 2)
                    tail = fh.read()
                with open(f, "r+b") as fh:
                    fh.truncate(0)
                    fh.write(b"[trimmed]\n" + tail)
        except OSError:
            pass


def main():
    global COMP
    log("companion starting")
    COMP = Companion()
    COMP.reminders = Reminders(COMP)
    threading.Thread(target=COMP._jarvis_face_loop, daemon=True).start()
    threading.Thread(target=COMP._desk_loop, daemon=True).start()
    threading.Thread(target=COMP._keeper_loop, daemon=True).start()
    threading.Thread(target=COMP._night_loop, daemon=True).start()
    threading.Thread(target=COMP._probe_loop, daemon=True).start()
    COMP._teach_restore_lock()  # (a lesson cut short by a restart)
    from . import stuck
    COMP.stuck_watch = stuck.StuckWatch(lambda: COMP._robot, COMP._on_stuck, log,
                                        active=lambda: not getattr(COMP, "teaching", False))
    _quiet_sdk_logs()
    threading.Timer(20, _quiet_sdk_logs).start()  # again once the SDK has connected and added its loggers
    COMP.resume_focus()
    from . import tts
    threading.Thread(target=tts.warm, daemon=True).start()  # first sentence shouldn't wait for the voice to load
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"[companion] http://127.0.0.1:{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
