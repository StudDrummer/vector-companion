"""Stuck detection and recovery, the way robot vacuums do it.

Problem (Rushil, 2026-12-14): when Vector gets stuck (on the desk mat's lip, against the picture frame)
his wheels keep spinning fast, which scuffs the desk and the mat and gets him nowhere. Neither his own
charger search nor his reflexes stop that.

Detection: his wheel encoders say the wheels are turning, but the world in front of his camera isn't
moving (frame-to-frame change stays tiny) and his heading isn't changing. Over 1.5 s that means the
wheels are slipping or he's pushing against something. Vacuums use the same idea (wheel odometry
disagreeing with an optical-flow sensor).

Recovery: stop the wheels at once (and any behavior that was driving them), then try *different*
moves, slowly, checking after each whether he actually moved:
  1. back off 4 cm, arms down
  2. arms fully up and a gentle push forward 4 cm (that's how he gets up a low lip like the mat)
  3. arms up, back off 4 cm, turn 45 degrees
If none of them free him, he stops and stays still (and says so in the daytime) instead of spinning.
"""
from __future__ import annotations

import math
import threading
import time

WHEEL_FAST = 20.0     # mm/s measured at the wheels
STUCK_SECONDS = 1.5
FRAME_STILL = 6.0     # mean absolute pixel change (0-255) on a small gray thumbnail, first vs last
TURN_STILL = 4.0      # degrees of heading change allowed in the window
COOLDOWN = 20.0


def _thumb(img):
    """A 32x24 grayscale thumbnail as a flat list (no numpy needed)."""
    try:
        im = img.raw_image if hasattr(img, "raw_image") else img
        g = im.convert("L").resize((32, 24))
        return list(g.getdata())
    except Exception:  # noqa: BLE001
        return None


