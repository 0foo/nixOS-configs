#!/usr/bin/env python3
"""touchpad-guardd: block the touchpad until N seconds after the last keypress.

Runs as root. Reads keyboards from /dev/input, and while you are typing sets the
kernel's /sys/class/input/inputN/inhibited flag on the touchpad. Inhibiting makes
the kernel release all active touches to every listener first, so libinput's
multitouch state stays consistent (EVIOCGRAB did not, causing stuck one-finger
movement). Settings live in CONFIG (KEY=VALUE), re-read whenever it changes.
On exit (and via the unit's ExecStopPost) the touchpad is always uninhibited.
"""
import fcntl, os, re, select, struct, sys, time

CONFIG = os.environ.get("TOUCHPAD_GUARD_CONFIG", "/var/lib/touchpad-guard/config")
DEFAULTS = {"ENABLED": "1", "TIMEOUT": "1.0", "TOUCHPAD_MATCH": "Touchpad"}

EV_FMT = "llHHi"
EV_SIZE = struct.calcsize(EV_FMT)
EV_KEY = 1
KEY_A = 30
# Modifiers don't count as typing, so Ctrl/Shift/Alt/Super + click still works.
MODIFIERS = {29, 97, 42, 54, 56, 100, 125, 126, 58}
RESCAN_EVERY = 5.0


def log(*a):
    print(*a, flush=True)


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG) as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip().strip('"\'')
    except FileNotFoundError:
        pass
    try:
        timeout = max(0.0, float(cfg["TIMEOUT"]))
    except ValueError:
        log(f"bad TIMEOUT {cfg['TIMEOUT']!r}, using {DEFAULTS['TIMEOUT']}")
        timeout = float(DEFAULTS["TIMEOUT"])
    enabled = cfg["ENABLED"].lower() in ("1", "true", "yes", "on")
    return enabled, timeout, cfg["TOUCHPAD_MATCH"]


def parse_devices():
    """Yield dicts with name, phys, event node, KEY bitmap for each input device."""
    with open("/proc/bus/input/devices") as f:
        blocks = f.read().strip().split("\n\n")
    for b in blocks:
        d = {"name": "", "phys": "", "event": None, "keys": 0}
        for line in b.splitlines():
            if line.startswith("N: Name="):
                d["name"] = line[8:].strip('"')
            elif line.startswith("P: Phys="):
                d["phys"] = line[8:]
            elif line.startswith("H: Handlers="):
                m = re.search(r"\bevent\d+\b", line)
                d["event"] = m.group(0) if m else None
            elif line.startswith("B: KEY="):
                words = line[7:].split()
                v = 0
                for w in words:  # most-significant word first, 64-bit longs
                    v = (v << 64) | int(w, 16)
                d["keys"] = v
        if d["event"]:
            yield d


def classify(match):
    pat = re.compile(match, re.I)
    devs = list(parse_devices())
    pads = [d for d in devs if pat.search(d["name"])]
    pad_phys = {d["phys"] for d in pads if d["phys"]}
    # Sibling nodes of the same touchpad hardware (e.g. its "Mouse" fallback node).
    pads += [d for d in devs if d not in pads and d["phys"] in pad_phys
             and not (d["keys"] >> KEY_A) & 1]
    kbds = [d for d in devs if d not in pads and (d["keys"] >> KEY_A) & 1]
    return ([f"/dev/input/{d['event']}" for d in kbds],
            [f"/sys/class/input/{d['event']}/device/inhibited" for d in pads])


def set_inhibited(path, on):
    try:
        with open(path, "w") as f:
            f.write("1" if on else "0")
    except OSError as e:
        log(f"write {path}: {e}")


class Guard:
    def __init__(self):
        self.kbd = {}    # /dev/input/eventN -> fd
        self.pads = []   # sysfs "inhibited" paths
        self.blocked = False
        self.deadline = 0.0

    def close_all(self):
        self.release()
        for fd in self.kbd.values():
            try:
                os.close(fd)
            except OSError:
                pass
        self.kbd.clear()

    def rescan(self, match):
        kbds, pads = classify(match)
        if set(kbds) != set(self.kbd) or set(pads) != set(self.pads):
            self.close_all()
            for p in kbds:
                try:
                    self.kbd[p] = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
                except OSError as e:
                    log(f"open {p}: {e}")
            self.pads = pads
            for p in pads:  # clean slate, e.g. after a crash
                set_inhibited(p, False)
            log(f"keyboards={sorted(self.kbd)} touchpad={self.pads}")

    def block(self):
        if not self.blocked:
            for p in self.pads:
                set_inhibited(p, True)
            self.blocked = True

    def release(self):
        if self.blocked:
            for p in self.pads:
                set_inhibited(p, False)
            self.blocked = False


def main():
    g = Guard()
    cfg_mtime = None
    enabled, timeout, match = load_config()
    last_scan = 0.0
    log(f"starting: enabled={enabled} timeout={timeout}s match={match!r}")
    try:
        while True:
            now = time.monotonic()
            try:
                m = os.stat(CONFIG).st_mtime
            except FileNotFoundError:
                m = None
            if m != cfg_mtime:
                cfg_mtime = m
                new = load_config()
                if new != (enabled, timeout, match):
                    enabled, timeout, match = new
                    log(f"config: enabled={enabled} timeout={timeout}s match={match!r}")
                    last_scan = 0.0
                if not enabled:
                    g.release()
            if now - last_scan > RESCAN_EVERY:
                try:
                    g.rescan(match)
                except OSError as e:
                    log(f"rescan: {e}")
                last_scan = now

            fds = list(g.kbd.values())
            wait = 0.5
            if g.blocked:
                wait = min(wait, max(0.02, g.deadline - now))
            try:
                ready, _, _ = select.select(fds, [], [], wait)
            except (OSError, ValueError):
                last_scan = 0.0
                continue

            for fd in ready:
                try:
                    data = os.read(fd, EV_SIZE * 64)
                except OSError:
                    last_scan = 0.0  # device vanished (unplug/suspend); rescan
                    continue
                if not enabled:
                    continue
                for i in range(0, len(data) - EV_SIZE + 1, EV_SIZE):
                    _, _, typ, code, val = struct.unpack_from(EV_FMT, data, i)
                    if typ == EV_KEY and val in (1, 2) and code not in MODIFIERS \
                            and code < 0x100:
                        g.deadline = time.monotonic() + timeout
                        if enabled and timeout > 0:
                            g.block()

            if g.blocked and time.monotonic() >= g.deadline:
                g.release()
    except KeyboardInterrupt:
        pass
    finally:
        g.close_all()


if __name__ == "__main__":
    sys.exit(main())
