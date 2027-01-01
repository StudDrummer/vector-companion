#!/usr/bin/env bash
# Builds /Applications/Vector.app (a native window onto the local Vector control app). Safe to re-run.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
PY="$ROOT/.venv/bin/python"
APP="/Applications/Vector.app"

echo "==> Updating Python packages (adds the native window library)"
"$ROOT/.venv/bin/pip" install -q -e "$ROOT" pywebview

echo "==> Building app icon"
TMP=$(mktemp -d)
ICONSET="$TMP/AppIcon.iconset"; mkdir -p "$ICONSET"
SRC="$ROOT/vector_companion/app/static/icon.png"
for s in 16 32 128 256 512; do
  sips -z $s $s "$SRC" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) "$SRC" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$TMP/AppIcon.icns"

echo "==> Creating $APP"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$TMP/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Vector</string>
  <key>CFBundleDisplayName</key><string>Vector</string>
  <key>CFBundleIdentifier</key><string>com.studdrummer.vector</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>Vector</string>
  <key>NSAppleEventsUsageDescription</key><string>Jarvis reads your Calendar and Notes when you ask him to.</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
</dict></plist>
EOF
mkdir -p "$ROOT/logs"
LTMP="$(mktemp -d)"
# Python's shared library. Vector.app loads it into its own process, so the Dock icon belongs to Vector.app.
# (Starting python as a separate program makes the Dock show Python.app, whose rocket icon comes back on quit.)
LIBPY="$("$PY" -c '
import os, sysconfig
g = lambda k: sysconfig.get_config_var(k) or ""
names = [n for n in (g("LDLIBRARY"), g("INSTSONAME"), "libpython" + g("py_version_short") + ".dylib") if n]
dirs = [d for d in (g("PYTHONFRAMEWORKPREFIX"), g("LIBDIR")) if d]
found = [p for p in (os.path.join(d, n) for d in dirs for n in names) if os.path.isfile(p) and not p.endswith(".a")]
print(found[0] if found else "")
' || true)"
build_launcher() {  # $1 = Python library to load ("" = start python as a separate program)
cat > "$LTMP/main.swift" <<EOF
// Vector.app launcher: runs the app with the right Python, logs every launch, and shows an alert
// with the error if it fails to start (instead of quietly doing nothing).
import AppKit
import Foundation

let root = "$ROOT"
let py = "$PY"
let libPython = "$1"
let logPath = root + "/logs/app.log"
if !FileManager.default.fileExists(atPath: logPath) { FileManager.default.createFile(atPath: logPath, contents: nil) }
let selfCheck = CommandLine.arguments.contains("--self-check")
let log = FileHandle(forWritingAtPath: logPath)
log?.seekToEndOfFile()
if !selfCheck { log?.write("\n=== Vector launched \(Date()) ===\n".data(using: .utf8)!) }
let searchPath = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:"
    + (ProcessInfo.processInfo.environment["PATH"] ?? "")

func fail(_ msg: String) -> Never {
    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    app.activate(ignoringOtherApps: true)
    let a = NSAlert()
    a.messageText = "Vector couldn't start"
    a.informativeText = msg
    a.runModal()
    exit(1)
}

func finish(_ status: Int32, _ started: Date) -> Never {
    if status != 0 && Date().timeIntervalSince(started) < 20 {
        let text = (try? String(contentsOfFile: logPath, encoding: .utf8)) ?? ""
        let tail = text.split(separator: "\n").suffix(8).joined(separator: "\n")
        fail("It stopped right away (code \(status)). Last lines of logs/app.log:\n\n" + tail)
    }
    exit(status)
}

// Normal route: Python runs inside this process, so macOS sees one app, Vector, with Vector's icon.
typealias PyMain = @convention(c) (Int32, UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>?) -> Int32
if !libPython.isEmpty, let lib = dlopen(libPython, RTLD_NOW | RTLD_GLOBAL), let sym = dlsym(lib, "Py_BytesMain") {
    let pyMain = unsafeBitCast(sym, to: PyMain.self)
    setenv("PATH", searchPath, 1)
    _ = FileManager.default.changeCurrentDirectoryPath(root)
    // argv[0] is the venv's python, which is how Python finds the venv's packages.
    let words = selfCheck
        ? [py, "-c", "import sys, webview, vector_companion.app.server; sys.exit(sys.prefix == sys.base_prefix)"]
        : [py, "-m", "vector_companion.app"]
    var argv: [UnsafeMutablePointer<CChar>?] = words.map { strdup(\$0) }
    argv.append(nil)
    if !selfCheck, let fd = log?.fileDescriptor { dup2(fd, 1); dup2(fd, 2) }
    let started = Date()
    let status = pyMain(Int32(words.count), &argv)
    if selfCheck { exit(status) }
    finish(status, started)
}
if selfCheck { exit(1) }

// Fallback (library missing, e.g. Python was upgraded): start python as its own program.
NSApplication.shared.setActivationPolicy(.accessory)  // that program has the Dock icon, so don't show two
let p = Process()
var args = ["-m", "vector_companion.app"]
if FileManager.default.fileExists(atPath: "/usr/bin/arch") {
    var isArm = 0; var size = MemoryLayout<Int>.size
    if sysctlbyname("hw.optional.arm64", &isArm, &size, nil, 0) == 0 && isArm == 1 {
        p.executableURL = URL(fileURLWithPath: "/usr/bin/arch")
        args = ["-arm64", py] + args
    }
}
if p.executableURL == nil { p.executableURL = URL(fileURLWithPath: py) }
p.arguments = args
p.currentDirectoryURL = URL(fileURLWithPath: root)
var env = ProcessInfo.processInfo.environment
env["PATH"] = searchPath
p.environment = env
if let log = log { p.standardOutput = log; p.standardError = log }

do { try p.run() } catch { fail("Couldn't run Python at \(py): \(error.localizedDescription)") }
let started = Date()
p.waitUntilExit()
finish(p.terminationStatus, started)
EOF
xcrun swiftc -O -o "$APP/Contents/MacOS/Vector" "$LTMP/main.swift" >/dev/null 2>"$LTMP/err"
}
if build_launcher "$LIBPY"; then
  if "$APP/Contents/MacOS/Vector" --self-check >/dev/null 2>"$LTMP/check"; then
    echo "   built the native app launcher"
  else
    echo "   (Python can't run inside Vector.app, so the Dock icon may turn into Python's after quitting)"
    tail -3 "$LTMP/check" | sed 's/^/     /'
    build_launcher ""
  fi
