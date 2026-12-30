#!/usr/bin/env python3
"""Disk-temperature fan curve for the WD PR4100 running TrueNAS SCALE.

Problem: on the PR4100 the case fan is driven by a small microcontroller (the PMC) on
/dev/ttyS2. WD OS used to drive it; TrueNAS doesn't know it exists. Left alone, the PMC
holds FAN=50 (80%), which is safe but loud. The fan is a Noctua NF-A12x25 PWM; it
tracks duty roughly linearly (100% ~2100 rpm, 40% ~990, 20% ~510) and bottoms out
around 240 rpm below 10%. files/pr4100-fan-steps.py measures this.

Solution: run this once a minute as root (TrueNAS cron job). It reads the disk
temperatures from the kernel drivetemp hwmon sensors (no smartctl, no disk wake-ups),
picks a fan duty from a step table with hysteresis, and sends FAN=<hex percent> to the
PMC. Everything is local: no network or cluster dependency, so it keeps working
offsite.

Fail-safe: if no disk temperature can be read, the board or CPU is hot, or the fan
reports a stall, it sets 100%. If this script stops running, the PMC keeps the last
duty, and the fan-curve-stale alert (via the metrics file) is what catches that. On a
reboot the PMC comes up at its own default (80% observed) until the first run.

PMC protocol (verified on this box 2026-12-07): 9600 8N1, commands end in CR, replies
are KEY=VALUE terminated by "\\n\\r". FAN=NN is hex percent (64 = 100%) and replies ACK;
a bare FAN returns the current setting; RPM and TMP reply in hex. VER returns ERR. Modeled on prox0's hdd-fan-curve.py (ansible/host-config).
"""
import fcntl, glob, os, select, sys, termios, time

DEV = "/dev/ttyS2"
STATE_PATH = "/run/pr4100-fan-curve.step"
# Shared with pr4100-panel.py (LCD/buttons) so the two never interleave on the port.
PMC_LOCK = "/run/pr4100-pmc.lock"
LOCK_WAIT_S = 10
TEXTFILE_DIR = os.environ.get("TEXTFILE_DIR", "")   # optional: node-exporter textfile dir

# (step-up threshold on the hottest disk in °C, duty %). Steps DOWN only once the
# hottest disk is STEP_DOWN_MARGIN below the previous threshold.
STEPS = [
    (42, 20),    # <=42°C  -> 20% (~510 rpm; lowest step inside the fan's rated range)
    (44, 35),    # 42-44°C -> 35%
    (47, 60),    # 44-47°C -> 60%
    (999, 100),  # >47°C   -> 100%
]
STEP_DOWN_MARGIN = 2
BOARD_MAX_C = 50       # PMC board temp override
CPU_MAX_C = 80         # coretemp override
MIN_RPM = 250          # below this = stalled/blocked fan (about half the 20% step)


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


