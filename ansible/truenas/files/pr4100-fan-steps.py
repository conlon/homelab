#!/usr/bin/env python3
"""Interactive fan-step test for the WD PR4100 PMC on /dev/ttyS2 (run as root).

v2 (Noctua NF-A12x25 PWM): wider range down to 15%, and each step re-reads RPM a few
times so you can see whether the PMC reads the Noctua's tach and whether the fan stalls
at low duty. This is a NOISE/RPM test: steps are short, so disk temps barely move.

Steps the fan DOWN through STEPS. At each step it waits --settle seconds (default 10), prints fan RPM,
board temp and the disk temps (kernel drivetemp hwmon), and waits for input:
  Enter = next step, r = repeat this step, q = stop (or -a to advance on its own).

Safety:
  * Any disk >= ABORT_DISK_C, the board >= ABORT_PMC_C, or a stalled fan
    (RPM < STALL_RPM for 3 readings) ends the test.
  * Ctrl-C, an error, or the normal end ALWAYS restores FAN=64 (100%) in `finally`.
Only FAN= is written; no LED/LCD commands are sent.

Pause the fan-curve cron job first, or it overwrites the setting within a minute.
"""
import argparse, fcntl, glob, os, select, sys, termios, time

DEV = "/dev/ttyS2"
PCTS = [100, 80, 65, 50, 40, 35, 30, 25, 20, 15]
SETTLE = 10            # default seconds per step; -s overrides
SAMPLE_S = 2           # seconds between readings within a step
ABORT_DISK_C = 45
ABORT_PMC_C = 55
STALL_RPM = 200
STALL_READINGS = 3     # consecutive low readings (SAMPLE_S apart) = stalled
RESTORE = "64"
PMC_LOCK = "/run/pr4100-pmc.lock"   # shared with pr4100-panel.py and pr4100-fan-curve.py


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


_LOCK = None   # opened in main(), after the root check


def ask(fd, cmd, timeout=1.0):
    """One exchange under the shared PMC lock, the same one pr4100-panel.py and
    pr4100-fan-curve.py take, so the panel's button polling can't steal replies."""
    fcntl.flock(_LOCK, fcntl.LOCK_EX)
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
        os.write(fd, (cmd + "\r").encode())
        buf, end = b"", time.monotonic() + timeout
        while time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], max(0.0, end - time.monotonic()))
            if r:
                try:
                    buf += os.read(fd, 256)
                except BlockingIOError:
                    continue
                if b"\r" in buf:
                    break
        return buf.decode(errors="replace").strip()
    finally:
        fcntl.flock(_LOCK, fcntl.LOCK_UN)


def hexval(reply):
    try:
        return int(reply.split("=", 1)[1], 16)
    except (IndexError, ValueError):
        return None


def disk_temps():
    temps = {}
    for hw in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(f"{hw}/name").read().strip() != "drivetemp":
                continue
            dev = os.path.basename(os.path.realpath(f"{hw}/device"))
            temps[dev] = int(open(f"{hw}/temp1_input").read()) // 1000
        except OSError:
            pass
    return temps


def reading(fd):
    return hexval(ask(fd, "RPM")), hexval(ask(fd, "TMP")), disk_temps()


def show(label, rpm, pmc, disks, rpms=None):
    d = " ".join(f"{k}={v}" for k, v in sorted(disks.items()))
    spread = f"  rpm samples={rpms}" if rpms else ""
    print(f"{label:>10}  rpm={rpm}  board={pmc}C  disks[{d}]  max={max(disks.values()) if disks else '?'}C{spread}")


def run_step(fd, pct, settle):
    """Set pct, settle, return False if the test must abort."""
    code = f"{pct:02X}"
    reply = ask(fd, f"FAN={code}")
    print(f"\nset FAN={code} ({pct}%) -> {reply!r}; settling {settle}s ...")
    rpms, low = [], 0
    for _ in range(max(1, settle // SAMPLE_S)):
        time.sleep(SAMPLE_S)
        rpm, pmc, disks = reading(fd)
        rpms.append(rpm)
        low = low + 1 if rpm is not None and rpm < STALL_RPM else 0
        if (disks and max(disks.values()) >= ABORT_DISK_C) or (pmc and pmc >= ABORT_PMC_C) or low >= STALL_READINGS:
            show("ABORT", rpm, pmc, disks, rpms)
            return False
    show(f"{pct}%", rpm, pmc, disks, rpms[-3:])
    return True


def main():
    ap = argparse.ArgumentParser(description="Step the PR4100 fan through duty percents.")
    ap.add_argument("pcts", nargs="*", type=int, help=f"duty percents in order (default {PCTS})")
    ap.add_argument("-s", "--settle", type=int, default=SETTLE, help="seconds per step (default %(default)s)")
    ap.add_argument("-a", "--auto", action="store_true", help="advance without waiting for Enter")
    args = ap.parse_args()
    pcts = args.pcts or PCTS
    if any(not 1 <= p <= 100 for p in pcts) or args.settle < SAMPLE_S:
        sys.exit(f"percents must be 1-100 and settle >= {SAMPLE_S}s")
    if os.geteuid() != 0:
        sys.exit("run as root (sudo)")
    global _LOCK
    _LOCK = os.open(PMC_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fd = open_port()
    try:
        print("current FAN setting:", repr(ask(fd, "FAN")))
        show("baseline", *reading(fd))
        i = 0
        while i < len(pcts):
            if not run_step(fd, pcts[i], args.settle):
                return
            ans = "" if args.auto else input("  Enter = next, r = repeat, q = stop: ").strip().lower()
            if ans == "q":
                break
            if ans != "r":
                i += 1
        # Show what the PMC actually holds (it may clamp low values).
        print("PMC FAN setting before restore:", repr(ask(fd, "FAN")))
    finally:
        print("\nrestoring FAN=64 (100%):", repr(ask(fd, f"FAN={RESTORE}")))
        time.sleep(5)
        show("restored", *reading(fd))
        os.close(fd)


if __name__ == "__main__":
    main()
