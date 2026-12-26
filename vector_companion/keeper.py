"""Home keeper: keeps Vector safe and in the right mode while the Mac is away.

Why this exists: everything else runs on the Mac. When the Mac leaves (school, a trip) or loses Wi-Fi,
nothing holds Vector, so his own personality takes over: he plays, leaves the charger, and on Dec 10 he
fell off the desk. The companion's logs showed the link dropping around 7:25 every school morning and
coming back in the evening. A Mac can't control a robot it can't reach, so this small program runs on a
computer that stays home and on (the Jetson on the desk, a Raspberry Pi, any Linux box).

What it does:
  * While the Mac companion is connected and checking in, it does nothing (the Mac is in charge).
  * When the Mac has been silent for 75 s, it enforces the same settings the Mac last sent:
      - Jarvis mode, dock lock, or "Let him play" off: he stays on his charger, held still. If he's
        off it, he's driven back (two tries), then held.
      - Vector mode with "Let him play" on: he may play, but if he keeps finding edges (3 edge
        reactions in a minute) or has been off the charger for 15 minutes, he's sent home and held
        for 20 minutes.
  * It never tries a full connection unless his port answers (failed attempts leak sockets), and it
    restarts itself cleanly if file handles ever pile up.

Only the standard library and the Vector SDK (wirepod_vector_sdk) are needed, so this file can be copied
on its own. Run:  python3 keeper.py   (install_keeper.sh sets it up as a service).
"""
from __future__ import annotations

import configparser
import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("VECTOR_KEEPER_PORT", "47811"))
HOME = Path(os.environ.get("VECTOR_KEEPER_DIR", Path.home() / ".vector-keeper"))
STATE = HOME / "state.json"
LOG = HOME / "keeper.log"
SDK_CONFIG = Path.home() / ".anki_vector" / "sdk_config.ini"
MAC_SILENCE = 75          # s without a check-in before the keeper takes over
PLAY_LIMIT = 15 * 60      # s of unsupervised play off the charger in Vector mode
REST = 20 * 60            # s he's held on the charger after being sent home from play
EDGE_LIMIT = 3            # edge reactions within EDGE_WINDOW s that mean "he's struggling at an edge"
EDGE_WINDOW = 60

DEFAULTS = {"mode": "jarvis", "safety": {"dock_lock": False, "free_roam": False}, "token": "",
            "quiet_hours": {"enabled": True, "start": "21:00", "end": "09:00"},
            "night_state": {"muted": False, "day_volume": 2}}


def in_quiet_hours(q: dict, now=None) -> bool:
    """Same rule as the Mac's: start <= now < end, wrapping past midnight."""
    from datetime import datetime, time as dtime
    if not q.get("enabled"):
        return False
    try:
        start, end = dtime.fromisoformat(q["start"]), dtime.fromisoformat(q["end"])
    except (ValueError, KeyError):
        return False
    t = (now or datetime.now()).time()
    return start <= t < end if start < end else (t >= start or t < end)


def log(msg: str):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    print(line, flush=True)
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a") as f:
            f.write(line + "\n")
        if LOG.stat().st_size > 2_000_000:  # keep the log small
            LOG.write_text(LOG.read_text()[-500_000:])
    except OSError:
        pass


def load_state() -> dict:
    try:
        d = json.loads(STATE.read_text())
        return {**DEFAULTS, **d, "safety": {**DEFAULTS["safety"], **d.get("safety", {})}}
    except Exception:  # noqa: BLE001
        return json.loads(json.dumps(DEFAULTS))


def save_state(d: dict):
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d))
    tmp.replace(STATE)