def pmc_lock():
    """Take the shared PMC lock. If the panel somehow holds it for LOCK_WAIT_S, go
    ahead without it: setting the fan matters more than a garbled LCD reply."""
    fd = os.open(PMC_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    end = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() > end:
                print("PMC lock busy; continuing without it", file=sys.stderr)
                return fd
            time.sleep(0.05)


def ask(fd, cmd, timeout=1.0):
    termios.tcflush(fd, termios.TCIFLUSH)
    os.write(fd, (cmd + "\r").encode())
    buf, end = b"", time.monotonic() + timeout
    while time.monotonic() < end:
        r, _, _ = select.select([fd], [], [], max(0.0, end - time.monotonic()))
        if r:
            buf += os.read(fd, 256)
            if b"\r" in buf:
                break
    return buf.decode(errors="replace").strip()


def hexval(reply):
    try:
        return int(reply.split("=", 1)[1], 16)
    except (IndexError, ValueError):
        return None


def hwmon_temps(name):
    """{device-or-label: °C} for every hwmon chip called `name`."""
    temps = {}
    for hw in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(f"{hw}/name").read().strip() != name:
                continue
            for inp in glob.glob(f"{hw}/temp*_input"):
                key = os.path.basename(os.path.realpath(f"{hw}/device")) + ":" + os.path.basename(inp)
                temps[key] = int(open(inp).read()) // 1000
        except OSError:
            pass
    return temps


def serial_of(scsi_addr):
    """Map a drivetemp device (SCSI address like 0:0:0:0) to the disk serial."""
    try:
        blk = os.listdir(f"/sys/class/scsi_device/{scsi_addr}/device/block")[0]
        return open(f"/sys/block/{blk}/device/vpd_pg80", "rb").read()[4:].decode(errors="replace").strip() or blk
    except (OSError, IndexError):
        return scsi_addr


def compute_step(temp, last):
    n = len(STEPS)
    if last is None or not 0 <= last < n:
        return next(i for i, (t, _) in enumerate(STEPS) if temp <= t)
    idx = last
    while idx < n - 1 and temp > STEPS[idx][0]:
        idx += 1
    if idx != last:
        return idx
    if last > 0 and temp <= STEPS[last - 1][0] - STEP_DOWN_MARGIN:
        return last - 1
    return last


def load_step():
    try:
        return int(open(STATE_PATH).read().strip())
    except (OSError, ValueError):
        return None


def write_metrics(disks, board, cpu, rpm, duty, reason):
    if not TEXTFILE_DIR:
        return
    lines = ["# TYPE hdd_temperature_celsius gauge"]
    for addr, t in sorted(disks.items()):
        lines.append(f'hdd_temperature_celsius{{node="truenas-bak",serial="{serial_of(addr)}"}} {t}')
    lines += ["# TYPE pr4100_fan_duty_percent gauge", f"pr4100_fan_duty_percent {duty}",
              "# TYPE pr4100_fan_failsafe gauge", f"pr4100_fan_failsafe {1 if reason else 0}"]
    if rpm is not None:
        lines += ["# TYPE pr4100_fan_rpm gauge", f"pr4100_fan_rpm {rpm}"]
    if board is not None:
        lines += ["# TYPE pr4100_board_temperature_celsius gauge", f"pr4100_board_temperature_celsius {board}"]
    if cpu is not None:
        lines += ["# TYPE pr4100_cpu_temperature_celsius gauge", f"pr4100_cpu_temperature_celsius {cpu}"]
    path = os.path.join(TEXTFILE_DIR, "pr4100-fan-curve.prom")
    with open(path + ".tmp", "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(path + ".tmp", path)


def main():
    if os.geteuid() != 0:
        sys.exit("run as root")
    disks = {k.split(":")[0]: v for k, v in hwmon_temps("drivetemp").items()}
    cores = hwmon_temps("coretemp")
    cpu = max(cores.values()) if cores else None

    lock = pmc_lock()
    fd = open_port()
    try:
        board = hexval(ask(fd, "TMP"))
        rpm = hexval(ask(fd, "RPM"))

        reason = ""
        if len(disks) < 4:
            reason = f"only {len(disks)} disk temps readable"
        elif board is not None and board >= BOARD_MAX_C:
            reason = f"board {board}C"
        elif cpu is not None and cpu >= CPU_MAX_C:
            reason = f"cpu {cpu}C"
        elif rpm is not None and rpm < MIN_RPM:
            reason = f"fan rpm {rpm} (stalled?)"

        if reason:
            step, duty = len(STEPS) - 1, 100
        else:
            step = compute_step(max(disks.values()), load_step())
            duty = STEPS[step][1]

        reply = ask(fd, f"FAN={duty:02X}")
        if "ERR" in reply or not reply:
            reason = reason or f"FAN= reply {reply!r}"
            ask(fd, "FAN=64")
            duty = 100
        with open(STATE_PATH, "w") as fh:
            fh.write(str(step))
    finally:
        os.close(fd)
        os.close(lock)  # releases the flock

    write_metrics(disks, board, cpu, rpm, duty, reason)
    hottest = max(disks.values()) if disks else None
    msg = f"disk max={hottest}C board={board}C cpu={cpu}C rpm={rpm} -> fan {duty}%"
    if reason:
        print(f"FAILSAFE ({reason}): {msg}", file=sys.stderr)
    else:
        print(msg)


if __name__ == "__main__":
    main()