else
  echo "   (couldn't compile the native launcher, using a script)"; sed 's/^/     /' "$LTMP/err" | head -3
  cat > "$APP/Contents/MacOS/Vector" <<EOF
#!/bin/bash
cd "$ROOT"
echo "=== Vector launched \$(date) ===" >> "$ROOT/logs/app.log"
if [ "\$(sysctl -n hw.optional.arm64 2>/dev/null)" = "1" ]; then
  exec /usr/bin/arch -arm64 "$PY" -m vector_companion.app >> "$ROOT/logs/app.log" 2>&1
fi
exec "$PY" -m vector_companion.app >> "$ROOT/logs/app.log" 2>&1
EOF
fi
rm -rf "$LTMP"
chmod +x "$APP/Contents/MacOS/Vector"
codesign --force --sign - "$APP" >/dev/null 2>&1 || true

echo "==> Creating /Applications/Vector Ears.app (the 'Hey Jarvis' listener, runs in the background)"
EARS="/Applications/Vector Ears.app"
cat > "$TMP/Ears.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Vector Ears</string>
  <key>CFBundleDisplayName</key><string>Vector Ears</string>
  <key>CFBundleIdentifier</key><string>com.studdrummer.vector-ears</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>VectorEars</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>LSUIElement</key><true/>
  <key>LSArchitecturePriority</key><array><string>arm64</string><string>x86_64</string></array>
  <key>NSMicrophoneUsageDescription</key><string>Vector listens for "Hey Jarvis" so you can talk to your robot. Audio stays on this Mac.</string>
  <key>NSAppleEventsUsageDescription</key><string>Jarvis reads your Calendar and Notes and opens apps when you ask him to.</string>
</dict></plist>
EOF
# A tiny native launcher: macOS only grants the microphone to a real app binary (not a shell script).
# It asks for the microphone (you get the "Allow" prompt), then runs the Python listener as its child,
# which inherits the permission.
cat > "$TMP/main.swift" <<EOF
// Vector Ears: menu bar microphone switch + the launcher that gives the listener microphone permission.
import AppKit
import AVFoundation
import Carbon

