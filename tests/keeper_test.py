"""Keeper policy test with a fake robot: every rule, step by step."""
import os, sys, tempfile, time, types
os.environ["VECTOR_KEEPER_DIR"] = tempfile.mkdtemp()
# fake SDK
av = types.ModuleType("anki_vector"); beh = types.ModuleType("anki_vector.behavior"); util = types.ModuleType("anki_vector.util")
util.degrees = lambda d: d
LOG = []
class RC:
    def __init__(self, serial, behavior_activation_timeout=8): pass
    def __enter__(self): LOG.append("hold"); return self
    def __exit__(self, *a): LOG.append("release")
beh.ReserveBehaviorControl = RC
class Robot:
    def __init__(self, *a, **k):
        self.status = types.SimpleNamespace(is_on_charger=True, is_picked_up=False, is_being_held=False,
                                            is_cliff_detected=False, is_carrying_block=False)
        ev = types.SimpleNamespace(has_control=False)
        def req(timeout=10): ev.has_control = True; LOG.append("control")
        def rel(timeout=10): ev.has_control = False
        self.conn = types.SimpleNamespace(request_control=req, release_control=rel, _control_events=ev,
                                          _cancel_active=lambda: LOG.append("cancel"))
        self.motors = types.SimpleNamespace(stop_all_motors=lambda: None)
        self.world = types.SimpleNamespace(charger=None)
        def dock(): LOG.append("dock"); self.status.is_on_charger = True
        self.behavior = types.SimpleNamespace(drive_on_charger=dock, set_lift_height=lambda h: None,
                                              set_head_angle=lambda a: None, place_object_on_ground_here=lambda **k: None,
                                              turn_in_place=lambda a: LOG.append("turn"), _abort_behavior=lambda: LOG.append("abort"))
    def connect(self, timeout=15): pass
    def disconnect(self): pass
    def get_battery_state(self): return 1
av.Robot = Robot; av.behavior = beh; av.util = util
msg = types.ModuleType("anki_vector.messaging"); sp = types.ModuleType("anki_vector.messaging.settings_pb2")
sp.ROBOT_SETTINGS = 0; sp.PullJdocsRequest = lambda **k: k; msg.settings_pb2 = sp
sys.modules.update({"anki_vector": av, "anki_vector.behavior": beh, "anki_vector.util": util,
                    "anki_vector.messaging": msg, "anki_vector.messaging.settings_pb2": sp})
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vector_companion"))
import keeper as K
_real_night = K.Keeper.night
K.Keeper.night = lambda self: False   # the policy tests below run as daytime, whatever the clock says

k = K.Keeper(); k.robot = Robot(); k.serial = "x"; r = k.robot
def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name); assert cond, name

# 1. Mac active: does nothing
k.mac_seen = time.time(); k.step()
check("Mac in charge: no hold", k.reserve is None and "hold" not in LOG)
# 2. Mac silent, Jarvis: holds on charger
k.mac_seen = 0; k.state["mode"] = "jarvis"; k.state["token"] = "T"; k.step()
check("Mac away + Jarvis: held on the charger", k.reserve is not None)
# 3. he leaves the charger: after 3 s driven home, then held again
r.status.is_on_charger = False; k.step(); k.off_since -= 9; LOG.clear(); k.step()
check("off the charger in Jarvis: sent home", "dock" in LOG and r.status.is_on_charger)
k.step(); check("held again after docking", k.reserve is not None)
# 4. docking fails twice: stops trying, holds where he is
r.behavior.drive_on_charger = lambda: LOG.append("dock-fail")
r.status.is_on_charger = False; k.home_tries = 0
for _ in range(3):
    k.step(); k.off_since = (k.off_since or time.time()) - 9
k.step(); k.step()
check("two failed tries (2 searches each) then stays put", LOG.count("dock-fail") == 4 and k.reserve is not None)
# 5. Mac comes back: hands over
k.mac_seen = time.time(); k.step()
check("Mac back: hold released", k.reserve is None)
# 6. Vector mode + play allowed: no hold, can play
k.mac_seen = 0; k.state = {"mode": "vector", "safety": {"dock_lock": False, "free_roam": True}, "token": "T"}
r.status.is_on_charger = True; k.home_tries = 0; k.step()
check("Vector mode, play on: not held", k.reserve is None)
# 7. struggling at edges: 3 edge reactions -> home + rest (held)
r.behavior.drive_on_charger = lambda: (LOG.append("dock"), setattr(r.status, "is_on_charger", True))
r.status.is_on_charger = False; LOG.clear()
for _ in range(3):
    r.status.is_cliff_detected = True; k.step(); r.status.is_cliff_detected = False; k.step()
check("3 edges in a minute: sent home", "dock" in LOG)
k.step(); check("then rests on the charger, held", k.reserve is not None and time.time() < k.rest_until)
# 8. play time limit
k.rest_until = 0; k.step(); r.status.is_on_charger = False; k.step(); k.play_since -= K.PLAY_LIMIT + 1; LOG.clear(); k.step()
check("15 min of unsupervised play: sent home", "dock" in LOG)
# 9. Vector mode but play off: same as Jarvis
k.rest_until = 0; k.state["safety"]["free_roam"] = False; r.status.is_on_charger = True; k.step()
check("Vector mode, play off: held", k.reserve is not None)
# 10. dock lock beats play
k.release_hold(); k.state["safety"] = {"dock_lock": True, "free_roam": True}; k.step()
check("dock lock: held even with play on", k.reserve is not None)
# 11. picked up: never drives
k.state = {"mode": "jarvis", "safety": {}, "token": "T"}; r.status.is_on_charger = False; r.status.is_picked_up = True
LOG.clear(); k.home_tries = 0
for _ in range(5): k.step()
check("picked up: doesn't try to drive", "dock" not in LOG)
print("ALL KEEPER TESTS PASSED")