def rediscover_ip(serial, old_ip):
    """Christmas 2026: his router gave him a new address and both the Mac and this keeper kept knocking on
    the old one for four days, so nobody was in charge of him. He announces his name on the network
    (Vector-XXXX.local): look it up, check he answers, and fix the SDK config. At most once a minute."""
    now = time.time()
    if now - getattr(rediscover_ip, "last", 0) < 60:
        return None
    rediscover_ip.last = now
    try:
        c = configparser.ConfigParser(strict=False)
        c.read(SDK_CONFIG)
        sec = next(x for x in c.sections() if x.lower() == (serial or "").lower())
        name = c[sec].get("name")
        ip = socket.gethostbyname(f"{name}.local") if name else None
        if not ip or ip == old_ip or not port_open(ip, 443):
            return None
        c[sec]["ip"] = ip
        tmp = SDK_CONFIG.with_name(SDK_CONFIG.name + ".tmp")
        with open(tmp, "w") as f:
            c.write(f)
        os.replace(tmp, SDK_CONFIG)
        return ip
    except Exception:  # noqa: BLE001
        return None


def robot_config() -> tuple[str | None, str | None]:
    """(serial, ip) of the first robot in the SDK config."""
    c = configparser.ConfigParser(strict=False)
    c.read(SDK_CONFIG)
    for sec in c.sections():
        if c[sec].get("ip"):
            return sec, c[sec]["ip"]
    return None, None


