""""Claude, ..." drafts a message and never sends it (fake microphone, no Mac needed)."""
import os, subprocess, sys, tempfile
os.environ["HOME"] = tempfile.mkdtemp()  # never touch the real settings
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from vector_companion import ears as E, mac

E.S.log = lambda *a: None  # keep test lines out of the real logs

fails = 0
def check(name, cond):
    global fails
    fails += not cond
    print(("ok   " if cond else "FAIL ") + name)

for t, want in {"Claude, can you fix the dock icon?": "can you fix the dock icon?", "Hey Claude, fix it": "fix it",
                "Hey, Claude. Fix it": "Fix it", "claude can you look": "can you look", "Hey cloud, fix it": "fix it",
                "Cloud, fix it": "fix it", "Claude.": "", "Claude, make Jarvis funnier": "make Jarvis funnier"}.items():
    check(f"wakes: {t}", bool(E.CLAUDE.match(t)) and E.CLAUDE_MAYBE.match(t) and E.CLAUDE.sub("", t, count=1) == want)
for t in ("Claude is really good", "Claude's logo is orange", "I asked Claude about it", "Cloud storage is full",
          "Clouds are out", "Jarvis, ask Claude what to do", "Hey Jarvis"):
    check(f"ignored: {t}", not E.CLAUDE.match(t))

# the whole loop: sentences arrive, the right thing happens
class Stop(Exception): pass
LOUD, QUIET = np.full(E.FRAME, 3000, np.int16), np.zeros(E.FRAME, np.int16)
def session(says, press=None, **prefs):
    """says: what each burst of speech transcribes to. Returns (drafts, jarvis commands)."""
    e = E.Ears(robot=False)
    drafts, jarvis, said = [], [], list(says)
    frames = [QUIET] * 20 + sum(([LOUD] * 25 + [QUIET] * 12 for _ in says), []) 
    clock = [1000.0]
    def frame(timeout=1.0):
        clock[0] += 0.08
        if clock[0] > 1000 + len(frames) * 0.08 + 12: raise Stop
        e.frame_t = clock[0]
        return frames.pop(0) if frames else QUIET
    e.frame, real = frame, E.time.time
    E.time.time = lambda: clock[0]
    e.wake_word = lambda: "jarvis"
    e.wake = type("W", (), {"predict": lambda s, f: {"x": 0.0}, "reset": lambda s: None})()
    p = E.S.load(); p["ears"].update(prefs); e.prefs = lambda: p
    e.cue = lambda: None; e.chime = lambda s: None; e.set = lambda **k: e.state.update(k)
    e.transcribe = lambda fr, raw=False: said.pop(0)
    seg = lambda t: type("X", (), {"text": t})()
    e._quick = lambda: type("Q", (), {"transcribe": lambda s, a, **k: ([seg(said[0])], None)})()
    def conv(fr, first=False, text=None, quiet_fail=False): jarvis.append(text or (fr and e.transcribe(fr)))
    e.conversation = conv
    if press: E.LISTEN_NOW.parent.mkdir(parents=True, exist_ok=True); E.LISTEN_NOW.write_text(press); os.utime(E.LISTEN_NOW, (999, 999))
    old, mac.draft_to_claude = mac.draft_to_claude, lambda t: drafts.append(t) or "ok"
    quick = e.heard_name
    def heard(fr):
        ok = quick(fr)
        if not ok: said.pop(0)
        return ok
    e.heard_name = heard
    try: e._loop(np)
    except Stop: pass
    finally: mac.draft_to_claude, E.time.time = old, real
    return drafts, jarvis

check("one breath", session(["Claude, fix the dock icon."]) == (["Fix the dock icon."], []))
check("a pause joins up", session(["Hey Claude, fix the icon.", "And add a test."]) == (["Fix the icon. And add a test."], []))
check("name alone, then the message", session(["Claude.", "fix the icon"]) == (["Fix the icon"], []))
check("never mind drops it", session(["Claude, fix the icon.", "Never mind."]) == ([], []))
check("talking about Claude does nothing", session(["Claude is really good at this."]) == ([], []))
check("Jarvis still works", session(["Jarvis, what time is it?"]) == ([], ["what time is it?"]))
check("Jarvis named inside a Claude message", session(["Claude, make Jarvis funnier."]) == (["Make Jarvis funnier."], []))
check("switched off", session(["Claude, fix the icon."], claude=False) == ([], []))

# keyboard shortcuts: no name needed
check("Claude shortcut", session(["fix the icon.", "And test it."], press="claude") == (["Fix the icon. And test it."], []))
check("Claude shortcut, name said anyway", session(["Claude, fix the icon."], press="claude") == (["Fix the icon."], []))
check("Claude shortcut, nothing said", session([], press="claude") == ([], []))
check("Jarvis shortcut", session(["what time is it?"], press="jarvis") == ([], ["what time is it?"]))
E.LISTEN_NOW.write_text("claude"); os.utime(E.LISTEN_NOW, (1, 1))
check("an old press is ignored", E.Ears.shortcut() is None and not E.LISTEN_NOW.exists())

# two listeners at once would do everything twice
second = [sys.executable, "-c", "from vector_companion import ears; print(ears.only_one())"]
root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
run2 = lambda: subprocess.run(second, cwd=root, capture_output=True, text=True).stdout.strip()
check("first listener runs", E.only_one())
check("second one closes", run2() == "False")
E._lock.close()
check("a restart works", run2() == "True")

# the Mac side: one line, and a copy to paste yourself when macOS won't let us
from vector_companion import claude_app
typed, calls = [], []
mac._apps = lambda: {"claude": "/Applications/Claude.app"}
mac.subprocess.run = lambda a, **k: calls.append((a, k)) or subprocess.CompletedProcess(a, 0, "", "")
claude_app.paste = lambda t: typed.append(t) or True
check("typed", mac.draft_to_claude('say "hi"\nthen stop') == "Typed into Claude, not sent." and not calls)
check("no line breaks", typed == ['say "hi" then stop'])
def refuse(t): raise RuntimeError("broken")
for name, f in {"not allowed": lambda t: False, "error": refuse}.items():
    calls.clear(); claude_app.paste = f
    check(f"{name}: copied instead", mac.draft_to_claude("hello").startswith("Copied") and
          any(a == ["pbcopy"] and k["input"] == "hello" for a, k in calls))
sys.exit(bool(fails))
