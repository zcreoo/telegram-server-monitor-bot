#!/usr/bin/env python3
"""Dual-server monitoring, live stats, Quick Apps, and Docker control bot for Telegram.

Uses only the Python 3 standard library (no pip dependencies).
All server addresses, usernames, credentials, and app links are configured via
environment variables and an optional JSON apps file.
"""

import html
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def _env_int(key, default):
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(key, default):
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_paths(key, default):
    raw = os.environ.get(key, "").strip()
    if not raw:
        return list(default)
    paths = [p.strip() for p in raw.split(",") if p.strip()]
    return paths or list(default)


def _load_tz(name):
    if not name or name.upper() == "UTC":
        return timezone.utc, "UTC"
    try:
        tz = ZoneInfo(name)
        label = datetime.now(tz).tzname() or name
        return tz, label
    except Exception:
        return timezone.utc, "UTC"


# Network settings (optional).
# Set TG_FORCE_IPV4=false to allow dual-stack IPv4/IPv6 fallback to api.telegram.org.
GATEWAY_IP = os.environ.get("GATEWAY_IP", "").strip()
TG_FORCE_IPV4 = os.environ.get("TG_FORCE_IPV4", "true").strip().lower() not in ("0", "false", "no", "off")

if TG_FORCE_IPV4:
    # Force IPv4 for urllib connections (avoids stalls on dual-stack hosts with broken IPv6 routes).
    _orig_getaddrinfo = socket.getaddrinfo

    def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return _orig_getaddrinfo(
            host,
            port,
            socket.AF_INET if family == 0 else family,
            type,
            proto,
            flags,
        )

    socket.getaddrinfo = _ipv4_getaddrinfo

# Required Telegram credentials (provided via EnvironmentFile / environment).
TG_BOT_TOKEN = os.environ["TG_BOT_TOKEN"].strip()
TG_CHAT_ID = str(os.environ["TG_CHAT_ID"]).strip()
TG_BASE = f"https://api.telegram.org/bot{TG_BOT_TOKEN}"

# Server configuration (leave SECONDARY_HOST blank to run in single-server mode).
PRIMARY_NAME = os.environ.get("PRIMARY_NAME", "server1").strip() or "server1"
PRIMARY_IP = os.environ.get("PRIMARY_IP", "").strip()
PRIMARY_ICON = os.environ.get("PRIMARY_ICON", "\U0001f5c4").strip() or "\U0001f5c4"
PRIMARY_DISK_PATHS = _env_paths("PRIMARY_DISK_PATHS", ["/"])

SECONDARY_NAME = os.environ.get("SECONDARY_NAME", "server2").strip() or "server2"
SECONDARY_HOST = os.environ.get("SECONDARY_HOST", "").strip()
SECONDARY_USER = os.environ.get("SECONDARY_USER", "").strip()
SECONDARY_IP = os.environ.get("SECONDARY_IP", "").strip() or SECONDARY_HOST
SECONDARY_ICON = os.environ.get("SECONDARY_ICON", "\U0001f4bb").strip() or "\U0001f4bb"
SECONDARY_DISK_PATHS = _env_paths("SECONDARY_DISK_PATHS", ["/"])
SECONDARY_PORT = _env_int("SECONDARY_SSH_PORT", 22)
SECONDARY_ENABLED = bool(SECONDARY_HOST and SECONDARY_USER)

# Display timezone, Quick Apps file, live refresh & watchdog tuning.
BOT_TZ_NAME = os.environ.get("BOT_TIMEZONE", "UTC").strip() or "UTC"
BOT_TZ, _ = _load_tz(BOT_TZ_NAME)
APPS_CONFIG_PATH = os.environ.get("APPS_CONFIG", "/etc/server-stats-bot-apps.json").strip()

LIVE_REFRESH_SEC = max(1.5, _env_float("LIVE_REFRESH_SEC", 2.0))
LIVE_MAX_TICKS = max(1, _env_int("LIVE_MAX_TICKS", 150))
LIVE_MAX_SEC = max(10.0, _env_float("LIVE_MAX_SEC", 305.0))

WATCHDOG_INTERVAL_SEC = max(10, _env_int("WATCHDOG_INTERVAL_SEC", 30))
ALERT_COOLDOWN_SEC = max(60, _env_int("ALERT_COOLDOWN_SEC", 900))
ALERT_CPU_TEMP_C = _env_float("ALERT_CPU_TEMP_C", 80.0)
ALERT_RAM_PCT = _env_float("ALERT_RAM_PCT", 90.0)
ALERT_DISK_PCT = _env_float("ALERT_DISK_PCT", 90.0)
ALERT_BAT_LOW_PCT = _env_int("ALERT_BAT_LOW_PCT", 40)

LIVE_LOCK = threading.Lock()
LIVE_SESSIONS = {}

NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")
HOST_MAP = {"p": PRIMARY_NAME, "s": SECONDARY_NAME}
VALID_ACTIONS = ("start", "stop", "restart")


def fmt_ts():
    now = datetime.now(BOT_TZ)
    tz_label = now.tzname() or BOT_TZ_NAME
    return f"{now.strftime('%H:%M:%S')} {tz_label}"


def pct_dot(pct):
    try:
        p = float(pct)
    except Exception:
        return "\u26aa"
    if p < 70.0:
        return "\U0001f7e2"
    if p <= 85.0:
        return "\U0001f7e1"
    return "\U0001f534"


def make_bar(pct, width=10):
    try:
        p = max(0.0, min(100.0, float(pct)))
    except Exception:
        p = 0.0
    filled = round((p / 100.0) * width)
    return "[" + ("\u2593" * filled) + ("\u2591" * (width - filled)) + "]"


def host_header_label(name, ip):
    return f"{name} ({ip})" if ip else name


def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def tg_api(method, payload=None, timeout=35):
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{TG_BASE}/{method}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else {}