def _diff(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 999.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


class StuckWatch:
    """Runs in its own thread. `get_robot()` returns the raw SDK robot (or None); `on_stuck(robot)` is
    called (once per cooldown) when he is spinning without moving; it should stop him and recover."""

    def __init__(self, get_robot, on_stuck, log=print, active=lambda: True):
        self.get_robot, self.on_stuck, self.log, self.active = get_robot, on_stuck, log, active
        self.feed_on = False
        self.last_fire = 0.0
        self.recovering = False
        threading.Thread(target=self._run, daemon=True).start()

    def _set_feed(self, r, on: bool):
        if on == self.feed_on:
            return
        try:
            (r.camera.init_camera_feed if on else r.camera.close_camera_feed)()
            self.feed_on = on
        except Exception:  # noqa: BLE001
            self.feed_on = False

    def _run(self):
        window = []  # (t, fast, thumb, heading_deg)
        idle_since = time.time()
        while True:
            time.sleep(0.25)
            r = self.get_robot()
            if r is None or not self.active() or self.recovering:
                window.clear()
                continue
            try:
                st = r.status
                if st.is_picked_up or st.is_on_charger:
                    window.clear()
                    continue
                ws = max(abs(r.left_wheel_speed_mmps), abs(r.right_wheel_speed_mmps))
                fast = ws > WHEEL_FAST
                heading = math.degrees(r.pose.rotation.angle_z.radians)
            except Exception:  # noqa: BLE001
                window.clear()
                continue
            now = time.time()
            if fast:
                idle_since = now
                self._set_feed(r, True)   # the camera only streams while the wheels are going
            elif now - idle_since > 10:
                self._set_feed(r, False)
            thumb = None
            if fast and self.feed_on:
                try:
                    thumb = _thumb(r.camera.latest_image)
                except Exception:  # noqa: BLE001
                    thumb = None
            window.append((now, fast, thumb, heading))
            window = [w for w in window if now - w[0] <= STUCK_SECONDS]
            if (len(window) < 5 or not all(w[1] for w in window)
                    or now - window[0][0] < STUCK_SECONDS - 0.3):
                continue
            thumbs = [w[2] for w in window if w[2]]
            if len(thumbs) < 3:
                continue
            # first vs last view in the window: real driving changes the view a lot over 1.5 s, while
            # spinning on the mat only jiggles it (tested 2026-12-14: frame-to-frame jiggle hid a
            # 12-second spin, so compare across the whole window)
            change = _diff(thumbs[0], thumbs[-1])
            turn = abs((window[-1][3] - window[0][3] + 180) % 360 - 180)
            if now - getattr(self, "_dbg_at", 0) > 2:
                self._dbg_at = now
                self.log(f"stuck watch: wheels going, view change {change:.1f}, turn {turn:.1f}")
            if change < FRAME_STILL and turn < TURN_STILL and now - self.last_fire > COOLDOWN:
                self.last_fire = now
                self.log(f"stuck: wheels turning but he isn't moving (view change {change:.1f}, "
                         f"turn {turn:.1f} deg): stopping the wheels")
                window.clear()
                self.recovering = True
                try:
                    self.on_stuck(r)
                finally:
                    self.recovering = False


def halt(r, log=print):
    """Stop the wheels right now, and whatever behavior was driving them."""
    for fn in (lambda: r.motors.set_wheel_motors(0, 0), lambda: r.conn._cancel_active(),
               lambda: r.behavior._abort_behavior(), lambda: r.motors.stop_all_motors()):
        try:
            res = fn()
            if hasattr(res, "result"):
                res.result(3)
        except Exception:  # noqa: BLE001
            pass


def recover(r, log=print, moved=None, run=None, arms_first=False) -> bool:
    """Try different, slow moves until one frees him. `moved()` says whether he got loose (default: the
    camera view changed clearly, or his gyro heading turned more than 10 degrees). True if freed."""
    from anki_vector.util import degrees, distance_mm, speed_mmps

    def pos():
        # heading comes from his gyro (true even when the wheels slip); the view tells us whether he
        # really moved (wheel odometry would say he did while the wheels were only spinning)
        try:
            view = _thumb(r.camera.latest_image)
        except Exception:  # noqa: BLE001
            view = None
        return view, math.degrees(r.pose.rotation.angle_z.radians)

    def call(fn, t=8.0):
        # every step with a time limit (tested 2026-12-14: a bare SDK call hung forever and froze the
        # whole recovery); `run(fn, timeout)` is the companion's guarded call when there is one
        try:
            if run is not None:
                run(fn, t)
            else:
                import concurrent.futures as cf
                with cf.ThreadPoolExecutor(1) as ex:
                    ex.submit(fn).result(timeout=t)
        except Exception:  # noqa: BLE001
            try:
                halt(r, log)
            except Exception:  # noqa: BLE001
                pass

    tries = [
        ("back off 4 cm", [lambda: r.behavior.set_lift_height(0.0),
                           lambda: r.behavior.drive_straight(distance_mm(-40), speed_mmps(30),
                                                             should_play_anim=False)]),
        ("arms up, gentle push forward", [lambda: r.behavior.set_lift_height(1.0),
                                          lambda: r.behavior.drive_straight(distance_mm(40), speed_mmps(35),
                                                                            should_play_anim=False),
                                          lambda: r.behavior.set_lift_height(0.0)]),
        ("arms up, back off, turn", [lambda: r.behavior.set_lift_height(1.0),
                                     lambda: r.behavior.drive_straight(distance_mm(-40), speed_mmps(30),
                                                                       should_play_anim=False),
                                     lambda: r.behavior.turn_in_place(degrees(45)),
                                     lambda: r.behavior.set_lift_height(0.0)]),
    ]
    if arms_first:  # on a taught arms-up spot (the mat's edge): the climb is the right first move
        tries = [tries[1], tries[0], tries[2]]
    only = getattr(recover, "only", None)
    for i, (name, steps) in enumerate(tries):
        if only is not None and i != only:
            continue
        try:
            v0, h0 = pos()
        except Exception:  # noqa: BLE001
            return False
        log(f"stuck: trying '{name}'")
        for k, step in enumerate(steps):
            t0 = time.time()
            call(step)
            log(f"stuck:   step {k + 1}/{len(steps)} took {time.time() - t0:.1f} s")
        time.sleep(0.5)
        try:
            v1, h1 = pos()
            freed = moved() if moved else (_diff(v0, v1) > 6.0 and _diff(v0, v1) < 999
                                           or abs((h1 - h0 + 180) % 360 - 180) > 10)
        except Exception:  # noqa: BLE001
            freed = False
        if freed:
            log(f"stuck: '{name}' worked")
            return True
    halt(r, log)
    log("stuck: nothing freed him; holding still")
    return False