let root = "$ROOT"
let py = "$PY"
let dataDir = NSHomeDirectory() + "/.vector-companion"
let settingsPath = dataDir + "/settings.json"

func readSettings() -> [String: Any] {
    guard let d = FileManager.default.contents(atPath: settingsPath),
          let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return [:] }
    return o
}

func micEnabled() -> Bool {
    let ears = readSettings()["ears"] as? [String: Any]
    return (ears?["enabled"] as? Bool) ?? true
}

func setMic(_ on: Bool) {
    var s = readSettings()
    var ears = (s["ears"] as? [String: Any]) ?? [:]
    ears["enabled"] = on
    s["ears"] = ears
    try? FileManager.default.createDirectory(atPath: dataDir, withIntermediateDirectories: true)
    if let d = try? JSONSerialization.data(withJSONObject: s, options: [.prettyPrinted]) {
        try? d.write(to: URL(fileURLWithPath: settingsPath), options: .atomic)
    }
}

func earsRunning() -> Bool {
    let check = Process()
    check.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
    check.arguments = ["-f", "vector_companion.ears"]
    check.standardOutput = FileHandle.nullDevice
    try? check.run(); check.waitUntilExit()
    return check.terminationStatus == 0
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var item: NSStatusItem!
    var toggleItem: NSMenuItem!
    var stateItem: NSMenuItem!
    var quitting = false
    var lastStart = Date.distantPast
    var permissionAsked = false
    var hotKeys: [EventHotKeyRef?] = [nil, nil, nil]

    func applicationDidFinishLaunching(_ n: Notification) {
        NSApp.setActivationPolicy(.accessory)
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        let menu = NSMenu()
        stateItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
        stateItem.isEnabled = false
        menu.addItem(stateItem)
        toggleItem = NSMenuItem(title: "", action: #selector(toggle), keyEquivalent: "")
        toggleItem.target = self
        menu.addItem(toggleItem)
        for text in ["Control-Option-C: talk to Claude", "Control-Option-V: talk to Jarvis", "Control-Option-J: microphone on/off"] {
            let hint = NSMenuItem(title: text, action: nil, keyEquivalent: "")
            hint.isEnabled = false
            menu.addItem(hint)
        }
        menu.addItem(.separator())
        let open = NSMenuItem(title: "Open Vector", action: #selector(openApp), keyEquivalent: "")
        open.target = self
        menu.addItem(open)
        let quit = NSMenuItem(title: "Quit Vector Ears", action: #selector(quitAll), keyEquivalent: "")
        quit.target = self
        menu.addItem(quit)
        item.menu = menu
        refresh()
        registerHotKey()
        AVCaptureDevice.requestAccess(for: .audio) { _ in
            DispatchQueue.main.async { self.permissionAsked = true; self.keepEarsAlive() }
        }
        Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { _ in
            self.refresh()
            self.keepEarsAlive()
        }
    }

    func refresh() {
        let on = micEnabled()
        if let b = item.button {
            b.image = NSImage(systemSymbolName: on ? "mic.fill" : "mic.slash",
                              accessibilityDescription: on ? "Vector is listening" : "Vector's microphone is off")
            b.image?.isTemplate = true
            b.toolTip = on ? "Vector is listening for Hey Jarvis" : "Vector's microphone is off"
        }
        stateItem.title = on ? "Listening for Hey Jarvis" : "Microphone off"
        toggleItem.title = on ? "Turn Microphone Off" : "Turn Microphone On"
    }

    @objc func toggle() {
        let on = !micEnabled()
        setMic(on)
        NSSound(named: on ? "Tink" : "Pop")?.play()
        refresh()
    }

    func keepEarsAlive() {
        if quitting || !permissionAsked || Date().timeIntervalSince(lastStart) < 8 || earsRunning() { return }
        lastStart = Date()
        let logPath = root + "/logs/ears.out"
        if !FileManager.default.fileExists(atPath: logPath) { FileManager.default.createFile(atPath: logPath, contents: nil) }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: py)
        p.arguments = ["-m", "vector_companion.ears"]
        p.currentDirectoryURL = URL(fileURLWithPath: root)
        if let log = FileHandle(forWritingAtPath: logPath) {
            log.seekToEndOfFile()
            p.standardOutput = log
            p.standardError = log
        }
        try? p.run()
    }

    @objc func openApp() {
        NSWorkspace.shared.open(URL(fileURLWithPath: "/Applications/Vector.app"))
    }

    @objc func quitAll() {
        quitting = true
        let k = Process()
        k.executableURL = URL(fileURLWithPath: "/usr/bin/pkill")
        k.arguments = ["-f", "vector_companion.ears"]
        try? k.run(); k.waitUntilExit()
        NSApp.terminate(nil)
    }

    func registerHotKey() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, event, _ in
            var id = EventHotKeyID()
            GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID), nil,
                              MemoryLayout<EventHotKeyID>.size, nil, &id)
            let which = id.id
            DispatchQueue.main.async {
                guard let d = NSApp.delegate as? AppDelegate else { return }
                if which == 1 { d.toggle() } else { d.listenNow(which == 2 ? "claude" : "jarvis") }
            }
            return noErr
        }, 1, &spec, nil, nil)
        for (i, key) in [kVK_ANSI_J, kVK_ANSI_C, kVK_ANSI_V].enumerated() {
            let id = EventHotKeyID(signature: OSType(0x56454152), id: UInt32(i + 1))
            let err = RegisterEventHotKey(UInt32(key), UInt32(controlKey | optionKey), id, GetApplicationEventTarget(), 0, &hotKeys[i])
            if err != noErr { NSLog("Vector Ears: shortcut %d is taken (%d)", i + 1, err) }
        }
    }

    // the listener picks this up within a tenth of a second, chimes and listens (even with the microphone off)
    func listenNow(_ who: String) {
        try? who.write(toFile: dataDir + "/listen_now", atomically: true, encoding: .utf8)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
EOF
# Only rebuild when it changed: macOS ties the microphone and "control Claude" permissions to this exact build.
BUILD="$(cat "$TMP/main.swift" "$TMP/Ears.plist" | shasum -a 256 | cut -d' ' -f1)"
if [ "$(cat "$EARS/Contents/Resources/build-id" 2>/dev/null)" = "$BUILD" ] && [ -x "$EARS/Contents/MacOS/VectorEars" ]; then
  echo "   unchanged, so its permissions stay"
else
rm -rf "$EARS"
mkdir -p "$EARS/Contents/MacOS" "$EARS/Contents/Resources"
cp "$TMP/AppIcon.icns" "$EARS/Contents/Resources/AppIcon.icns"
cp "$TMP/Ears.plist" "$EARS/Contents/Info.plist"
if xcrun swiftc -O -o "$EARS/Contents/MacOS/VectorEars" "$TMP/main.swift" >/dev/null 2>"$TMP/swift.err"; then
  echo "$BUILD" > "$EARS/Contents/Resources/build-id"
  echo "   built the native microphone launcher"
else
  echo "   couldn't compile the launcher (install Xcode command line tools: xcode-select --install):"
  sed 's/^/     /' "$TMP/swift.err" | head -5
  cat > "$EARS/Contents/MacOS/VectorEars" <<EOF
#!/bin/bash
cd "$ROOT"
pgrep -f "vector_companion.ears" >/dev/null && exit 0
exec "$PY" -m vector_companion.ears >> "$ROOT/logs/ears.out" 2>&1
EOF
fi
chmod +x "$EARS/Contents/MacOS/VectorEars"
codesign --force --deep --sign - "$EARS" >/dev/null 2>&1 || true
fi
rm -rf "$TMP"
# swap in the new Ears (menu bar mic switch) right away
pkill -x VectorEars 2>/dev/null || true
pkill -f "vector_companion.ears" 2>/dev/null || true
sleep 1
open -g "$EARS" 2>/dev/null && echo "   Vector Ears is in your menu bar (mic icon). Control-Option-C: talk to Claude, Control-Option-V: talk to Jarvis, Control-Option-J: mic on/off." || true
touch "$APP"  # refresh Finder/Dock icon cache

echo
echo "Done. Open Vector from Applications or Spotlight (Cmd+Space, type Vector)."
echo "Tip: drag it to your Dock to keep it there."
[[ -n "${NO_OPEN:-}" ]] || open "$APP" || true