def load_apps_config():
    """Load optional Quick Apps & SMB share entries from APPS_CONFIG_PATH."""
    empty = {"apps": [], "smb": [], "notes": "", "loaded": False}
    if not APPS_CONFIG_PATH or not os.path.isfile(APPS_CONFIG_PATH):
        return empty
    try:
        with open(APPS_CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        apps = []
        for item in raw.get("apps") or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            apps.append(
                {
                    "name": str(item["name"]),
                    "label": str(item.get("label") or item["name"]),
                    "host": str(item.get("host") or "").strip(),
                    "lan_url": str(item.get("lan_url") or "").strip(),
                    "ts_url": str(item.get("ts_url") or "").strip(),
                    "note": str(item.get("note") or "").strip(),
                }
            )
        smb = []
        for item in raw.get("smb") or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            smb.append(
                {
                    "name": str(item["name"]),
                    "host": str(item.get("host") or "").strip(),
                    "lan_path": str(item.get("lan_path") or "").strip(),
                    "ts_path": str(item.get("ts_path") or "").strip(),
                    "note": str(item.get("note") or "").strip(),
                }
            )
        notes = str(raw.get("notes") or "").strip()
        return {"apps": apps, "smb": smb, "notes": notes, "loaded": True}
    except Exception as e:
        log(f"warn: failed to load APPS_CONFIG ({APPS_CONFIG_PATH}): {e}")
        return empty


def is_valid_url(url):
    return isinstance(url, str) and (url.startswith("http://") or url.startswith("https://"))


def _ssh_base():
    return [
        "ssh",
        "-p", str(SECONDARY_PORT),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", "StrictHostKeyChecking=accept-new",
        f"{SECONDARY_USER}@{SECONDARY_HOST}",
    ]


def collect_local(disk_paths=None):
    if disk_paths is None:
        disk_paths = PRIMARY_DISK_PATHS

    def read_txt(p):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                return f.read().strip()
        except Exception:
            return None

    def cpu_stat():
        line = read_txt("/proc/stat").splitlines()[0]
        vals = [int(x) for x in line.split()[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return idle, sum(vals)

    i1, t1 = cpu_stat()
    time.sleep(0.5)
    i2, t2 = cpu_stat()
    dt = max(1, t2 - t1)
    cpu_pct = round(100.0 * (1.0 - (i2 - i1) / dt), 1)
    load_parts = (read_txt("/proc/loadavg") or "0 0 0").split()[:3]

    mhzs = []
    for ln in (read_txt("/proc/cpuinfo") or "").splitlines():
        if ln.startswith("cpu MHz"):
            try:
                mhzs.append(float(ln.split(":", 1)[1]))
            except Exception:
                pass
    cpu_mhz = round(sum(mhzs) / len(mhzs)) if mhzs else None

    mem = {}
    for ln in (read_txt("/proc/meminfo") or "").splitlines():
        parts = ln.split()
        if len(parts) >= 2:
            mem[parts[0].rstrip(":")] = int(parts[1])
    mem_tot_gb = round(mem.get("MemTotal", 0) / 1048576.0, 2)
    mem_avail_gb = round(mem.get("MemAvailable", 0) / 1048576.0, 2)
    mem_used_gb = round(max(0.0, mem_tot_gb - mem_avail_gb), 2)
    mem_pct = round(100.0 * mem_used_gb / mem_tot_gb, 1) if mem_tot_gb > 0 else 0.0

    temps = {}
    hwbase = "/sys/class/hwmon"
    if os.path.isdir(hwbase):
        for entry in sorted(os.listdir(hwbase)):
            d = os.path.join(hwbase, entry)
            nm = read_txt(os.path.join(d, "name")) or entry
            vals = []
            for fn in sorted(os.listdir(d)):
                if fn.startswith("temp") and fn.endswith("_input"):
                    raw = read_txt(os.path.join(d, fn))
                    if raw and raw.lstrip("-").isdigit():
                        c = int(raw) / 1000.0
                        if 0 < c < 150:
                            vals.append(c)
            if vals:
                temps[nm] = round(max(vals), 1)
    cpu_temp = None
    for pref in ("coretemp", "k10temp", "x86_pkg_temp", "zenpower", "acpitz"):
        if pref in temps:
            cpu_temp = temps[pref]
            break
    if cpu_temp is None:
        tzbase = "/sys/class/thermal"
        if os.path.isdir(tzbase):
            for entry in sorted(os.listdir(tzbase)):
                if entry.startswith("thermal_zone"):
                    raw = read_txt(os.path.join(tzbase, entry, "temp"))
                    if raw and raw.lstrip("-").isdigit():
                        c = int(raw) / 1000.0
                        if 0 < c < 150:
                            cpu_temp = round(c, 1)
                            break

    disks = []
    for dp in disk_paths:
        if os.path.exists(dp):
            try:
                st = os.statvfs(dp)
                tot = st.f_blocks * st.f_frsize
                avail = st.f_bavail * st.f_frsize
                used = tot - (st.f_bfree * st.f_frsize)
                eff = used + avail
                pct = round(100.0 * used / eff, 1) if eff > 0 else 0.0
                disks.append(
                    {
                        "path": dp,
                        "used_gb": round(used / (1024 ** 3), 1),
                        "total_gb": round(tot / (1024 ** 3), 1),
                        "pct": pct,
                    }
                )
            except Exception:
                pass

    power = None
    psbase = "/sys/class/power_supply"
    if os.path.isdir(psbase) and os.listdir(psbase):
        ac_on = None
        bat_cap = None
        bat_st = None
        for entry in sorted(os.listdir(psbase)):
            d = os.path.join(psbase, entry)
            ptype = read_txt(os.path.join(d, "type"))
            if ptype == "Mains" or entry.startswith("AC"):
                v = read_txt(os.path.join(d, "online"))
                if v is not None and v.isdigit():
                    ac_on = int(v)
            elif ptype == "Battery" or entry.startswith("BAT"):
                c = read_txt(os.path.join(d, "capacity"))
                s = read_txt(os.path.join(d, "status"))
                if c is not None and c.isdigit():
                    bat_cap = int(c)
                if s:
                    bat_st = s
        if ac_on is not None or bat_cap is not None:
            power = {"ac_online": ac_on, "bat_cap": bat_cap, "bat_status": bat_st}

    up_raw = (read_txt("/proc/uptime") or "0").split()[0]
    up_sec = int(float(up_raw))
    boot_id = read_txt("/proc/sys/kernel/random/boot_id") or ""

    containers = []
    try:
        res = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Status}}"],
            capture_output=True,
            text=True,
            timeout=6,
        )
        if res.returncode == 0:
            for ln in res.stdout.splitlines():
                parts = ln.split("\t")
                if len(parts) >= 3:
                    containers.append({"name": parts[0], "state": parts[1], "status": parts[2]})
    except Exception:
        pass

    return {
        "ok": True,
        "host": socket.gethostname(),
        "cpu_pct": cpu_pct,
        "load": " ".join(load_parts),
        "cpu_mhz": cpu_mhz,
        "cpu_temp": cpu_temp,
        "temps": temps,
        "mem_used_gb": mem_used_gb,
        "mem_total_gb": mem_tot_gb,
        "mem_pct": mem_pct,
        "disks": disks,
        "power": power,
        "uptime_sec": up_sec,
        "boot_id": boot_id,
        "containers": containers,
    }


