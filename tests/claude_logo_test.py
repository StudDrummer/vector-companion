"""Claude's logo shows on his face exactly when he says something about Claude (fake robot, no sound)."""
import contextlib, os, sys, tempfile, time, types
os.environ["HOME"] = tempfile.mkdtemp()  # never touch the real settings
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from vector_companion import companion as C, face_art, tts

SPOKEN = []
night = [False]
C.S.in_quiet_hours = lambda *a: night[0]
tts.play_on_mac = lambda audio, sr, vol: (SPOKEN.append("mac"), time.sleep(0.2)) and True
robot = types.SimpleNamespace(behavior=types.SimpleNamespace(say_text=lambda t: (SPOKEN.append(t), time.sleep(1.8))))


class Fake(C.Companion):
    connected = True
    def __init__(self):
        self.shown, self.faces, self.engine, self.busy = [], [], "piper", False
    def voice_engine(self): return self.engine
    def voice_output(self): return "mac"
    def _render(self, text, eng): return np.zeros(16000, dtype=np.int16), 16000
    def _face_busy(self): return self.busy
    def control(self, wait=12): return contextlib.nullcontext(robot)
    def put_screen(self, r, img, seconds): self.shown.append((img.tobytes(), seconds))
    def face(self, icon="", text="", seconds=3.0): self.faces.append(icon)


LOGO = face_art.claude_logo().tobytes()


def run(text, **kw):
    c = Fake()
    for k, v in kw.items():
        setattr(c, k, v)
    c.say(text)
    time.sleep(0.2)
    return c


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name); assert cond, name


c = run("Sir, Claude finished the report.")
check("mentions Claude: logo, not the talking face", [s[0] for s in c.shown] == [LOGO] and not c.faces)
check("logo lasts at least as long as the sentence", c.shown[0][1] >= 1.0)
check("CLAUDE's / punctuation still match", all(C.mentions_claude(t) for t in ("CLAUDE's done", "Ask claude.", "(Claude)")))
c = run("It's three in the afternoon.")
check("anything else: normal talking face, no logo", not c.shown and c.faces == ["talking"])
check("similar words don't match", not C.mentions_claude("Claudette clawed the cloud"))
c = run("Claude is done.", engine="robot")
check("his own voice: logo kept up while he talks, then stops", len(c.shown) == 2 and SPOKEN[-1] == "Claude is done.")
c = run("Claude is done.", busy=True)
check("cards / camera view / quiz aren't covered", not c.shown)
DUET = face_art.duet_logo().tobytes()
c = run("Sir, Claude Duet finished: the form.")
check("Claude Duet: Duet's picture, not Claude's logo", [s[0] for s in c.shown] == [DUET] and DUET != LOGO)
c = Fake(); badges = []
c.show = lambda img, seconds, with_control=None: badges.append(img.tobytes())
c.speak = lambda r, text: None
c.announce("Claude Duet needs access: your sign-in.", "ai_input")
check("Duet updates: picture before and after he talks", badges == [DUET, DUET])
badges.clear(); c.announce("Claude finished.", "ai_done")
check("other Claude updates keep their badge", badges == [face_art.ICONS["ai_done"]().tobytes()] * 2)
n = len(SPOKEN); night[0] = True
c = run("Claude is done.")
check("night mode: no logo, no sound", not c.shown and len(SPOKEN) == n)
print("all passed")