def port_open(host: str, port: int, timeout: float = 2.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def fd_count() -> int:
    for d in ("/proc/self/fd", "/dev/fd"):
        try:
            return len(os.listdir(d))
        except OSError:
            continue
    return 0


class Keeper:
    def __init__(self):
        self.state = load_state()
        self.mac_seen = 0.0
        self.robot = None
        self.reserve = None
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="keeper")
        self.lock = threading.Lock()
        self.status = "starting"
        self.off_since = None
        self.play_since = None
        self.rest_until = 0.0
        self.edges: list[float] = []
        self.was_cliff = False
        self.home_tries = 0
        self.last_event = ""
        self.busy_until = 0.0

    # ---------------------------------------------------------------- policy
    @property
    def mac_active(self) -> bool:
        return time.time() - self.mac_seen < MAC_SILENCE

    def want_still(self) -> bool:
        s = self.state
        sf = s.get("safety", {})
        return (s.get("mode") == "jarvis" or sf.get("dock_lock") or not sf.get("free_roam")
                or time.time() < self.rest_until or self.night())

    def night(self) -> bool:
        return in_quiet_hours(self.state.get("quiet_hours") or DEFAULTS["quiet_hours"])

    # ---------------------------------------------------------------- robot
    def call(self, fn, timeout: float):
        fut = self.pool.submit(fn)
        try:
            return fut.result(timeout=timeout)
        except FutTimeout:
            raise TimeoutError("Vector was slow to answer") from None

    def connect(self) -> bool:
        serial, ip = robot_config()
        if not serial:
            self.status = f"no robot in {SDK_CONFIG} (copy ~/.anki_vector from the Mac)"
            return False
        if not port_open(ip, 443):
            new_ip = rediscover_ip(serial, ip)
            if not new_ip:
                self.status = f"Vector not reachable at {ip}"
                return False
            log(f"Vector's address changed: {ip} -> {new_ip} (found by name); config updated")
            ip = new_ip
        import anki_vector
        r = anki_vector.Robot(serial, behavior_control_level=None, cache_animation_lists=False)
        try:
            self.call(lambda: r.connect(timeout=15), 20)
        except Exception as e:  # noqa: BLE001
            threading.Thread(target=self._quiet_disconnect, args=(r,), daemon=True).start()
            self.status = f"connect failed: {e.__class__.__name__}"
            return False
        self.robot, self.serial = r, serial
        self.status = "connected"
        log(f"connected to {serial} at {ip}")
        return True

    @staticmethod
    def _quiet_disconnect(r):
        try:
            r.disconnect()
        except Exception:  # noqa: BLE001
            pass

    def drop(self, why: str):
        log(f"link lost: {why}")
        self.release_hold()
        r, self.robot = self.robot, None
        old, self.pool = self.pool, ThreadPoolExecutor(max_workers=4, thread_name_prefix="keeper")
        old.shutdown(wait=False, cancel_futures=True)
        if r is not None:
            threading.Thread(target=self._quiet_disconnect, args=(r,), daemon=True).start()

    def hold(self):
        if self.reserve is not None or self.robot is None:
            return
        from anki_vector.behavior import ReserveBehaviorControl

        def make():
            rc = ReserveBehaviorControl(self.serial, behavior_activation_timeout=8)
            rc.__enter__()
            return rc
        try:
            self.reserve = self.call(make, 20)
            log("holding him still (Mac away)")
        except Exception as e:  # noqa: BLE001
            log(f"couldn't hold him still: {e.__class__.__name__}")

    def release_hold(self):
        rc, self.reserve = self.reserve, None
        if rc is not None:
            def close():
                try:
                    rc.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass
            t = threading.Thread(target=close, daemon=True)
            t.start()
            t.join(6)  # finish letting go before anyone asks for control again

    def abort_robot_side(self):
        """Stop whatever is still running on the robot itself (a charger search, a turn) and the wheels."""
        r = self.robot
        for fn in (lambda: r.conn._cancel_active(), lambda: r.behavior._abort_behavior(),
                   lambda: r.motors.stop_all_motors()):
            try:
                self.call(fn, 4)
            except Exception:  # noqa: BLE001
                pass

    def charger_seen_recently(self, within: float = 20.0) -> bool:
        try:
            ch = self.robot.world.charger
            return ch is not None and ch.time_since_last_seen < within
        except Exception:  # noqa: BLE001
            return False

    def night_grip(self, on: bool):
        """At night also hold his body at normal priority (the hold alone let his sleep behavior, with its
        snoring, run). Re-taken whenever it's lost; released when the Mac takes over or night ends."""
        r = self.robot
        if r is None:
            return
        has = bool(getattr(r.conn._control_events, "has_control", False))
        if on and not has and not getattr(self, "driving", False) and time.time() >= getattr(self, "grip_next", 0):
            self.grip_next = time.time() + 15
            try:
                self.call(lambda: r.conn.request_control(timeout=8), 10)
            except Exception:  # noqa: BLE001
                pass
            if not getattr(self, "gripping", False):
                log("night mode: holding him at normal priority")
            self.gripping = True
        elif not on and getattr(self, "gripping", False):
            self.gripping = False
            try:
                self.call(lambda: r.conn.release_control(timeout=5), 8)
            except Exception:  # noqa: BLE001
                pass

    def night_volume(self):
        """While the Mac is away: volume to the lowest level for the night (the SDK can't mute or read the
        volume back; holding him at normal priority is what keeps his sleep sounds off) and back to the day
        level in the morning. Retries at most once a minute."""
        night = self.night()
        ns = self.state.get("night_state") or {}
        if night == bool(ns.get("muted")) or time.time() < getattr(self, "vol_next", 0):
            return
        self.vol_next = time.time() + 60
        r = self.robot
        day = int(ns.get("day_volume", 2))
        day = day if 0 <= day <= 4 else 2
        try:
            from anki_vector.audio import RobotVolumeLevel
            self.call(lambda: r.audio.set_master_volume(RobotVolumeLevel(0 if night else day)), 10)
            self.state["night_state"] = {"muted": night, "day_volume": day}
            save_state(self.state)
            log("night mode: volume to lowest" if night else "night over: day volume back")
        except Exception as e:  # noqa: BLE001
            log(f"night mode volume: {e.__class__.__name__}")

    def go_home(self, why: str):
        """Drive back onto the charger: put the cube down, arms down, head level, then dock."""
        r = self.robot
        from anki_vector.util import degrees
        self.home_tries += 1
        self.driving = True
        log(f"sending him home ({why}), try {self.home_tries}")
        self.last_event = f"sent home: {why}"
        try:
            try:
                self.call(lambda: r.conn.request_control(timeout=10), 12)
            except Exception:  # noqa: BLE001  (py3.10 raises asyncio.TimeoutError here; check below)
                pass
            t0 = time.time()
            while time.time() - t0 < 5 and not r.conn._control_events.has_control:
                time.sleep(0.1)
            if not r.conn._control_events.has_control:
                # something else (usually the Mac companion) is driving him: never fight it
                log("couldn't get control (someone else has him): not driving")
                self.home_tries -= 1
                self.busy_until = time.time() + 60
                self.driving = False
                return
            # Jetson run 2026-12-10: try 2 hung on its first command because try 1's charger search was
            # still running on the robot (dropping our connection doesn't stop it). Clear it first.
            self.abort_robot_side()
            if getattr(r.status, "is_carrying_block", False):
                self.call(lambda: r.behavior.place_object_on_ground_here(num_retries=1), 30)
            self.call(lambda: r.behavior.set_lift_height(0.0), 10)
            self.call(lambda: r.behavior.set_head_angle(degrees(0)), 10)
            # His charger search only works if he can see the charger's marker. Off the charger he is
            # usually facing away from it (he drives off forwards), so if he hasn't seen it lately,
            # turn around first. Jetson run: a 120 s blind search that never found it.
            if not self.charger_seen_recently():
                log("charger not in sight: turning around to look for it")
                self.call(lambda: r.behavior.turn_in_place(degrees(180)), 15)
                time.sleep(1.0)
            for attempt in (1, 2):
                try:
                    self.call(lambda: r.behavior.drive_on_charger(), 60)
                except TimeoutError:
                    self.abort_robot_side()
                if r.status.is_on_charger or not r.conn._control_events.has_control:
                    break
                if attempt == 1:
                    log("didn't find the charger: turning 90 degrees and searching again")
                    self.call(lambda: r.behavior.turn_in_place(degrees(90)), 15)
            if not r.conn._control_events.has_control and not r.status.is_on_charger:
                # Seen on the robot: his own reflexes (edge/bump reactions) outrank the SDK and cut the
                # docking short; so can the Mac. Pause 10 s and retry, but at most 4 times per trip.
                self.interrupts = getattr(self, "interrupts", 0) + 1
                if self.interrupts <= 4:
                    log(f"docking interrupted (his reflex or another program); retrying in 10 s ({self.interrupts}/4)")
                    self.home_tries -= 1
                    self.busy_until = time.time() + 10
                else:
                    log("docking keeps getting interrupted: counting it as a failed try")
        except Exception as e:  # noqa: BLE001  (a slow reply: check whether he made it anyway)
            log(f"docking reply: {e.__class__.__name__}")
            self.abort_robot_side()
            # a hung action can mean the link went stale (status still flows, actions don't):
            # start the next attempt on a fresh connection
            self.stale = True
        finally:
            try:
                self.call(lambda: r.conn.release_control(timeout=5), 8)
            except Exception:  # noqa: BLE001
                pass
        self.driving = False
        if r.status.is_on_charger:
            log("back on the charger")
            self.home_tries = 0
            self.interrupts = 0

    # ---------------------------------------------------------------- loop
    def step(self):
        r = self.robot
        now = time.time()
        if self.mac_active:
            # the Mac companion is in charge; get out of its way
            if self.reserve is not None:
                log("Mac is back: handing over")
                self.release_hold()
            self.night_grip(False)
            self.off_since = self.play_since = None
            self.edges.clear()
            self.status = "Mac in charge"
            return
        self.night_volume()
        st = r.status
        held = st.is_picked_up or getattr(st, "is_being_held", False)
        # edge reactions (rising edges of the cliff flag)
        if st.is_cliff_detected and not self.was_cliff:
            self.edges = [t for t in self.edges if now - t < EDGE_WINDOW] + [now]
            log(f"edge detected ({len(self.edges)} in the last minute)")
        self.was_cliff = bool(st.is_cliff_detected)

        # wheels/lift/head moving while we hold him means another program is steering him
        # (the Mac, a test script); his own play can't run under our hold. Wait for stillness.
        moving = bool(getattr(st, "are_motors_moving", False) or getattr(st, "are_wheels_moving", False))
        if moving and self.reserve is not None:
            self.busy_until = max(self.busy_until, now + 20)
        if st.is_on_charger or held or now < self.busy_until:
            self.off_since = None
            if st.is_on_charger:
                self.play_since = None
                self.home_tries = 0
        else:
            self.off_since = self.off_since or now
            self.play_since = self.play_since or now

        if self.want_still():
            self.status = "keeping him still (Mac away)"
            if self.night():
                self.status = "night mode: still and silent (Mac away)"
                self.night_grip(True)
            else:
                self.night_grip(False)
            if not self.state.get("token"):
                # not paired with the Mac yet: never drive, only keep him still
                self.status = "keeping him still (not paired with the Mac yet)"
            elif not st.is_on_charger and not held and self.off_since and now - self.off_since > 8:
                if self.home_tries < 2:
                    self.release_hold()  # the hold blocks driving; docking takes control itself
                    self.go_home("Jarvis mode / dock lock while the Mac is away")
                    self.off_since = None
                elif self.home_tries == 2:
                    self.home_tries += 1
                    log("couldn't get back to the charger twice: holding him where he is")
            self.hold()
            return

        # Vector mode, playing allowed
        self.night_grip(False)
        self.release_hold()
        self.status = "letting him play (Mac away)"
        struggling = len([t for t in self.edges if now - t < EDGE_WINDOW]) >= EDGE_LIMIT
        too_long = self.play_since and now - self.play_since > PLAY_LIMIT
        if ((struggling or too_long) and not held and not st.is_on_charger and self.home_tries < 2
                and self.state.get("token") and now >= self.busy_until):
            why = "kept finding edges" if struggling else "played off the charger for 15 minutes"
            self.go_home(why)
            self.rest_until = time.time() + REST
            self.edges.clear()

    def run(self):
        log(f"keeper starting (port {PORT})")
        misses = 0
        last_hb = 0.0
        while True:
            try:
                if fd_count() > 500:
                    log("file handles piling up: restarting cleanly")
                    os._exit(3)
                if self.robot is None:
                    if not self.connect():
                        time.sleep(5)
                        continue
                    misses = 0
                if getattr(self, "stale", False):
                    self.stale = False
                    self.drop("an action hung: fresh connection")
                    continue
                if time.time() - last_hb > 10:
                    last_hb = time.time()
                    try:
                        self.call(lambda: self.robot.get_battery_state(), 10)
                        misses = 0
                    except Exception as e:  # noqa: BLE001
                        misses += 1
                        if misses >= 3:
                            self.drop(f"heartbeat failed three times ({e.__class__.__name__})")
                            continue
                self.step()
            except Exception as e:  # noqa: BLE001  (never die: this is the safety net)
                log(f"keeper hiccup: {e.__class__.__name__}: {e}")
                time.sleep(2)
            time.sleep(0.5)