REMOTE_SCRIPT_BODY = r"""
import json, os, socket, subprocess, time
def read_txt(p):
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception:
        return None
def cpu_stat():
    vals = [int(x) for x in read_txt("/proc/stat").splitlines()[0].split()[1:]]
    return vals[3] + (vals[4] if len(vals) > 4 else 0), sum(vals)
i1, t1 = cpu_stat()
time.sleep(0.5)
i2, t2 = cpu_stat()
cpu_pct = round(100.0 * (1.0 - (i2 - i1) / max(1, t2 - t1)), 1)
load_parts = (read_txt("/proc/loadavg") or "0 0 0").split()[:3]
mhzs = [float(ln.split(":", 1)[1]) for ln in (read_txt("/proc/cpuinfo") or "").splitlines() if ln.startswith("cpu MHz")]
cpu_mhz = round(sum(mhzs) / len(mhzs)) if mhzs else None
mem = {ln.split()[0].rstrip(":"): int(ln.split()[1]) for ln in (read_txt("/proc/meminfo") or "").splitlines() if len(ln.split()) >= 2}
mem_tot = round(mem.get("MemTotal", 0) / 1048576.0, 2)
mem_used = round(max(0.0, mem_tot - mem.get("MemAvailable", 0) / 1048576.0), 2)
mem_pct = round(100.0 * mem_used / mem_tot, 1) if mem_tot > 0 else 0.0
temps = {}
if os.path.isdir("/sys/class/hwmon"):
    for e in sorted(os.listdir("/sys/class/hwmon")):
        d = os.path.join("/sys/class/hwmon", e)
        nm = read_txt(os.path.join(d, "name")) or e
        vals = []
        for fn in sorted(os.listdir(d)):
            if fn.startswith("temp") and fn.endswith("_input"):
                raw = read_txt(os.path.join(d, fn))
                if raw and raw.lstrip("-").isdigit():
                    c = int(raw) / 1000.0
                    if 0 < c < 150:
                        vals.append(c)
        if vals:
            temps[nm] = round(max(vals), 1)
cpu_temp = next((temps[p] for p in ("coretemp", "k10temp", "x86_pkg_temp", "zenpower", "acpitz") if p in temps), None)
if cpu_temp is None and os.path.isdir("/sys/class/thermal"):
    for e in sorted(os.listdir("/sys/class/thermal")):
        if e.startswith("thermal_zone"):
            raw = read_txt(os.path.join("/sys/class/thermal", e, "temp"))
            if raw and raw.lstrip("-").isdigit():
                c = int(raw) / 1000.0
                if 0 < c < 150:
                    cpu_temp = round(c, 1)
                    break
disks = []
for dp in DISK_PATHS:
    if os.path.exists(dp):
        try:
            st = os.statvfs(dp)
            tot = st.f_blocks * st.f_frsize
            avail = st.f_bavail * st.f_frsize
            used = tot - (st.f_bfree * st.f_frsize)
            disks.append({"path": dp, "used_gb": round(used / (1024 ** 3), 1), "total_gb": round(tot / (1024 ** 3), 1), "pct": round(100.0 * used / max(1, used + avail), 1)})
        except Exception:
            pass
power = None
psbase = "/sys/class/power_supply"
if os.path.isdir(psbase):
    ac_on = bat_cap = bat_st = None
    for e in sorted(os.listdir(psbase)):
        d = os.path.join(psbase, e)
        pt = read_txt(os.path.join(d, "type"))
        if pt == "Mains" or e.startswith("AC"):
            v = read_txt(os.path.join(d, "online"))
            if v and v.isdigit(): ac_on = int(v)
        elif pt == "Battery" or e.startswith("BAT"):
            c = read_txt(os.path.join(d, "capacity"))
            s = read_txt(os.path.join(d, "status"))
            if c and c.isdigit(): bat_cap = int(c)
            if s: bat_st = s
    if ac_on is not None or bat_cap is not None:
        power = {"ac_online": ac_on, "bat_cap": bat_cap, "bat_status": bat_st}
up_sec = int(float((read_txt("/proc/uptime") or "0").split()[0]))
boot_id = read_txt("/proc/sys/kernel/random/boot_id") or ""
containers = []
try:
    res = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Status}}"], capture_output=True, text=True, timeout=6)
    if res.returncode == 0:
        for ln in res.stdout.splitlines():
            ps = ln.split("\t")
            if len(ps) >= 3: containers.append({"name": ps[0], "state": ps[1], "status": ps[2]})
except Exception:
    pass
print(json.dumps({"ok": True, "host": socket.gethostname(), "cpu_pct": cpu_pct, "load": " ".join(load_parts), "cpu_mhz": cpu_mhz, "cpu_temp": cpu_temp, "temps": temps, "mem_used_gb": mem_used, "mem_total_gb": mem_tot, "mem_pct": mem_pct, "disks": disks, "power": power, "uptime_sec": up_sec, "boot_id": boot_id, "containers": containers}))
"""