# --- lessons from the live run on the real robot (2026-12-10) ---
def fresh(token="T"):
    kk = K.Keeper(); kk.robot = Robot(); kk.serial = "x"; kk.mac_seen = 0
    kk.state = {"mode": "jarvis", "safety": {}, "token": token}; return kk
# 12. not paired with the Mac: never drives
k2 = fresh(""); k2.robot.status.is_on_charger = False; k2.step(); k2.off_since = time.time() - 30; LOG.clear(); k2.step()
check("unpaired keeper never drives", "dock" not in LOG and k2.reserve is not None)
# 13. someone else is moving him: waits
k3 = fresh(); k3.step(); k3.robot.status.is_on_charger = False; k3.robot.status.are_wheels_moving = True
LOG.clear(); k3.step(); k3.off_since = time.time() - 30; k3.step()
check("another program steering him: keeper waits", "dock" not in LOG)
k3.robot.status.are_wheels_moving = False; k3.busy_until = 0; k3.step(); k3.off_since = time.time() - 9; k3.step()
check("once he's still again: sent home", "dock" in LOG)
# 14. control not granted: never drives, not counted as a failed try
k4 = fresh(); k4.step(); k4.robot.status.is_on_charger = False
k4.robot.conn.request_control = lambda timeout=10: (_ for _ in ()).throw(TimeoutError())
k4.step(); k4.off_since = time.time() - 9; LOG.clear(); k4.step()
check("no control granted: does not drive", "dock" not in LOG and k4.home_tries == 0 and k4.busy_until > time.time())
print("ALL KEEPER TESTS PASSED")
check("driving flag cleared after a refused attempt", not getattr(k4, "driving", False))
k5 = fresh(); k5.step(); k5.robot.status.is_on_charger = False; k5.step(); k5.off_since = time.time() - 9; k5.step()
check("driving flag cleared after docking", not k5.driving and k5.robot.status.is_on_charger)
print("ALL KEEPER TESTS PASSED (2)")
k6 = fresh(); k6.step(); k6.robot.status.is_on_charger = False
def dock_lost(): LOG.append("dock"); k6.robot.conn._control_events.has_control = False
k6.robot.behavior.drive_on_charger = dock_lost
k6.step(); k6.off_since = time.time() - 9; k6.step()
check("docking interrupted: retry in 10 s, no failed try counted", k6.home_tries == 0 and 5 < k6.busy_until - time.time() <= 10)
print("ALL KEEPER TESTS PASSED (3)")

# 15. Jetson lessons: clears leftovers on the robot first, turns around when the charger isn't in sight,
#     and searches a second time (after a 90 degree turn) before giving up the try
k7 = fresh(); k7.step(); r7 = k7.robot; r7.status.is_on_charger = False
calls = []
def dock7():
    calls.append(1); LOG.append("dock")
    if len(calls) == 2: r7.status.is_on_charger = True
r7.behavior.drive_on_charger = dock7
LOG.clear(); k7.step(); k7.off_since = time.time() - 9; k7.step()
check("clears robot-side leftovers before docking", LOG.index("abort") < LOG.index("dock"))
check("turns around when the charger isn't in sight", LOG.index("turn") < LOG.index("dock"))
check("second search after a miss docks him", len(calls) == 2 and r7.status.is_on_charger and k7.home_tries == 0)
k8 = fresh(); k8.step(); k8.robot.status.is_on_charger = False
k8.robot.world.charger = types.SimpleNamespace(time_since_last_seen=3.0)
LOG.clear(); k8.step(); k8.off_since = time.time() - 9; k8.step()
check("charger in sight: no turn", "turn" not in LOG and "dock" in LOG)
print("ALL KEEPER TESTS PASSED (4)")

# 16. night mode (9 pm - 9 am by default): held still even in Vector mode with play on, at normal priority,
#     volume to the lowest level, day volume back in the morning
au = types.ModuleType("anki_vector.audio")
class _Lvl(int):
    pass
au.RobotVolumeLevel = lambda v: _Lvl(v)
sys.modules["anki_vector.audio"] = au
k9 = fresh(); k9.state = {"mode": "vector", "safety": {"dock_lock": False, "free_roam": True}, "token": "T"}
vol = {"v": 2}
k9.robot.audio = types.SimpleNamespace(set_master_volume=lambda lv: vol.__setitem__("v", int(lv)))
K.Keeper.night = lambda self: True
K.time.sleep = lambda s: None
k9.step()
check("night: held still even in Vector mode with play on", k9.reserve is not None)
check("night: also holds him at normal priority", getattr(k9, "gripping", False))
check("night: volume to lowest", vol["v"] == 0 and k9.state["night_state"] == {"muted": True, "day_volume": 2})
K.Keeper.night = lambda self: False; k9.vol_next = 0; k9.step()
check("morning: day volume back", vol["v"] == 2 and k9.state["night_state"]["muted"] is False)
check("morning: normal-priority hold released", not k9.gripping)
check("quiet hours wrap midnight", K.in_quiet_hours({"enabled": True, "start": "21:00", "end": "09:00"},
      __import__("datetime").datetime(2026, 1, 1, 4, 0)) and not K.in_quiet_hours({"enabled": True, "start": "21:00",
      "end": "09:00"}, __import__("datetime").datetime(2026, 1, 1, 12, 0)))
print("ALL KEEPER TESTS PASSED (5)")
