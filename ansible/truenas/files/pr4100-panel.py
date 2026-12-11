#!/usr/bin/env python3
"""Front-panel LCD and buttons for the WD PR4100 running TrueNAS SCALE.

Under WD OS the two buttons beside the LCD cycled through status screens. TrueNAS
doesn't know the panel exists, so it sits on the controller's "Welcome" text. This
daemon brings that back:

  * the up/down buttons cycle through status screens (see SCREENS)
  * the backlight comes on with a button press and dims after IDLE_DIM_S
  * after IDLE_HOME_S without a press it returns to the first screen; a screen with a
    problem on it ("!" in the first column) is shown first instead
  * on SIGTERM (shutdown) it shows "Shutting down"

Hardware: the panel, fan and LEDs hang off one microcontroller (the PMC) on /dev/ttyS2
(see pr4100-fan-curve.py for the protocol). The fan curve also talks to it once a
minute, so every exchange holds PMC_LOCK (flock) for its few milliseconds; that keeps
two processes from interleaving commands and replies.

Data comes from files the existing jobs already write (no midclt, no network):
  * backup-health.prom: replication task state and newest replica snapshot per dataset
  * pr4100-fan-curve.prom: disk temperatures, fan duty and rpm
plus `zpool list`, the hostname, the IPv4 address and /proc/uptime.

Runs in the foreground as the transient systemd service `pr4100-panel`
(Restart=always, output in `journalctl -u pr4100-panel`). A once-a-minute root cron
job creates that service with systemd-run when it isn't active, which covers boots.
TrueNAS runs cron commands inside its own job runner, which doesn't leave background
processes alive, so the panel must not fork off from cron itself. PID_LOCK keeps a
second copy (say a --probe run) from polling the buttons at the same time. The fan
curve never depends on this process.

  --probe   print every raw ISR reply for 30 s (press the buttons to see their codes)
  --once    render each screen to stdout and exit (no serial access)
"""
import argparse, fcntl, os, re, select, signal, socket, subprocess, sys, termios, time

# Cron runs jobs with PATH=/usr/bin:/bin; zpool, zfs and ip live in /usr/sbin.
os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin:" + os.environ.get("PATH", "")

DEV = "/dev/ttyS2"
PMC_LOCK = "/run/pr4100-pmc.lock"
PID_LOCK = "/run/pr4100-panel.pid"
TEXTFILE_DIR = os.environ.get("TEXTFILE_DIR", "")
# Comma-separated datasets that hold this box's own users' data (not replicas),
# shown as "Local data" on the pool screen.
LOCAL_DATASETS = [d for d in os.environ.get("LOCAL_DATASETS", "").split(",") if d]
WIDTH = 16
POLL_S = 0.25          # button poll interval
REFRESH_S = 10         # redraw the current screen this often
IDLE_DIM_S = 60        # backlight dims after this long without a press
IDLE_HOME_S = 120      # and the panel returns to the first (or first problem) screen
BKL_ON, BKL_DIM = 0x64, 0x0A
BTN_UP, BTN_DOWN = "20", "40"   # ISR prefixes per the community wdhws scripts; check with --probe
# Interrupt mask: the PMC only latches button presses into ISR for unmasked sources.
# It powers up as IMR=00 (all masked); WD OS enabled them at boot.
IMR_ALL = "IMR=FF"
REPLICA_MAX_AGE_H = 36          # same threshold as the backup-freshness alert