def collect_secondary():
    if not SECONDARY_ENABLED:
        return {"ok": False, "host": SECONDARY_NAME, "error": "secondary host not configured"}
    script = f"DISK_PATHS = {SECONDARY_DISK_PATHS!r}\n" + REMOTE_SCRIPT_BODY
    try:
        res = subprocess.run(
            _ssh_base() + ["python3", "-"],
            input=script,
            capture_output=True,
            text=True,
            timeout=12,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            return {"ok": False, "host": SECONDARY_NAME, "error": err[:180]}
        return json.loads(res.stdout.strip())
    except Exception as e:
        return {"ok": False, "host": SECONDARY_NAME, "error": str(e)[:180]}


def fmt_uptime(sec):
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d > 0:
        return f"{d}d {h}h {m}m"
    return f"{h}h {m}m"


def fmt_disk_label(path, total_disks):
    if total_disks == 1 and path == "/":
        return "DISK"
    if path == "/":
        return "/   "
    base = os.path.basename(path.rstrip("/")) or path
    return base[:4].upper().ljust(4)


def fmt_host_block(label, icon, m):
    if not m or not m.get("ok"):
        err = html.escape((m or {}).get("error", "unreachable"))
        return f"{icon} <b>{html.escape(label)}</b> \u00b7 \U0001f534 <b>OFFLINE</b>\n<code>{err}</code>"
    ctrs = m.get("containers") or []
    running = sum(1 for c in ctrs if c.get("state") == "running")
    cpu_pct = m.get("cpu_pct", 0)
    cpu_temp = m.get("cpu_temp")
    t_str = f"{cpu_temp}\u00b0C" if cpu_temp is not None else "n/a"
    load_parts = str(m.get("load") or "").split()
    load1 = load_parts[0] if load_parts else "n/a"
    mem_pct = m.get("mem_pct", 0)
    lines_out = [
        f"{icon} <b>{html.escape(label)}</b> \u00b7 up {fmt_uptime(m.get('uptime_sec', 0))}",
        f"{pct_dot(cpu_pct)} <code>CPU  {make_bar(cpu_pct)} {int(round(cpu_pct)):3d}% \u00b7 {html.escape(t_str)}</code>",
        f"{pct_dot(mem_pct)} <code>RAM  {make_bar(mem_pct)} {int(round(mem_pct)):3d}% \u00b7 {m['mem_used_gb']} / {m['mem_total_gb']} GB</code>",
    ]
    disks = m.get("disks") or []
    for d in disks:
        dp = d.get("path", "/")
        dlbl = fmt_disk_label(dp, len(disks))
        dpct = d.get("pct", 0)
        lines_out.append(
            f"{pct_dot(dpct)} <code>{html.escape(dlbl)} {make_bar(dpct)} {int(round(dpct)):3d}% \u00b7 {d['used_gb']} / {d['total_gb']} GB</code>"
        )
    pwr = m.get("power")
    if pwr:
        ac_on = pwr.get("ac_online")
        ac_txt = "AC ON" if ac_on == 1 else ("AC OFF" if ac_on == 0 else "AC ?")
        bat_cap = pwr.get("bat_cap")
        bat_st = pwr.get("bat_status") or ""
        bat_txt = f"{bat_cap}% {bat_st}".strip() if bat_cap is not None else "n/a"
        p_dot = (
            "\u26a1"
            if (ac_on == 1 and (bat_cap is None or bat_cap >= ALERT_BAT_LOW_PCT))
            else ("\U0001f7e1" if (bat_cap is not None and bat_cap >= ALERT_BAT_LOW_PCT) else "\U0001f534")
        )
        lines_out.append(
            f"{p_dot} <code>PWR  {html.escape(ac_txt)} \u00b7 \U0001f50b {html.escape(bat_txt)}</code>"
        )
    d_dot = "\U0001f433" if running == len(ctrs) else "\U0001f7e1"
    lines_out.append(f"{d_dot} <code>DOCK {running}/{len(ctrs)} running \u00b7 load {html.escape(load1)}</code>")
    return "\n".join(lines_out)


def list_host_containers(hk):
    if hk == "p":
        cmd = ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Status}}"]
        timeout = 8
    elif hk == "s" and SECONDARY_ENABLED:
        cmd = _ssh_base() + ["docker ps -a --format '{{.Names}}\t{{.State}}\t{{.Status}}'"]
        timeout = 10
    else:
        return []
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return []
    if res.returncode != 0:
        return []
    out = []
    for ln in res.stdout.splitlines():
        parts = ln.split("\t", 2)
        if len(parts) == 3:
            out.append({"name": parts[0], "state": parts[1], "status": parts[2]})
    return out


def exec_container_action(hk, action, name):
    if hk not in HOST_MAP:
        return False, "Invalid host"
    if hk == "s" and not SECONDARY_ENABLED:
        return False, "Secondary host not configured"
    if action not in VALID_ACTIONS:
        return False, "Invalid action"
    if not name or not NAME_RE.match(name):
        return False, "Invalid container name"
    host_label = HOST_MAP[hk]
    live = [c["name"] for c in list_host_containers(hk)]
    if name not in live:
        return False, f"Container not found on {host_label}: {name}"
    if hk == "p":
        cmd = ["docker", action, name]
    else:
        cmd = _ssh_base() + ["docker", action, name]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode == 0:
            past = {"start": "Started", "stop": "Stopped", "restart": "Restarted"}[action]
            return True, f"\u2705 {past} {name} on {host_label}"
        err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        return False, f"\u274c {action} {name} failed: {err[:120]}"
    except Exception as e:
        return False, f"\u274c {action} {name} error: {str(e)[:120]}"


def fmt_containers_block(label, icon, m):
    if not m or not m.get("ok"):
        return f"{icon} <b>{html.escape(label)}</b>: \U0001f534 OFFLINE"
    ctrs = m.get("containers") or []
    if not ctrs:
        return f"{icon} <b>{html.escape(label)}</b>: no containers"
    rows = [f"{icon} <b>{html.escape(label)} Containers ({len(ctrs)})</b>"]
    for c in ctrs:
        dot = "\U0001f7e2" if c.get("state") == "running" else "\U0001f534"
        rows.append(f"{dot} <code>{html.escape(c['name'])}</code> \u2014 {html.escape(c['status'])}")
    return "\n".join(rows)


def _pair_rows(items):
    return [items[i:i + 2] for i in range(0, len(items), 2)]


def fmt_apps_chooser(cfg):
    if not cfg["loaded"] or (not cfg["apps"] and not cfg["smb"]):
        return (
            "\U0001f4f1 <b>Quick Apps</b>\n\n"
            f"No apps configured yet.\nCopy <code>apps.example.json</code> to <code>{html.escape(APPS_CONFIG_PATH)}</code> "
            "and add your LAN/Tailscale URLs and SMB paths."
        )
    return "\U0001f4f1 <b>Quick Apps</b> \u2014 choose your network:"


