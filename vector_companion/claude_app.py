"""Put a draft into the chat that's open in the Claude app, by choosing Edit > Paste for you. It never sends.

Since macOS 27.3 an app needs permission for each app it controls: System Settings > Privacy & Security >
System & App Protection Override, where Vector Ears can be allowed for Claude alone. Choosing the menu item
(instead of faking Command-V) matters: macOS drops faked keys silently, but a refused menu press says so.

  python -m vector_companion.claude_app     is it allowed? (never types; the answer is for the app running this)
"""
from __future__ import annotations

import subprocess
import time

BUNDLE = "com.anthropic.claudefordesktop"


def allowed(ask: bool = False) -> bool:
    """May we control the Claude app? ask=True lets macOS show its permission dialog."""
    import ApplicationServices as AX
    import objc
    opts = {AX.kAXTrustedCheckOptionPrompt: ask}
    new: dict = {}  # the per-app question exists from macOS 27.3 on
    objc.loadBundleVariables(objc.loadBundle("ApplicationServices", {}, "/System/Library/Frameworks/ApplicationServices.framework"),
                             new, [("kAXTrustedCheckOptionTargetBundleIdentifier", b"@")], True)
    key = new.get("kAXTrustedCheckOptionTargetBundleIdentifier")
    if key:
        opts[key] = BUNDLE
    return bool(AX.AXIsProcessTrustedWithOptions(opts))


def _get(el, name):
    import ApplicationServices as AX
    err, val = AX.AXUIElementCopyAttributeValue(el, name, None)
    return val if err == 0 else None


def _paste_item(app):
    """The menu item whose shortcut is plain Command-V (works in any language)."""
    for top in _get(_get(app, "AXMenuBar"), "AXChildren") or []:
        for menu in _get(top, "AXChildren") or []:
            for item in _get(menu, "AXChildren") or []:
                if _get(item, "AXMenuItemCmdChar") == "V" and not _get(item, "AXMenuItemCmdModifiers"):
                    return item
    return None


def paste(text: str) -> bool:
    """True once Claude accepted the paste. Your clipboard is put back afterwards."""
    import ApplicationServices as AX
    from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString, NSRunningApplication
    subprocess.run(["open", "-b", BUNDLE], capture_output=True, timeout=10)  # to the front, permission or not
    if not allowed(ask=True):
        return False
    app = None
    for _ in range(50):  # up to 5 s: it may have to start, or its window may be on another Space
        run = NSRunningApplication.runningApplicationsWithBundleIdentifier_(BUNDLE)
        app = AX.AXUIElementCreateApplication(run[0].processIdentifier()) if run else None
        if app is not None and _get(app, "AXFrontmost"):
            break
        time.sleep(0.1)
    else:
        return False
    item = _paste_item(app)
    if item is None:
        return False
    time.sleep(0.3)
    board = NSPasteboard.generalPasteboard()
    old = []
    for it in board.pasteboardItems() or []:
        copy = NSPasteboardItem.alloc().init()
        for t in it.types():
            data = it.dataForType_(t)
            if data is not None:
                copy.setData_forType_(data, t)
        old.append(copy)
    board.clearContents()
    board.setString_forType_(text, NSPasteboardTypeString)
    mine = board.changeCount()
    ok = AX.AXUIElementPerformAction(item, "AXPress") == 0
    time.sleep(0.8)
    if board.changeCount() == mine:  # unless you copied something yourself meanwhile
        board.clearContents()
        if old:
            board.writeObjects_(old)
    return ok


if __name__ == "__main__":
    print("allowed to type into Claude:", allowed())
