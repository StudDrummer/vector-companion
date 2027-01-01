"""Updates Claude Duet sends through Vector: right words, silent at night (fake companion, no sound)."""
import os, sys, tempfile
os.environ["HOME"] = tempfile.mkdtemp()  # never touch the real settings
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from vector_companion import companion_client, face_art, mcp_server as M, notify as N

SENT, SETTINGS, night = [], N.S.load(), [False]
SETTINGS["persona"] = {"style": "jarvis"}
N.S.load = lambda: SETTINGS
N.S.log = lambda *a: None
N.S.in_quiet_hours = lambda *a: night[0]
companion_client.call = lambda path, body=None, timeout=5: SENT.append((path, body)) or {"ok": True}


class NoRobot:
    def __getattr__(self, name):
        raise AssertionError(f"went straight to the robot: {name}")


M.bot = lambda: NoRobot()


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name); assert cond, name


r = M.vector_claude_update("done", "the **science fair** form", "Duet")
check("done", SENT[-1] == ("/announce", {"text": "Sir, Claude Duet finished: the science fair form.", "icon": "ai_done"}) and r.startswith("spoken"))
check("'what did Claude do' knows about it", N.recent("claude")["project"] == "Duet")
M.vector_claude_update("needs_access", "your Gmail sign-in", "Duet")
check("needs access", SENT[-1][1] == {"text": "Sir, Claude Duet needs access: your Gmail sign-in.", "icon": "ai_input"})
M.vector_claude_update("needs_answer", "which essay goes first?")
check("needs answer, no source", SENT[-1][1]["text"] == "Sir, Claude needs your answer: which essay goes first?")
check("every badge exists", all(u[1] in face_art.ICONS for u in N.UPDATES.values()))
n = len(SENT)
check("unknown status says so", "unknown" in M.vector_claude_update("progress", "x") and len(SENT) == n)
SETTINGS["notify"]["claude_input"] = False
check("switch in the app is respected", "turned off" in M.vector_claude_update("needs_access", "x") and len(SENT) == n)
SETTINGS["notify"]["claude_input"] = True
night[0] = True
check("quiet hours: update is silent and says so", "not spoken" in M.vector_claude_update("done", "x") and len(SENT) == n)
check("quiet hours: say and drive refused", M.vector_say("hi") == M.vector_drive(50, 50, 1) == M.NIGHT and len(SENT) == n)