def fmt_apps_net(net, cfg):
    if not cfg["loaded"] or (not cfg["apps"] and not cfg["smb"]):
        return fmt_apps_chooser(cfg)
    url_key = "ts_url" if net == "ts" else "lan_url"
    smb_key = "ts_path" if net == "ts" else "lan_path"
    title = "\U0001f512 <b>Tailscale Apps</b>" if net == "ts" else "\U0001f3e0 <b>Local (LAN) Apps</b>"
    lines = [title, ""]
    grouped = {}
    for app in cfg["apps"]:
        url = app.get(url_key, "")
        if not url:
            continue
        grp = app.get("host") or "Apps"
        grouped.setdefault(grp, []).append((app, url))
    for grp, entries in grouped.items():
        lines.append(f"\U0001f5a5 <b>{html.escape(grp)}</b>")
        for app, url in entries:
            note = f" \u00b7 {html.escape(app['note'])}" if app.get("note") else ""
            lines.append(f"\u2022 <b>{html.escape(app['name'])}:</b> {html.escape(url)}{note}")
        lines.append("")
    smb_entries = [(s, s.get(smb_key, "")) for s in cfg["smb"] if s.get(smb_key)]
    if smb_entries:
        smb_title = "SMB Shares (Tailscale)" if net == "ts" else "SMB Shares (LAN)"
        lines.append(f"\U0001f4c2 <b>{smb_title}</b>")
        for s, path in smb_entries:
            note = f" \u00b7 {html.escape(s['note'])}" if s.get("note") else ""
            lines.append(f"\u2022 <b>{html.escape(s['name'])}:</b> <code>{html.escape(path)}</code>{note}")
    return "\n".join(lines).strip()


def fmt_copy_block(mode, cfg):
    if not cfg["loaded"] or (not cfg["apps"] and not cfg["smb"]):
        return fmt_apps_chooser(cfg)
    titles = {
        "copy_lan": "\U0001f4cb <b>Copy Local (LAN) Links</b>",
        "copy_ts": "\U0001f4cb <b>Copy Tailscale Links</b>",
        "copy_all": "\U0001f4cb <b>Copy All Links</b>",
    }
    text = (
        f"{titles.get(mode, titles['copy_all'])}\n"
        "<i>Tap any button below to copy straight to clipboard.</i>"
    )
    if cfg.get("notes"):
        text += f"\n<i>{html.escape(cfg['notes'])}</i>"
    return text


def nav_rows(view, live=False):
    top_row = [{"text": f"{PRIMARY_ICON} {PRIMARY_NAME}", "callback_data": "view:primary"}]
    if SECONDARY_ENABLED:
        top_row.append({"text": f"{SECONDARY_ICON} {SECONDARY_NAME}", "callback_data": "view:secondary"})
        top_row.append({"text": "\U0001f5a5 Both", "callback_data": "view:both"})
    rows = [
        top_row,
        [
            {"text": "\U0001f433 Containers", "callback_data": "view:containers"},
            {"text": "\U0001f4f1 Apps", "callback_data": "view:apps"},
            {"text": "\U0001f504 Refresh", "callback_data": f"refresh:{view}"},
        ],
    ]
    if view in ("both", "primary", "secondary"):
        if live:
            rows.append([{"text": "\u23f9 Live OFF", "callback_data": f"live:off:{view}"}])
        else:
            rows.append([{"text": "\U0001f4e1 Live ON", "callback_data": f"live:on:{view}"}])
    return rows


def make_markup(view, prim=None, sec=None, live=False, cfg=None):
    if view == "apps":
        return {
            "inline_keyboard": [
                [
                    {"text": "\U0001f3e0 Local (LAN)", "callback_data": "view:apps_lan"},
                    {"text": "\U0001f512 Tailscale", "callback_data": "view:apps_ts"},
                ],
                [
                    {"text": "\U0001f4cb Copy Links", "callback_data": "view:copy_all"},
                    {"text": "\u2b05\ufe0f Status", "callback_data": "view:both"},
                ],
            ]
        }

    if view in ("apps_lan", "apps_ts"):
        cfg = cfg or load_apps_config()
        url_key = "lan_url" if view == "apps_lan" else "ts_url"
        btns = [
            {"text": a["label"], "url": a[url_key]}
            for a in cfg["apps"]
            if is_valid_url(a.get(url_key, ""))
        ]
        rows = _pair_rows(btns)
        if view == "apps_lan":
            rows.append(
                [
                    {"text": "\U0001f4cb Copy LAN", "callback_data": "view:copy_lan"},
                    {"text": "\u2b05\ufe0f Apps", "callback_data": "view:apps"},
                    {"text": "\U0001f512 Tailscale", "callback_data": "view:apps_ts"},
                ]
            )
        else:
            rows.append(
                [
                    {"text": "\U0001f4cb Copy Tailscale", "callback_data": "view:copy_ts"},
                    {"text": "\u2b05\ufe0f Apps", "callback_data": "view:apps"},
                    {"text": "\U0001f3e0 Local (LAN)", "callback_data": "view:apps_lan"},
                ]
            )
        return {"inline_keyboard": rows}

    if view in ("copy_lan", "copy_ts"):
        cfg = cfg or load_apps_config()
        url_key = "lan_url" if view == "copy_lan" else "ts_url"
        smb_key = "lan_path" if view == "copy_lan" else "ts_path"
        app_btns = [
            {"text": f"\U0001f4cb {a['name']}", "copy_text": {"text": a[url_key]}}
            for a in cfg["apps"]
            if a.get(url_key)
        ]
        smb_btns = [
            {"text": f"\U0001f4cb {s['name']}", "copy_text": {"text": s[smb_key]}}
            for s in cfg["smb"]
            if s.get(smb_key)
        ]
        rows = _pair_rows(app_btns) + _pair_rows(smb_btns)
        if view == "copy_lan":
            rows.append(
                [
                    {"text": "\u2b05\ufe0f Local (LAN)", "callback_data": "view:apps_lan"},
                    {"text": "\u2b05\ufe0f Apps", "callback_data": "view:apps"},
                    {"text": "\U0001f512 Copy TS", "callback_data": "view:copy_ts"},
                ]
            )
        else:
            rows.append(
                [
                    {"text": "\u2b05\ufe0f Tailscale", "callback_data": "view:apps_ts"},
                    {"text": "\u2b05\ufe0f Apps", "callback_data": "view:apps"},
                    {"text": "\U0001f3e0 Copy LAN", "callback_data": "view:copy_lan"},
                ]
            )
        return {"inline_keyboard": rows}

    if view == "copy_all":
        cfg = cfg or load_apps_config()
        rows = []
        for a in cfg["apps"]:
            row = []
            if a.get("lan_url"):
                row.append({"text": f"\U0001f3e0 {a['name']}", "copy_text": {"text": a["lan_url"]}})
            if a.get("ts_url"):
                row.append({"text": f"\U0001f512 {a['name']}", "copy_text": {"text": a["ts_url"]}})
            if row:
                rows.append(row)
        for s in cfg["smb"]:
            row = []
            if s.get("lan_path"):
                row.append({"text": f"\U0001f3e0 {s['name']}", "copy_text": {"text": s["lan_path"]}})
            if s.get("ts_path"):
                row.append({"text": f"\U0001f512 {s['name']}", "copy_text": {"text": s["ts_path"]}})
            if row:
                rows.append(row)
        rows.append(
            [
                {"text": "\U0001f3e0 Local (LAN)", "callback_data": "view:apps_lan"},
                {"text": "\U0001f512 Tailscale", "callback_data": "view:apps_ts"},
                {"text": "\u2b05\ufe0f Apps", "callback_data": "view:apps"},
            ]
        )
        return {"inline_keyboard": rows}

    rows = []
    if view == "containers":
        btns = []
        for hk, m in (("p", prim), ("s", sec)):
            if m and m.get("ok"):
                for c in m.get("containers") or []:
                    name = c.get("name") or ""
                    if not NAME_RE.match(name):
                        continue
                    cb = f"c:{hk}:{name}"
                    if len(cb.encode("utf-8")) > 64:
                        continue
                    dot = "\U0001f7e2" if c.get("state") == "running" else "\U0001f534"
                    btns.append({"text": f"{dot} {name}", "callback_data": cb})
        rows.extend(_pair_rows(btns))
    rows.extend(nav_rows(view, live=live))
    return {"inline_keyboard": rows}