KEEPER: Keeper | None = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self, d: dict | None = None) -> bool:
        tok = KEEPER.state.get("token") or ""
        given = self.headers.get("X-Keeper-Token") or (d or {}).get("token") or ""
        return not tok or given == tok  # the first sync sets the token

    def do_GET(self):
        k = KEEPER
        if self.path.startswith("/health"):
            return self._send(200, {"ok": True, "connected": k.robot is not None, "status": k.status,
                                    "mac_active": k.mac_active, "holding": k.reserve is not None,
                                    "mode": k.state.get("mode"), "last_event": k.last_event,
                                    "mac_seen_s_ago": round(time.time() - k.mac_seen) if k.mac_seen else None})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        k = KEEPER
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except Exception:  # noqa: BLE001
            return self._send(400, {"error": "bad json"})
        if not self._authorized(d):
            return self._send(403, {"error": "wrong token"})
        if self.path == "/sync":
            st = k.state
            if d.get("mode") in ("jarvis", "vector"):
                st["mode"] = d["mode"]
            if isinstance(d.get("quiet_hours"), dict):
                q = d["quiet_hours"]
                st["quiet_hours"] = {"enabled": bool(q.get("enabled")), "start": str(q.get("start", "21:00")),
                                     "end": str(q.get("end", "09:00"))}
            if isinstance(d.get("safety"), dict):
                st["safety"] = {kk: bool(v) for kk, v in d["safety"].items() if kk in ("dock_lock", "free_roam")}
            if d.get("token") and not st.get("token"):
                st["token"] = str(d["token"])
            save_state(st)
            k.mac_seen = time.time() if d.get("mac_connected", True) else 0.0
            return self._send(200, {"ok": True, "status": k.status, "holding": k.reserve is not None,
                                    "driving": bool(getattr(k, "driving", False))})
        self._send(404, {"error": "not found"})


def main():
    global KEEPER
    KEEPER = Keeper()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    KEEPER.run()


if __name__ == "__main__":
    main()