# ---------------------------------------------------------------- serial / PMC
def open_port():
    fd = os.open(DEV, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    a = termios.tcgetattr(fd)
    a[0] = 0; a[1] = 0; a[3] = 0
    a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    a[4] = a[5] = termios.B9600
    a[6][termios.VMIN] = 0; a[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, a)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


class PMC:
    """One locked exchange per call. Replies are KEY=VALUE or ACK/ERR lines; an
    unsolicited ALERT line (the PMC announcing a button press) is skipped."""

    def __init__(self):
        self.fd = open_port()
        self.lock = os.open(PMC_LOCK, os.O_RDWR | os.O_CREAT, 0o600)

    def ask(self, cmd, timeout=1.0):
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        try:
            termios.tcflush(self.fd, termios.TCIFLUSH)
            os.write(self.fd, (cmd + "\r").encode())
            buf, end = b"", time.monotonic() + timeout
            while time.monotonic() < end:
                r, _, _ = select.select([self.fd], [], [], max(0.0, end - time.monotonic()))
                if not r:
                    continue
                buf += os.read(self.fd, 256)
                *complete, _partial = re.split(rb"[\r\n]", buf)
                for line in complete:
                    line = line.strip()
                    if line and line != b"ALERT":
                        return line.decode(errors="replace")
            return ""
        finally:
            fcntl.flock(self.lock, fcntl.LOCK_UN)

    def value(self, key):
        reply = self.ask(key)
        return reply.split("=", 1)[1] if reply.startswith(key + "=") else None

    def show(self, line1, line2):
        self.ask("LN1=" + fit(line1))
        self.ask("LN2=" + fit(line2))

    def backlight(self, level):
        self.ask(f"BKL={level:02X}")


def fit(text):
    return text[:WIDTH].ljust(WIDTH)


# ---------------------------------------------------------------- data
def read_prom(name):
    """[(metric, {labels}, value)] from a textfile-collector file, [] if missing."""
    out = []
    if not TEXTFILE_DIR:
        return out
    try:
        text = open(os.path.join(TEXTFILE_DIR, name)).read()
    except OSError:
        return out
    for line in text.splitlines():
        m = re.match(r"^([a-zA-Z_:][\w:]*)(?:\{(.*)\})?\s+(\S+)$", line)
        if not m:
            continue
        labels = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(2) or ""))
        try:
            out.append((m.group(1), labels, float(m.group(3))))
        except ValueError:
            pass
    return out


def human_age(seconds):
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 2 * 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def screen_backups():
    rows = read_prom("backup-health.prom")
    tasks = [l for n, l, _ in rows if n == "truenas_replication_task_info" and l.get("enabled") == "true"]
    ok = sum(1 for l in tasks if l.get("state") == "FINISHED")
    newest = [v for n, _, v in rows if n == "zfs_replica_newest_snapshot_timestamp_seconds"]
    if not tasks or not newest:
        return True, ("! Backups", "no data")
    oldest = time.time() - min(newest)
    stale = oldest > REPLICA_MAX_AGE_H * 3600
    bad = ok < len(tasks) or stale
    return bad, (f"{'!' if bad else ''}Backups {ok}/{len(tasks)} OK",
                 f"oldest {human_age(oldest)}{' STALE' if stale else ''}")


def screen_host():
    ip = "no IPv4"
    try:
        res = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, timeout=5)
        for line in res.stdout.splitlines():
            parts = line.split()
            if not re.match(r"^(docker|br-|veth|kube|cni|flannel)", parts[1]):
                ip = parts[3].split("/")[0]
                break
    except (OSError, subprocess.SubprocessError, IndexError):
        pass
    return False, (socket.gethostname().split(".")[0], ip)


def size(n):
    """Bytes to a short decimal size: 850GB, 1.30TB, 6.93TB, 23.1TB."""
    if n < 1e12:
        return f"{n / 1e9:.0f}GB"
    tb = n / 1e12
    return f"{tb:.2f}TB" if tb < 10 else f"{tb:.1f}TB"


def zfs_used_avail(datasets):
    res = subprocess.run(["zfs", "list", "-H", "-p", "-o", "used,avail", *datasets],
                         capture_output=True, text=True, timeout=10)
    if res.returncode != 0:
        raise ValueError(res.stderr.strip())
    return [tuple(int(x) for x in line.split()) for line in res.stdout.splitlines()]


def screen_pool():
    """Line 1: space used by the datasets that live on this box for local users
    (LOCAL_DATASETS), the part that isn't a replica. Line 2: everything used out of
    the pool's usable space. Pool health and fill only take over line 1 when wrong."""
    try:
        res = subprocess.run(["zpool", "list", "-H", "-o", "name,health"],
                             capture_output=True, text=True, timeout=10)
        pools = [l.split("\t") for l in res.stdout.splitlines() if not l.startswith("boot-pool")]
        name, health = pools[0]
        # Usable space (after parity), as the TrueNAS UI shows it, not raw disk size.
        (used, avail), = zfs_used_avail([name])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return True, ("! Pool", "no data")
    total = used + avail
    pct = round(100 * used / total)
    u, t = size(used), size(total)
    line2 = f"{u[:-2] if u[-2:] == t[-2:] else u} of {t}"  # "6.93 of 23.1TB"
    if health != "ONLINE":
        return True, (f"!Pool {health}", line2)
    if pct >= 80:
        return True, (f"!Pool {pct}% full", line2)
    if not LOCAL_DATASETS:
        return False, ("Local data none", line2)
    try:
        local = sum(u for u, _ in zfs_used_avail(LOCAL_DATASETS))
    except (OSError, subprocess.SubprocessError, ValueError):
        return True, ("!Local data ?", line2)
    return False, (f"Local data {size(local)}", line2)