def render_view(view, live=False):
    if view == "links":
        view = "apps"
    if view in ("apps", "apps_lan", "apps_ts", "copy_all", "copy_lan", "copy_ts"):
        cfg = load_apps_config()
        if view == "apps":
            return fmt_apps_chooser(cfg), make_markup("apps", cfg=cfg)
        if view == "apps_lan":
            return fmt_apps_net("lan", cfg), make_markup("apps_lan", cfg=cfg)
        if view == "apps_ts":
            return fmt_apps_net("ts", cfg), make_markup("apps_ts", cfg=cfg)
        return fmt_copy_block(view, cfg), make_markup(view, cfg=cfg)

    ts = fmt_ts()
    prim = sec = None
    prim_label = host_header_label(PRIMARY_NAME, PRIMARY_IP)
    sec_label = host_header_label(SECONDARY_NAME, SECONDARY_IP)

    if view == "secondary" and not SECONDARY_ENABLED:
        view = "primary"

    if view == "primary":
        prim = collect_local()
        body = fmt_host_block(prim_label, PRIMARY_ICON, prim)
    elif view == "secondary":
        sec = collect_secondary()
        body = fmt_host_block(sec_label, SECONDARY_ICON, sec)
    elif view == "containers":
        prim = collect_local()
        blocks = [fmt_containers_block(PRIMARY_NAME, PRIMARY_ICON, prim)]
        if SECONDARY_ENABLED:
            sec = collect_secondary()
            blocks.append(fmt_containers_block(SECONDARY_NAME, SECONDARY_ICON, sec))
        body = "\n\n".join(blocks) + "\n\n<i>Tap a container below to Start / Stop / Restart:</i>"
    else:
        view = "both" if SECONDARY_ENABLED else "primary"
        prim = collect_local()
        blocks = [fmt_host_block(prim_label, PRIMARY_ICON, prim)]
        if SECONDARY_ENABLED:
            sec = collect_secondary()
            blocks.append(fmt_host_block(sec_label, SECONDARY_ICON, sec))
        body = "\n\n".join(blocks)

    live_secs = int(round(LIVE_REFRESH_SEC))
    live_badge = f" \u00b7 \U0001f4e1 <b>LIVE ({live_secs}s)</b>" if live else ""
    text = f"{body}\n\n<i>Updated {ts}</i>{live_badge}"
    if len(text) > 3950:
        text = text[:3950] + "\n..."
    return text, make_markup(view, prim=prim, sec=sec, live=live)


def render_container_card(hk, name):
    ts = fmt_ts()
    if hk not in HOST_MAP or not NAME_RE.match(name):
        return "Invalid container.", {"inline_keyboard": [[{"text": "\u2b05\ufe0f Containers", "callback_data": "view:containers"}]]}
    label_txt = host_header_label(PRIMARY_NAME, PRIMARY_IP) if hk == "p" else host_header_label(SECONDARY_NAME, SECONDARY_IP)
    icon = PRIMARY_ICON if hk == "p" else SECONDARY_ICON
    label = f"{icon} {html.escape(label_txt)}"
    ctrs = list_host_containers(hk)
    match = next((c for c in ctrs if c["name"] == name), None)
    kb = []
    if match:
        running = match.get("state") == "running"
        dot = "\U0001f7e2" if running else "\U0001f534"
        text = (
            f"{label}\n"
            f"\U0001f433 <b>{html.escape(name)}</b>\n"
            f"\u2022 <b>State:</b> {dot} <code>{html.escape(match['state'])}</code> ({html.escape(match['status'])})\n\n"
            f"<i>Updated: {ts}</i>"
        )
        act_row = []
        if running:
            cb_stop = f"do:{hk}:stop:{name}"
            if len(cb_stop.encode("utf-8")) <= 64:
                act_row.append({"text": "\u23f9 Stop", "callback_data": cb_stop})
        else:
            cb_start = f"do:{hk}:start:{name}"
            if len(cb_start.encode("utf-8")) <= 64:
                act_row.append({"text": "\u25b6\ufe0f Start", "callback_data": cb_start})
        cb_rst = f"do:{hk}:restart:{name}"
        if len(cb_rst.encode("utf-8")) <= 64:
            act_row.append({"text": "\U0001f504 Restart", "callback_data": cb_rst})
        if act_row:
            kb.append(act_row)
    else:
        text = (
            f"{label}\n"
            f"\U0001f433 <b>{html.escape(name)}</b>\n"
            f"\u2022 <b>State:</b> \u2753 Not found\n\n"
            f"<i>Updated: {ts}</i>"
        )
    nav_row = [{"text": "\u2b05\ufe0f Containers", "callback_data": "view:containers"}]
    cb_self = f"c:{hk}:{name}"
    if len(cb_self.encode("utf-8")) <= 64:
        nav_row.append({"text": "\U0001f504 Refresh", "callback_data": cb_self})
    kb.append(nav_row)
    return text, {"inline_keyboard": kb}


def handle_message(msg):
    chat_id = (msg.get("chat") or {}).get("id")
    if str(chat_id) != TG_CHAT_ID:
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return
    cmd = text.split()[0].split("@")[0].lower()
    view_map = {
        "/start": "both",
        "/status": "both",
        "/primary": "primary",
        "/secondary": "secondary",
        f"/{PRIMARY_NAME.lower()}": "primary",
        f"/{SECONDARY_NAME.lower()}": "secondary",
        "/containers": "containers",
        "/apps": "apps",
        "/links": "apps",
    }
    if cmd in view_map:
        v = view_map[cmd]
        body, mk = render_view(v)
        tg_api(
            "sendMessage",
            {
                "chat_id": TG_CHAT_ID,
                "text": body,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_markup": mk,
            },
        )


def _edit_card(chat_id, message_id, body, mk):
    try:
        tg_api(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": body,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_markup": mk,
            },
        )
        return ("ok", 0)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        low = err_body.lower()
        if e.code == 429:
            retry_after = 5
            try:
                j = json.loads(err_body)
                retry_after = int((j.get("parameters") or {}).get("retry_after") or 5)
            except Exception:
                pass
            log(f"warn: editMessageText 429 retry_after={retry_after}")
            return ("ratelimit", retry_after)
        if "message is not modified" in low:
            return ("not_modified", 0)
        if "message to edit not found" in low or "chat not found" in low:
            log(f"warn: editMessageText gone: {err_body[:120]}")
            return ("gone", 0)
        log(f"warn: editMessageText HTTP {e.code}: {err_body[:160]}")
        return ("error", 0)
    except Exception as e:
        log(f"warn: editMessageText err: {e}")
        return ("error", 0)


def _answer_cb(cb_id, text=None, show_alert=False):
    try:
        payload = {"callback_query_id": cb_id}
        if text:
            payload["text"] = text[:190]
            payload["show_alert"] = bool(show_alert)
        tg_api("answerCallbackQuery", payload)
    except Exception:
        pass