def screen_cooling():
    rows = read_prom("pr4100-fan-curve.prom")
    temps = [v for n, _, v in rows if n == "hdd_temperature_celsius"]
    duty = next((v for n, _, v in rows if n == "pr4100_fan_duty_percent"), None)
    rpm = next((v for n, _, v in rows if n == "pr4100_fan_rpm"), None)
    failsafe = next((v for n, _, v in rows if n == "pr4100_fan_failsafe"), 0)
    if not temps or duty is None:
        return True, ("! Cooling", "no data")
    bad = bool(failsafe)
    return bad, (f"{'!' if bad else ''}Disks max {int(max(temps))}C",
                 f"Fan {int(duty)}% {int(rpm) if rpm is not None else '?'}rpm")


def screen_uptime():
    up = float(open("/proc/uptime").read().split()[0])
    load = open("/proc/loadavg").read().split()[0]
    return False, (f"Up {human_age(up)}", f"Load {load}")


SCREENS = [screen_backups, screen_host, screen_pool, screen_cooling, screen_uptime]


def render(i):
    try:
        return SCREENS[i]()
    except Exception as exc:  # a broken screen must not kill the panel
        return True, (f"! {SCREENS[i].__name__[7:]}", type(exc).__name__)


def home_screen():
    for i in range(len(SCREENS)):
        if render(i)[0]:
            return i
    return 0


# ---------------------------------------------------------------- modes
def run(pmc):
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    current, last_press, last_draw, last_isr, lit = home_screen(), time.monotonic(), 0.0, None, True
    print(f"start: {IMR_ALL} -> {pmc.ask(IMR_ALL)!r}, IMR now {pmc.ask('IMR')!r}", flush=True)
    pmc.backlight(BKL_ON)
    while not stop:
        now = time.monotonic()
        isr = pmc.value("ISR")
        pressed = isr if isr and isr != last_isr else None   # act on the edge only
        last_isr = isr
        if pressed and pressed.startswith((BTN_UP, BTN_DOWN)):
            step = 1 if pressed.startswith(BTN_UP) else -1
            current = (current + step) % len(SCREENS)
            last_press, last_draw = now, 0.0
            if not lit:
                pmc.backlight(BKL_ON); lit = True
        idle = now - last_press
        if lit and idle > IDLE_DIM_S:
            pmc.backlight(BKL_DIM); lit = False
        if idle > IDLE_HOME_S and last_draw and now - last_draw >= REFRESH_S:
            current = home_screen()
        if now - last_draw >= REFRESH_S or last_draw == 0.0:
            pmc.show(*render(current)[1])
            last_draw = now
        time.sleep(POLL_S)
    pmc.backlight(BKL_ON)
    pmc.show(socket.gethostname().split(".")[0], "Shutting down")


def probe(pmc):
    for cmd in ("VER", "CFG", "STA", "IMR", "ISR", IMR_ALL, "IMR"):
        print(f"{cmd:6s} -> {pmc.ask(cmd)!r}")
    print("Press the panel buttons; printing ISR replies for 30 s (Ctrl-C to stop).")
    end, last = time.monotonic() + 30, None
    while time.monotonic() < end:
        reply = pmc.ask("ISR")
        if reply != last:
            print(f"{time.strftime('%T')} {reply!r}", flush=True)
            last = reply
        time.sleep(POLL_S)


def single_instance():
    """Hold PID_LOCK for the life of the process; exit if another instance has it."""
    lock = os.open(PID_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another panel process is running (stop it: sudo systemctl stop pr4100-panel)")
    os.ftruncate(lock, 0)
    os.write(lock, f"{os.getpid()}\n".encode())
    return lock


def main():
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true")
    mode.add_argument("--once", action="store_true")
    args = ap.parse_args()
    if args.once:
        for i in range(len(SCREENS)):
            bad, (l1, l2) = render(i)
            print(f"[{fit(l1)}]\n[{fit(l2)}]{'   <- problem' if bad else ''}\n")
        return
    if os.geteuid() != 0:
        sys.exit("run as root")
    # Held for the life of the process: the service and a --probe run never poll
    # the buttons at the same time (the second one exits and systemd retries it).
    _lock = single_instance()  # noqa: F841
    pmc = PMC()
    (probe if args.probe else run)(pmc)


if __name__ == "__main__":
    main()