def handle_callback(cb):
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if str(chat_id) != TG_CHAT_ID:
        return
    data = cb.get("data") or ""
    msg_id = msg.get("message_id")
    if not msg_id:
        return
    key = (str(chat_id), int(msg_id))
    if data.startswith("view:") or data.startswith("refresh:"):
        _, view = data.split(":", 1)
        if view == "links":
            view = "apps"
        valid_views = (
            "primary",
            "secondary",
            "both",
            "containers",
            "apps",
            "apps_lan",
            "apps_ts",
            "copy_all",
            "copy_lan",
            "copy_ts",
        )
        if view not in valid_views:
            return
        with LIVE_LOCK:
            if view in ("containers", "apps", "apps_lan", "apps_ts", "copy_all", "copy_lan", "copy_ts"):
                LIVE_SESSIONS.pop(key, None)
                is_live = False
            elif key in LIVE_SESSIONS:
                LIVE_SESSIONS[key]["view"] = view
                is_live = True
            else:
                is_live = False
        body, mk = render_view(view, live=is_live)
        if is_live:
            sig = (body, json.dumps(mk, sort_keys=True))
            with LIVE_LOCK:
                if key in LIVE_SESSIONS:
                    LIVE_SESSIONS[key]["last_sig"] = sig
                    LIVE_SESSIONS[key]["next_at"] = time.monotonic() + LIVE_REFRESH_SEC
        _edit_card(chat_id, msg_id, body, mk)
        _answer_cb(cb_id)
    elif data.startswith("live:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, mode, view = parts
        if view not in ("primary", "secondary", "both"):
            return
        if mode == "on":
            body, mk = render_view(view, live=True)
            sig = (body, json.dumps(mk, sort_keys=True))
            with LIVE_LOCK:
                LIVE_SESSIONS[key] = {
                    "view": view,
                    "ticks": 0,
                    "started_at": time.monotonic(),
                    "next_at": time.monotonic() + LIVE_REFRESH_SEC,
                    "last_sig": sig,
                }
            _edit_card(chat_id, msg_id, body, mk)
            auto_min = max(1, int(round(LIVE_MAX_SEC / 60.0)))
            _answer_cb(cb_id, f"\U0001f4e1 Live ON ({int(round(LIVE_REFRESH_SEC))}s refresh, auto-off {auto_min}m)")
        elif mode == "off":
            with LIVE_LOCK:
                LIVE_SESSIONS.pop(key, None)
            body, mk = render_view(view, live=False)
            _edit_card(chat_id, msg_id, body, mk)
            _answer_cb(cb_id, "\u23f9 Live OFF")
    elif data.startswith("c:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, hk, name = parts
        if hk not in HOST_MAP or not NAME_RE.match(name):
            return
        with LIVE_LOCK:
            LIVE_SESSIONS.pop(key, None)
        body, mk = render_container_card(hk, name)
        _edit_card(chat_id, msg_id, body, mk)
        _answer_cb(cb_id)
    elif data.startswith("do:"):
        parts = data.split(":", 3)
        if len(parts) != 4:
            return
        _, hk, action, name = parts
        if hk not in HOST_MAP or action not in VALID_ACTIONS or not NAME_RE.match(name):
            _answer_cb(cb_id, "\u274c Invalid request", show_alert=True)
            return
        with LIVE_LOCK:
            LIVE_SESSIONS.pop(key, None)
        ok, toast = exec_container_action(hk, action, name)
        _answer_cb(cb_id, toast, show_alert=not ok)
        time.sleep(1.5)
        body, mk = render_container_card(hk, name)
        _edit_card(chat_id, msg_id, body, mk)


def watchdog_loop():
    cooldown = {}
    last_boots = {}
    sec_fails = 0
    sec_down = False

    def send_alert(key, text, bypass_cd=False):
        now = time.time()
        if not bypass_cd and now - cooldown.get(key, 0) < ALERT_COOLDOWN_SEC:
            return
        cooldown[key] = now
        try:
            tg_api(
                "sendMessage",
                {
                    "chat_id": TG_CHAT_ID,
                    "text": f"\U0001f6a8 <b>ALERT</b>\n{text}",
                    "parse_mode": "HTML",
                },
            )
            log(f"alert sent [{key}]")
        except Exception as e:
            log(f"warn: alert send failed [{key}]: {e}")

    while True:
        try:
            checks = [(PRIMARY_NAME, PRIMARY_ICON, False, collect_local())]
            if SECONDARY_ENABLED:
                checks.append((SECONDARY_NAME, SECONDARY_ICON, True, collect_secondary()))
            for name, icon, is_sec, m in checks:
                if is_sec:
                    if not m.get("ok"):
                        sec_fails += 1
                        if sec_fails >= 2 and not sec_down:
                            sec_down = True
                            send_alert(
                                f"{name}_offline",
                                f"{icon} <b>{html.escape(name)}</b> is OFFLINE! ({html.escape(m.get('error', 'unreachable'))})",
                                bypass_cd=True,
                            )
                        continue
                    if sec_down:
                        sec_down = False
                        send_alert(
                            f"{name}_online",
                            f"{icon} <b>{html.escape(name)}</b> is BACK ONLINE!",
                            bypass_cd=True,
                        )
                    sec_fails = 0

                bid = m.get("boot_id")
                if bid:
                    if name in last_boots and last_boots[name] != bid:
                        send_alert(
                            f"{name}_reboot",
                            f"\U0001f504 <b>{html.escape(name)}</b> rebooted! (new uptime: {fmt_uptime(m.get('uptime_sec', 0))})",
                            bypass_cd=True,
                        )
                    last_boots[name] = bid

                ct = m.get("cpu_temp")
                if ct is not None and ct >= ALERT_CPU_TEMP_C:
                    send_alert(f"{name}_temp", f"\U0001f525 <b>{html.escape(name)}</b> high CPU temp: {ct}\u00b0C")
                if m.get("mem_pct", 0) >= ALERT_RAM_PCT:
                    send_alert(
                        f"{name}_ram",
                        f"\U0001f9e0 <b>{html.escape(name)}</b> high RAM usage: {m['mem_pct']}% ({m['mem_used_gb']}/{m['mem_total_gb']} GB)",
                    )
                for d in m.get("disks") or []:
                    if d.get("pct", 0) >= ALERT_DISK_PCT:
                        send_alert(
                            f"{name}_disk_{d['path']}",
                            f"\U0001f4be <b>{html.escape(name)}</b> disk {html.escape(d['path'])} at {d['pct']}%",
                        )
                pwr = m.get("power")
                if pwr:
                    if pwr.get("ac_online") == 0 or pwr.get("bat_status") == "Discharging":
                        send_alert(
                            f"{name}_ac",
                            f"\U0001f50b <b>{html.escape(name)}</b> on battery / AC unplugged! (BAT {pwr.get('bat_cap')}% {pwr.get('bat_status')})",
                        )
                    elif pwr.get("bat_cap") is not None and pwr.get("bat_cap") < ALERT_BAT_LOW_PCT:
                        send_alert(
                            f"{name}_bat_low",
                            f"\U0001faab <b>{html.escape(name)}</b> low battery: {pwr.get('bat_cap')}%",
                        )
        except Exception as e:
            log(f"warn: watchdog error: {e}")
        time.sleep(WATCHDOG_INTERVAL_SEC)


def live_loop():
    while True:
        try:
            now = time.monotonic()
            due = []
            with LIVE_LOCK:
                for k, s in list(LIVE_SESSIONS.items()):
                    if now >= s["next_at"]:
                        due.append((k, s["view"], s["ticks"], s["started_at"], s["last_sig"]))
            for k, view, ticks, started_at, last_sig in due:
                chat_id, msg_id = k
                if ticks >= LIVE_MAX_TICKS or (time.monotonic() - started_at) >= LIVE_MAX_SEC:
                    with LIVE_LOCK:
                        cur = LIVE_SESSIONS.get(k)
                        if not cur:
                            continue
                        LIVE_SESSIONS.pop(k, None)
                    body, mk = render_view(view, live=False)
                    _edit_card(chat_id, msg_id, body, mk)
                    continue
                body, mk = render_view(view, live=True)
                sig = (body, json.dumps(mk, sort_keys=True))
                with LIVE_LOCK:
                    cur = LIVE_SESSIONS.get(k)
                    if not cur or cur["view"] != view:
                        continue
                if sig == last_sig:
                    with LIVE_LOCK:
                        cur = LIVE_SESSIONS.get(k)
                        if cur and cur["view"] == view:
                            cur["ticks"] += 1
                            cur["next_at"] = time.monotonic() + LIVE_REFRESH_SEC
                    continue
                status, retry_after = _edit_card(chat_id, msg_id, body, mk)
                with LIVE_LOCK:
                    cur = LIVE_SESSIONS.get(k)
                    if not cur or cur["view"] != view:
                        continue
                    if status == "gone":
                        LIVE_SESSIONS.pop(k, None)
                    elif status == "ratelimit":
                        cur["next_at"] = time.monotonic() + max(LIVE_REFRESH_SEC, float(retry_after) + 1.0)
                    else:
                        if status == "ok":
                            cur["last_sig"] = sig
                        cur["ticks"] += 1
                        cur["next_at"] = time.monotonic() + LIVE_REFRESH_SEC
        except Exception as e:
            log(f"warn: live_loop error: {e}")
        time.sleep(0.5)


def main():
    mode = f"primary={PRIMARY_NAME}, secondary={SECONDARY_NAME if SECONDARY_ENABLED else 'disabled'}"
    log(f"server-stats-bot started ({mode})")
    threading.Thread(target=watchdog_loop, daemon=True).start()
    threading.Thread(target=live_loop, daemon=True).start()
    offset = 0
    while True:
        try:
            resp = tg_api(
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=35,
            )
            for upd in resp.get("result") or []:
                offset = max(offset, int(upd["update_id"]) + 1)
                if "callback_query" in upd:
                    handle_callback(upd["callback_query"])
                elif "message" in upd:
                    handle_message(upd["message"])
        except Exception as e:
            log(f"warn: getUpdates error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
