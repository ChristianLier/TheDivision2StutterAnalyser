#!/usr/bin/env python3
"""d2hunt - passive stutter flight recorder + analyzer for The Division 2 on Linux (Proton, AMD GPU).

HOW IT STAYS AWAY FROM THE ANTI-CHEAT
  It runs as a separate, normal-user process and only READS kernel-provided files
  (/proc, /sys, the kernel log). It never attaches to the game (no ptrace/gdb/strace/perf attach),
  never injects a library (no LD_PRELOAD, no Vulkan layer, no overlay), and never writes to the
  game's memory or files. Nothing is installed into the game or Proton prefix.

COMMANDS
  doctor    Check which probes work on this machine (run once, ideally with the game running).
  record    Sample ~10x/second into ~/d2hunt/session-*.jsonl until Ctrl+C or the game exits.
  mark      Drop a timestamp marker ("a stutter just happened"). Bind this to a hotkey.
  analyze   Detect stall episodes in a session, rank likely causes, write report.html + report.md.

Python 3.8+, standard library only.
"""
import argparse
import bisect
import collections
import glob
import html
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import threading
import time

VERSION = "1.1"
CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
DEFAULT_OUT = os.path.expanduser("~/d2hunt")
_UID = int(os.environ.get("SUDO_UID") or os.getuid())
MARKS = "/tmp/d2hunt-%d.marks" % _UID
PIDF = "/tmp/d2hunt-%d.pid" % _UID
GAME_APPID = "2221490"  # The Division 2 on Steam


# ----------------------------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------------------------
def rd(path):
    try:
        with open(path, "r", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def rdint(path):
    s = rd(path)
    try:
        return int(s.split()[0])
    except (AttributeError, ValueError, IndexError):
        return None


def sh(cmd, timeout=6):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout
    except Exception:
        return ""


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def fmt(v, nd=1, unit=""):
    if v is None:
        return "n/a"
    if abs(v) >= 1000 and nd > 0:
        nd = 0
    return ("%.*f" % (nd, v)) + unit


def clock(ts):
    return time.strftime("%H:%M:%S", time.localtime(ts)) + ("%.1f" % (ts % 1))[1:]


# ----------------------------------------------------------------------------------------------
# GPU (amdgpu sysfs)
# ----------------------------------------------------------------------------------------------
class GPU:
    def __init__(self, prefer=None):
        self.dev = None
        self.hwmon = None
        self.pci = None
        self.card = None
        cands = []
        for c in glob.glob("/sys/class/drm/card[0-9]*"):
            if "-" in os.path.basename(c):
                continue
            dev = c + "/device"
            if (rd(dev + "/vendor") or "").strip() != "0x1002":
                continue
            cands.append((rdint(dev + "/mem_info_vram_total") or 0, dev))
        cands.sort(reverse=True)  # the dGPU has far more VRAM than an iGPU
        if prefer:
            cands = [c for c in cands if prefer in c[1]] or cands
        if cands:
            self.dev = cands[0][1]
            self.card = os.path.basename(os.path.dirname(self.dev))
            self.pci = os.path.basename(os.path.realpath(self.dev))
            hw = sorted(glob.glob(self.dev + "/hwmon/hwmon*"))
            self.hwmon = hw[0] if hw else None

    def sample(self, slow):
        d = {}
        if not self.dev:
            return d
        for k, f in (("busy", "gpu_busy_percent"), ("mbusy", "mem_busy_percent"),
                     ("vram", "mem_info_vram_used"), ("gtt", "mem_info_gtt_used"),
                     ("vis", "mem_info_vis_vram_used")):
            v = rdint("%s/%s" % (self.dev, f))
            if v is not None:
                d[k] = v
        if slow:
            if self.hwmon:
                for k, files, div in (("pwr", ("power1_average", "power1_input"), 1e6),
                                      ("te", ("temp1_input",), 1e3), ("tj", ("temp2_input",), 1e3),
                                      ("tm", ("temp3_input",), 1e3), ("sclk", ("freq1_input",), 1e6),
                                      ("mclk", ("freq2_input",), 1e6), ("fan", ("fan1_input",), 1)):
                    for f in files:
                        v = rdint("%s/%s" % (self.hwmon, f))
                        if v is not None:
                            d[k] = round(v / div, 1)
                            break
            spd = (rd(self.dev + "/current_link_speed") or "").strip()
            wid = (rd(self.dev + "/current_link_width") or "").strip()
            if spd:
                d["lnk"] = "%s x%s" % (spd, wid)
        return d


# ----------------------------------------------------------------------------------------------
# system-wide sampler
# ----------------------------------------------------------------------------------------------
class SysSampler:
    DISK_RE = re.compile(r"^(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|mmcblk\d+)$")
    VM_KEYS = ("pgmajfault", "compact_stall", "pswpin", "pswpout", "pgscan_direct")

    def __init__(self):
        self.prev_cpu = None

    def sample(self, slow):
        out = {}
        st = rd("/proc/stat")
        if st:
            cur = {}
            for line in st.splitlines():
                if line.startswith("cpu"):
                    parts = line.split()
                    try:
                        cur[parts[0]] = [int(x) for x in parts[1:9]]
                    except ValueError:
                        pass
                else:
                    break
            if self.prev_cpu:
                busy = []
                agg = iow = None
                for n, v in cur.items():
                    p = self.prev_cpu.get(n)
                    if not p:
                        continue
                    d = [a - b for a, b in zip(v, p)]
                    tot = sum(d)
                    if tot <= 0:
                        continue
                    pct = 100.0 * (tot - d[3] - d[4]) / tot
                    if n == "cpu":
                        agg, iow = pct, 100.0 * d[4] / tot
                    else:
                        busy.append(pct)
                if agg is not None:
                    out["s"] = {"cpu": round(agg, 1), "iow": round(iow, 1),
                                "cmax": round(max(busy), 1) if busy else None,
                                "n90": sum(1 for b in busy if b >= 90)}
            self.prev_cpu = cur
        if slow:
            fr = []
            for f in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"):
                v = rdint(f)
                if v:
                    fr.append(v / 1000.0)
            if fr:
                out.setdefault("s", {}).update({"fmin": round(min(fr)), "favg": round(sum(fr) / len(fr)),
                                                "fmax": round(max(fr))})
        # pressure stall information (cumulative microseconds)
        q = {}
        for res in ("cpu", "io", "memory"):
            txt = rd("/proc/pressure/" + res)
            if not txt:
                continue
            for line in txt.splitlines():
                m = re.match(r"(some|full)\s.*total=(\d+)", line)
                if m:
                    q["%s_%s" % (res, m.group(1))] = int(m.group(2))
        if q:
            out["q"] = q
        # vmstat
        vm = rd("/proc/vmstat")
        if vm:
            kv = {}
            for line in vm.splitlines():
                k, _, v = line.partition(" ")
                kv[k] = v
            v = {}
            for k in self.VM_KEYS:
                if k in kv:
                    v[k] = int(kv[k])
            v["allocstall"] = sum(int(x) for k, x in kv.items() if k.startswith("allocstall"))
            v["refault"] = sum(int(x) for k, x in kv.items() if k.startswith("workingset_refault"))
            out["v"] = v
        # disks
        ds = rd("/proc/diskstats")
        if ds:
            rs = ws = rms = ioms = 0
            seen = False
            for line in ds.splitlines():
                f = line.split()
                if len(f) > 12 and self.DISK_RE.match(f[2]):
                    seen = True
                    rs += int(f[5]); rms += int(f[6]); ws += int(f[9]); ioms += int(f[12])
            if seen:
                out["d"] = {"rs": rs, "ws": ws, "rms": rms, "ioms": ioms}
        # network
        nd = rd("/proc/net/dev")
        if nd:
            rx = tx = 0
            for line in nd.splitlines()[2:]:
                name, _, rest = line.partition(":")
                name = name.strip()
                if name == "lo" or name.startswith(("veth", "docker", "virbr", "br-")):
                    continue
                f = rest.split()
                if len(f) > 8:
                    rx += int(f[0]); tx += int(f[8])
            n = {"rx": rx, "tx": tx}
            sn = rd("/proc/net/snmp")
            if sn:
                hdrs = {}
                for line in sn.splitlines():
                    f = line.split()
                    if not f:
                        continue
                    proto = f[0]
                    if proto in hdrs:
                        vals = dict(zip(hdrs[proto], f[1:]))
                        if proto == "Tcp:" and "RetransSegs" in vals:
                            n["rt"] = int(vals["RetransSegs"])
                        if proto == "Udp:":
                            n["ue"] = int(vals.get("InErrors", 0)) + int(vals.get("RcvbufErrors", 0))
                    else:
                        hdrs[proto] = f[1:]
            out["n"] = n
        if slow:
            mi = rd("/proc/meminfo")
            if mi:
                kv = {}
                for line in mi.splitlines():
                    m = re.match(r"(\w+):\s+(\d+)", line)
                    if m:
                        kv[m.group(1)] = int(m.group(2))
                out["m"] = {"avail": kv.get("MemAvailable"),
                            "swap": (kv.get("SwapTotal", 0) - kv.get("SwapFree", 0)),
                            "dirty": kv.get("Dirty"), "wb": kv.get("Writeback")}
        return out


# ----------------------------------------------------------------------------------------------
# the game process (read-only /proc probes)
# ----------------------------------------------------------------------------------------------
def find_game(pattern, min_rss=0):
    pat = pattern.lower()
    me = os.getpid()
    best = None
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == me:
            continue
        comm = (rd("/proc/%s/comm" % d) or "").strip().lower()
        if not comm:
            continue
        cmd = (rd("/proc/%s/cmdline" % d) or "").replace("\0", " ").lower()
        if pat not in comm and pat not in cmd:
            continue
        sm = rd("/proc/%s/statm" % d)
        try:
            rss = int(sm.split()[1]) * PAGE
        except (AttributeError, ValueError, IndexError):
            continue
        if rss < min_rss:
            continue
        if best is None or rss > best[0]:
            best = (rss, int(d))
    return best[1] if best else None


class ProcSampler:
    def __init__(self, pid, gpu_pci):
        self.pid = pid
        self.pci = gpu_pci
        self.prev = {}
        self.life = {}
        self.primed = False
        self.dri_fds = []
        self.paths = None
        self.ok = {}

    def scan_fds(self):
        base = "/proc/%d/fd" % self.pid
        try:
            fds = os.listdir(base)
        except OSError:
            self.ok["fd"] = False
            return None, []
        self.ok["fd"] = True
        paths = set()
        dri = []
        for fd in fds:
            try:
                tgt = os.readlink("%s/%s" % (base, fd))
            except OSError:
                continue
            paths.add(tgt)
            if tgt.startswith("/dev/dri/"):
                dri.append(fd)
        self.dri_fds = dri
        new = []
        if self.paths is not None:
            for p in paths - self.paths:
                if p.startswith(("socket:", "pipe:", "anon_inode:", "/dev/", "/proc/", "/sys/", "/memfd:")):
                    continue
                new.append(p[:200])
        self.paths = paths
        return len(fds), sorted(new)[:15]

    def fdinfo(self):
        clients = {}
        for fd in self.dri_fds:
            txt = rd("/proc/%d/fdinfo/%s" % (self.pid, fd))
            if not txt:
                continue
            kv = {}
            for line in txt.splitlines():
                k, _, v = line.partition(":")
                kv[k.strip()] = v.strip()
            if kv.get("drm-driver") != "amdgpu":
                continue
            if self.pci and kv.get("drm-pdev") and kv["drm-pdev"] != self.pci:
                continue
            clients[kv.get("drm-client-id", fd)] = kv
        if not clients:
            self.ok["fdinfo"] = False
            return None
        self.ok["fdinfo"] = True
        out = {}
        for kv in clients.values():
            for k, v in kv.items():
                if k in ("drm-client-id", "drm-pdev", "drm-driver", "drm-client-name"):
                    continue
                if not (k.startswith("drm-") or k.startswith("amd-")) or "capacity" in k:
                    continue
                m = re.match(r"^(\d+)", v)
                if not m:
                    continue
                key = (k.replace("drm-engine-", "eng_").replace("drm-memory-", "mem_")
                       .replace("drm-", "").replace("amd-", "amd_").replace("-", "_"))
                out[key] = out.get(key, 0) + int(m.group(1))
        return out

    def sample(self, dt, slow):
        pid = self.pid
        s = rd("/proc/%d/stat" % pid)
        if not s:
            return None
        r = s.rfind(")")
        rest = s[r + 2:].split()
        if len(rest) < 20:
            return None
        p = {"mn": int(rest[7]), "mj": int(rest[9]), "nt": int(rest[17])}
        sm = rd("/proc/%d/statm" % pid)
        if sm:
            p["rss"] = int(sm.split()[1]) * PAGE
        io = rd("/proc/%d/io" % pid)
        if io:
            self.ok["io"] = True
            kv = dict(l.split(": ", 1) for l in io.splitlines() if ": " in l)
            for k, n in (("rchar", "rc"), ("read_bytes", "rb"), ("write_bytes", "wb")):
                if k in kv:
                    p[n] = int(kv[k])
        else:
            self.ok["io"] = False

        # per-thread CPU time (from /proc/<pid>/task/<tid>/stat, world-readable)
        base = "/proc/%d/task" % pid
        try:
            tids = os.listdir(base)
        except OSError:
            return None
        rows = []
        newprev = {}
        for t in tids:
            ts = rd("%s/%s/stat" % (base, t))
            if not ts:
                continue
            r2 = ts.rfind(")")
            l2 = ts.find("(")
            rr = ts[r2 + 2:].split()
            if len(rr) < 13:
                continue
            tid = int(t)
            ticks = int(rr[11]) + int(rr[12])
            d = (ticks - self.prev.get(tid, ticks)) if self.primed else 0
            if d < 0:
                d = 0
            newprev[tid] = ticks
            self.life[tid] = ticks
            rows.append((d, tid, ts[l2 + 1:r2], rr[0]))
        self.prev = newprev
        self.primed = True
        tot = sum(r[0] for r in rows)
        p["cpu"] = round(tot / (CLK_TCK * dt) * 100.0, 1) if dt > 0 else None
        p["dn"] = sum(1 for r in rows if r[3] == "D")
        rows.sort(reverse=True)
        sel = {r[1]: r for r in rows[:10] if r[0] > 0}
        for r in rows:
            if r[3] == "D" and len(sel) < 20:
                sel.setdefault(r[1], r)
        top_life = sorted(newprev, key=lambda k: -self.life.get(k, 0))[:3]
        byt = {r[1]: r for r in rows}
        thr = []
        for tid, r in list(sel.items()) + [(k, byt[k]) for k in top_life if k in byt and k not in sel]:
            wch = ""
            if r[3] != "R":
                wch = (rd("%s/%d/wchan" % (base, tid)) or "").strip()
                if wch == "0":
                    wch = ""
            thr.append([tid, r[2], r[3], r[0], wch, 1 if tid in top_life else 0])
        f = self.fdinfo()
        return p, f, thr


def cache_sig(dirs):
    out = {}
    for d in dirs:
        size = cnt = 0
        mt = 0.0
        depth0 = d.rstrip("/").count("/")
        for root, dnames, fnames in os.walk(d):
            if root.count("/") - depth0 >= 4:
                dnames[:] = []
            for fn in fnames:
                try:
                    st = os.stat(os.path.join(root, fn))
                except OSError:
                    continue
                size += st.st_size
                cnt += 1
                mt = max(mt, st.st_mtime)
        out[d] = [size, round(mt, 2), cnt]
    return out


class CacheWatcher(threading.Thread):
    """Scans the shader-cache folders in the background so the sampling loop never waits on the disk."""

    def __init__(self, dirs, period):
        super().__init__(daemon=True)
        self.dirs, self.period = dirs, period
        self.latest = None
        self.stop_ev = threading.Event()

    def run(self):
        while not self.stop_ev.is_set():
            t = time.monotonic()
            sig = cache_sig(self.dirs)
            self.latest = (sig, round(time.monotonic() - t, 3))
            self.stop_ev.wait(self.period)

    def take(self):
        v, self.latest = self.latest, None
        return v


def default_cache_dirs(pid):
    dirs = []
    env = proc_environ(pid) if pid else {}
    cd = env.get("STEAM_COMPAT_DATA_PATH")
    if cd:  # <library>/steamapps/compatdata/<appid>
        dirs.append(os.path.join(os.path.dirname(os.path.dirname(cd)), "shadercache", os.path.basename(cd)))
    sc = env.get("MESA_SHADER_CACHE_DIR")
    if sc:
        dirs.append(sc)
    home = os.path.expanduser("~")
    for base in (home + "/.local/share/Steam", home + "/.steam/steam",
                 home + "/.var/app/com.valvesoftware.Steam/.local/share/Steam"):
        dirs.append("%s/steamapps/shadercache/%s" % (base, GAME_APPID))
    dirs += [home + "/.cache/mesa_shader_cache_db", home + "/.cache/mesa_shader_cache"]
    seen, res = set(), []
    for d in dirs:
        rp = os.path.realpath(d)
        if rp not in seen and os.path.isdir(rp):
            seen.add(rp)
            res.append(rp)
    return res


def proc_environ(pid):
    txt = rd("/proc/%d/environ" % pid)
    env = {}
    if txt:
        for kv in txt.split("\0"):
            k, _, v = kv.partition("=")
            if k:
                env[k] = v
    return env


class Tail:
    def __init__(self, path):
        self.path = path
        self.f = None
        self.left = ""
        self.skip_history = os.path.exists(path)

    def poll(self, limit=200):
        try:
            if self.f is None:
                self.f = open(self.path, "r", errors="replace")
                if self.skip_history:
                    self.f.seek(0, 2)
                self.skip_history = False
            if os.fstat(self.f.fileno()).st_size < self.f.tell():
                self.f.seek(0)
            data = self.f.read(1 << 20)
        except OSError:
            return []
        if not data:
            return []
        data = self.left + data
        lines = data.split("\n")
        self.left = lines.pop()
        return [l[:300] for l in lines if l.strip()][:limit]


KERNEL_RE = re.compile(r"amdgpu|\[drm|drm:|gpu|ring .* timeout|page fault|oom|out of memory|hung task|blocked for more than|"
                       r"soft lockup|rcu|thermal|throttl|pcie|aer:|nvme|ata\d|iommu|segfault|call trace|mce:|watchdog|"
                       r"killed process|link is", re.I)


def kernel_log(ts0, ts1):
    out = []
    txt = sh(["journalctl", "-k", "--no-pager", "-o", "short-unix", "--since", "@%d" % (ts0 - 2),
              "--until", "@%d" % (ts1 + 3)], 15)
    for line in txt.splitlines():
        m = re.match(r"^(\d+\.\d+)\s+\S+\s+kernel:\s*(.*)", line)
        if m and KERNEL_RE.search(m.group(2)):
            out.append((float(m.group(1)), m.group(2)[:300]))
    if not out and not txt.strip():
        up = float((rd("/proc/uptime") or "0 0").split()[0])
        boot = time.time() - up
        for line in sh(["dmesg"], 10).splitlines():
            m = re.match(r"^\[\s*(\d+\.\d+)\]\s*(.*)", line)
            if m:
                ts = boot + float(m.group(1))
                if ts0 - 2 <= ts <= ts1 + 3 and KERNEL_RE.search(m.group(2)):
                    out.append((ts, m.group(2)[:300]))
    return out[:300]


# ----------------------------------------------------------------------------------------------
# environment snapshot
# ----------------------------------------------------------------------------------------------
def env_snapshot(gpu, pid, cache_dirs):
    h = {"kernel": os.uname().release}
    m = re.search(r'PRETTY_NAME="?([^"\n]+)', rd("/etc/os-release") or "")
    h["os"] = m.group(1) if m else ""
    m = re.search(r"model name\s*:\s*(.+)", rd("/proc/cpuinfo") or "")
    h["cpu"] = m.group(1).strip() if m else ""
    m = re.search(r"MemTotal:\s+(\d+)", rd("/proc/meminfo") or "")
    h["mem_total_kib"] = int(m.group(1)) if m else None
    h["governor"] = (rd("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor") or "").strip()
    h["amd_pstate"] = (rd("/sys/devices/system/cpu/amd_pstate/status") or "").strip()
    for k, f in (("thp", "/sys/kernel/mm/transparent_hugepage/enabled"),
                 ("thp_defrag", "/sys/kernel/mm/transparent_hugepage/defrag")):
        m = re.search(r"\[(\S+)\]", rd(f) or "")
        h[k] = m.group(1) if m else ""
    h["swappiness"] = rdint("/proc/sys/vm/swappiness")
    h["max_map_count"] = rdint("/proc/sys/vm/max_map_count")
    g = {}
    if gpu.dev:
        g = {"card": gpu.card, "pci": gpu.pci,
             "vram_total": rdint(gpu.dev + "/mem_info_vram_total"),
             "vis_vram_total": rdint(gpu.dev + "/mem_info_vis_vram_total"),
             "gtt_total": rdint(gpu.dev + "/mem_info_gtt_total"),
             "link_max": "%s x%s" % ((rd(gpu.dev + "/max_link_speed") or "").strip(),
                                     (rd(gpu.dev + "/max_link_width") or "").strip()),
             "dpm_level": (rd(gpu.dev + "/power_dpm_force_performance_level") or "").strip()}
    h["gpu"] = g
    vk = sh(["vulkaninfo", "--summary"], 8)
    h["vulkan"] = [l.strip() for l in vk.splitlines()
                   if re.search(r"deviceName|driverName|driverInfo|apiVersion", l)][:12]
    pr = {}
    if pid:
        env = proc_environ(pid)
        keep = re.compile(r"^(PROTON_|DXVK_|VKD3D_|MESA_|RADV_|AMD_|WINE|STEAM_COMPAT_DATA_PATH|SteamAppId|LD_PRELOAD|"
                          r"MANGOHUD|ENABLE_VK|__GL|XDG_SESSION_TYPE|WAYLAND_DISPLAY|DISPLAY$|SDL_VIDEODRIVER|GAMEMODE)")
        pr["env"] = {k: v[:200] for k, v in env.items() if keep.match(k)}
        pr["cmdline"] = (rd("/proc/%d/cmdline" % pid) or "").replace("\0", " ")[:300]
        pr["comm"] = (rd("/proc/%d/comm" % pid) or "").strip()
    h["game"] = pr
    h["cache_dirs"] = cache_dirs
    return h


# ----------------------------------------------------------------------------------------------
# record
# ----------------------------------------------------------------------------------------------
def cmd_record(a):
    os.makedirs(a.out, exist_ok=True)
    if a.nice:
        try:
            os.nice(a.nice)
        except OSError:
            pass
    stop = {"v": False}
    signal.signal(signal.SIGINT, lambda *_: stop.__setitem__("v", True))
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("v", True))

    gpu = GPU(a.gpu)
    if not gpu.dev:
        print("warning: no AMD GPU found in /sys/class/drm - GPU metrics will be missing", file=sys.stderr)

    pid = a.pid
    if not pid:
        print("waiting for a process matching '%s' (>=1.5 GiB RSS) ... Ctrl+C to abort" % a.match)
        while not stop["v"]:
            pid = find_game(a.match, 0 if a.any_rss else int(1.5 * 2 ** 30))
            if pid:
                break
            if a.no_wait:
                print("game not running", file=sys.stderr)
                return 1
            time.sleep(1)
    if stop["v"]:
        return 0
    print("locked on pid %d (%s)" % (pid, (rd("/proc/%d/comm" % pid) or "").strip()))

    cache_dirs = [os.path.realpath(os.path.expanduser(d)) for d in a.cache_dir] or default_cache_dirs(pid)
    tails = {}
    for p in a.tail + [os.path.expanduser("~/steam-%s.log" % GAME_APPID)]:
        p = os.path.expanduser(p)
        tails[p] = Tail(p)
    tail_dir = os.path.expanduser(a.tail_dir)

    watcher = CacheWatcher(cache_dirs, a.cache_every * a.slow) if cache_dirs else None
    if watcher:
        watcher.start()
    syss = SysSampler()
    proc = ProcSampler(pid, gpu.pci)
    fname = os.path.join(a.out, "session-%s.jsonl" % time.strftime("%Y%m%d-%H%M%S"))
    out = open(fname, "w")
    try:
        with open(PIDF, "w") as pf:
            pf.write(str(os.getpid()))
    except OSError:
        pass
    mono0 = time.monotonic()
    wall0 = time.time()
    hdr = {"y": "h", "version": VERSION, "ts": wall0, "interval": a.interval, "slow": a.slow, "pid": pid,
           "clk_tck": CLK_TCK, "env": env_snapshot(gpu, pid, cache_dirs)}
    out.write(json.dumps(hdr) + "\n")
    print("recording to %s  (interval %.0f ms)  Ctrl+C to stop" % (fname, a.interval * 1000))
    print("cache dirs watched: %s" % (", ".join(cache_dirs) or "none"))
    print("bind `%s mark` to a hotkey to tag stutters while you play" % os.path.basename(sys.argv[0]))

    mark_off = os.path.getsize(MARKS) if os.path.exists(MARKS) else 0
    nmarks = 0
    next_t = time.monotonic()
    prev_now = next_t
    last_slow = -1e9
    slow_n = 0
    last_print = 0.0
    last_act = None
    first = True
    status_logged = False
    prev_w = prev_ov = 0.0
    try:
        while not stop["v"]:
            now = time.monotonic()
            dt = now - prev_now if not first else a.interval
            prev_now = now
            first = False
            slow = (now - last_slow) >= a.slow
            if slow:
                last_slow = now
                slow_n += 1
            rec = {"y": "s", "t": round(now - mono0, 3), "ts": round(time.time(), 3), "dt": round(dt, 3),
                   "w": round(prev_w, 3), "ov": round(prev_ov, 3)}
            g = gpu.sample(slow)
            if g:
                rec["g"] = g
            rec.update(syss.sample(slow))
            res = proc.sample(dt, slow)
            if res is None:
                print("\ngame process exited - finishing")
                break
            p, f, thr = res
            rec["p"] = p
            if f:
                rec["f"] = f
            rec["thr"] = thr
            if slow:
                nfd, newf = proc.scan_fds()
                if nfd is not None:
                    rec["p"]["nfd"] = nfd
                if newf:
                    rec["nf"] = newf
                if watcher:
                    got = watcher.take()
                    if got and got[0]:
                        rec["c"] = got[0]
                        rec["cs"] = got[1]
                if os.path.isdir(tail_dir):
                    for fp in glob.glob(tail_dir + "/*.log") + glob.glob(tail_dir + "/*.txt"):
                        tails.setdefault(fp, Tail(fp))
            if not status_logged and "fdinfo" in proc.ok:
                status_logged = True
                print("probes: per-process GPU fdinfo=%s  io=%s  fd=%s" % (proc.ok.get("fdinfo"), proc.ok.get("io"),
                                                                           proc.ok.get("fd")))
            out.write(json.dumps(rec, separators=(",", ":")) + "\n")
            for path, tl in tails.items():
                for line in tl.poll():
                    out.write(json.dumps({"y": "l", "ts": round(time.time(), 3), "src": os.path.basename(path),
                                          "line": line}) + "\n")
            # markers
            try:
                if os.path.exists(MARKS) and os.path.getsize(MARKS) > mark_off:
                    with open(MARKS) as mf:
                        mf.seek(mark_off)
                        for line in mf.read().splitlines():
                            try:
                                mts = float(line)
                            except ValueError:
                                continue
                            nmarks += 1
                            out.write(json.dumps({"y": "m", "ts": mts, "t": round(mts - wall0, 3)}) + "\n")
                            print("\n  marker #%d at t=%.1fs" % (nmarks, mts - wall0))
                        mark_off = mf.tell()
            except OSError:
                pass
            if now - last_print >= 1.0:
                last_print = now
                if sys.stdout.isatty():
                    gb = rec.get("g", {})
                    sys.stdout.write("\r t=%6.0fs  GPU %3s%%  game CPU %5s%%  VRAM %4.1fG  D-threads %s  marks %d   " % (
                        rec["t"], gb.get("busy", "?"), p.get("cpu", "?"), (gb.get("vram") or 0) / 2 ** 30,
                        p.get("dn", 0), nmarks))
                    sys.stdout.flush()
                out.flush()
            prev_w = time.monotonic() - now
            next_t += a.interval
            sl = next_t - time.monotonic()
            if sl > 0:
                time.sleep(sl)
                prev_ov = max(0.0, time.monotonic() - next_t)  # how late the OS woke us up
            else:
                prev_ov = 0.0
                next_t = time.monotonic()
    finally:
        if watcher:
            watcher.stop_ev.set()
        try:
            os.remove(PIDF)
        except OSError:
            pass
        ts1 = time.time()
        print("\nreading kernel log for the session window ...")
        try:
            for ts, line in kernel_log(wall0, ts1):
                out.write(json.dumps({"y": "k", "ts": ts, "line": line}) + "\n")
        except Exception as e:  # never lose the session because of the log
            print("kernel log unavailable: %s" % e)
        out.write(json.dumps({"y": "e", "ts": ts1, "t": round(time.monotonic() - mono0, 3)}) + "\n")
        out.close()
    print("saved %s\nnext: %s analyze" % (fname, os.path.basename(sys.argv[0])))
    return 0


def notify(msg, urgent=False):
    """On-screen + audible confirmation, because this is usually triggered by a hotkey inside a fullscreen game."""
    dn = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    try:
        subprocess.Popen(["notify-send", "-t", "1500", "-u", "critical" if urgent else "low", "d2hunt", msg], **dn)
    except OSError:
        pass
    snd = "/usr/share/sounds/freedesktop/stereo/%s.oga" % ("dialog-warning" if urgent else "message")
    if os.path.exists(snd):
        try:
            subprocess.Popen(["paplay", snd], **dn)
        except OSError:
            pass


def cmd_mark(a):
    ts = time.time()
    running = False
    try:
        pid = int((rd(PIDF) or "0").strip() or 0)
        running = pid > 0 and os.path.exists("/proc/%d" % pid)
    except ValueError:
        pass
    fd = os.open(MARKS, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o666)
    with os.fdopen(fd, "a") as f:
        f.write("%.3f\n" % ts)
    msg = "mark saved" if running else "mark saved, but NO recorder is running - start `record` first"
    print(msg)
    if not a.quiet:
        notify(msg, not running)
    return 0


# ----------------------------------------------------------------------------------------------
# doctor
# ----------------------------------------------------------------------------------------------
def cmd_doctor(a):
    ok = lambda b: "OK     " if b else "MISSING"
    gpu = GPU(a.gpu)
    print("== GPU ==")
    print(ok(gpu.dev), "amdgpu sysfs:", gpu.dev)
    if gpu.dev:
        for f in ("gpu_busy_percent", "mem_busy_percent", "mem_info_vram_used", "mem_info_gtt_used",
                  "current_link_speed"):
            print(ok(rdint(gpu.dev + "/" + f) is not None or rd(gpu.dev + "/" + f)), f)
        print(ok(gpu.hwmon), "hwmon (clocks/temps/power):", gpu.hwmon)
        vt, vv = rdint(gpu.dev + "/mem_info_vram_total"), rdint(gpu.dev + "/mem_info_vis_vram_total")
        if vt and vv:
            print("       VRAM %.1f GiB, CPU-visible %.1f GiB -> Resizable BAR is %s" % (
                vt / 2 ** 30, vv / 2 ** 30, "ON" if vv >= 0.9 * vt else "OFF (enable Above 4G Decoding + Resizable BAR in BIOS!)"))
    print("== system ==")
    for f in ("/proc/pressure/io", "/proc/pressure/memory", "/proc/pressure/cpu", "/proc/diskstats", "/proc/vmstat"):
        print(ok(os.path.exists(f)), f)
    kl = sh(["journalctl", "-k", "--no-pager", "-n", "1"], 5).strip()
    print(ok(bool(kl) and "not seen" not in kl.lower() and "permission" not in kl.lower()),
          "kernel log via journalctl -k (if MISSING: add yourself to the 'adm' group or run record with sudo)")
    print(ok(bool(sh(["which", "vulkaninfo"]).strip())), "vulkaninfo (driver version in report)")
    print("== game process ==")
    pid = a.pid or find_game(a.match)
    if not pid:
        print("game not running - start it and run `doctor` again to test the per-process probes")
        return 0
    print("pid", pid, (rd("/proc/%d/comm" % pid) or "").strip())
    ps = ProcSampler(pid, gpu.pci)
    ps.scan_fds()
    r = ps.sample(0.1, True)
    print(ok(r is not None), "/proc/pid/stat + per-thread stat")
    print(ok(ps.ok.get("io")), "/proc/pid/io (disk read bytes of the game)")
    print(ok(ps.ok.get("fd")), "/proc/pid/fd (new files the game opens)")
    print(ok(ps.ok.get("fdinfo")), "DRM fdinfo (per-process GPU engine time, VRAM/GTT, evictions)")
    if r and r[1]:
        print("       fdinfo keys:", ", ".join(sorted(r[1])))
    print(ok(bool(proc_environ(pid))), "/proc/pid/environ (Proton/DXVK env in report)")
    if not (ps.ok.get("io") and ps.ok.get("fd")):
        print("note: if those are MISSING the game marked itself non-dumpable; run record with sudo.\n"
              "      That is still passive (root merely reads /proc) - the tool falls back to global GPU stats otherwise.")
    return 0


# ----------------------------------------------------------------------------------------------
# analysis
# ----------------------------------------------------------------------------------------------
def load(path):
    hdr, S, marks, logs, kl, end = {}, [], [], [], [], None
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            y = r.get("y")
            if y == "h":
                hdr = r
            elif y == "s":
                S.append(r)
            elif y == "m":
                marks.append(r)
            elif y == "l":
                logs.append(r)
            elif y == "k":
                kl.append(r)
            elif y == "e":
                end = r
    return hdr, S, marks, logs, kl, end


class Data:
    def __init__(self, S):
        self.S = S
        self.n = len(S)
        self.T = [s["t"] for s in S]
        self.TS = [s["ts"] for s in S]
        self._c = {}

    def val(self, g, k):
        key = (g, k)
        if key not in self._c:
            self._c[key] = [(s.get(g) or {}).get(k) for s in self.S]
        return self._c[key]

    def ffill(self, g, k):
        v = list(self.val(g, k))
        last = None
        for i, x in enumerate(v):
            if x is None:
                v[i] = last
            else:
                last = x
        return v

    def rate(self, g, k, scale=1.0):
        v = self.val(g, k)
        out = [None] * self.n
        for i in range(1, self.n):
            if v[i] is not None and v[i - 1] is not None:
                dt = self.T[i] - self.T[i - 1]
                if dt > 0:
                    r = (v[i] - v[i - 1]) * scale / dt
                    out[i] = r if r >= 0 else None
        return out


COMPILE_RE = re.compile(r"shader|pipeline|pcompile|compil|fossil|llvm|disk\$|mesa|radv|vkd3d_(?!queue)|"
                        r"dxvk-(?!submit|queue|cs|frame|present)|dxvk_(?!submit|queue)", re.I)
LOG_COMPILE_RE = re.compile(r"compil|pipeline|shader", re.I)
LOG_VRAM_RE = re.compile(r"out of (device )?memory|alloc.*fail|failed to alloc|device.?lost|vk_error|vram|evict", re.I)
KERN_GPU_RE = re.compile(r"amdgpu|\[drm|gpu|ring .*timeout|page fault|reset", re.I)


def build_series(D, hdr):
    R = {}
    eng = D.rate("f", "eng_gfx", 100 * 1e-9)
    if any(x is not None for x in eng):
        R["act"], R["act_name"] = eng, "game GPU gfx engine %"
    elif any(x is not None for x in D.val("g", "busy")):
        R["act"], R["act_name"] = D.val("g", "busy"), "GPU busy % (global)"
    else:
        R["act"], R["act_name"] = D.val("p", "cpu"), "game CPU % (no GPU data available!)"
    R["busy"] = D.val("g", "busy")
    R["cpu"] = D.val("p", "cpu")
    R["dn"] = D.val("p", "dn")
    R["maj"] = D.rate("p", "mj")
    R["pread"] = D.rate("p", "rb", 1e-6)
    R["dread"] = D.rate("d", "rs", 512e-6)
    R["ioms"] = D.rate("d", "ioms", 0.1)
    R["psiio"] = D.rate("q", "io_some", 1e-4)
    R["psiiof"] = D.rate("q", "io_full", 1e-4)
    R["psimem"] = D.rate("q", "memory_some", 1e-4)
    R["psimemf"] = D.rate("q", "memory_full", 1e-4)
    R["psicpu"] = D.rate("q", "cpu_some", 1e-4)
    R["evict"] = D.rate("f", "amd_evicted_vram", 1 / 1024.0)
    R["compact"] = D.rate("v", "compact_stall")
    R["allocst"] = D.rate("v", "allocstall")
    R["swap"] = [None if (a is None and b is None) else (a or 0) + (b or 0) for a, b in
                 zip(D.rate("v", "pswpin", 4096e-6), D.rate("v", "pswpout", 4096e-6))]
    R["rx"] = D.rate("n", "rx", 1e-6)
    R["tx"] = D.rate("n", "tx", 1e-6)
    R["retrans"] = D.rate("n", "rt")
    for k, g, kk in (("sclk", "g", "sclk"), ("mclk", "g", "mclk"), ("tj", "g", "tj"), ("pwr", "g", "pwr"),
                     ("fmin", "s", "fmin"), ("favg", "s", "favg"), ("lnk", "g", "lnk")):
        R[k] = D.ffill(g, kk)
    R["vram"] = [None if x is None else x / 2 ** 30 for x in D.val("g", "vram")]
    R["gtt"] = [None if x is None else x / 2 ** 30 for x in D.val("g", "gtt")]
    ck = hdr.get("clk_tck", CLK_TCK)
    hot = []
    for i, s in enumerate(D.S):
        dt = D.T[i] - D.T[i - 1] if i else 0
        t = s.get("thr") or []
        if dt > 0 and t:
            hot.append(max(e[3] for e in t) / (ck * dt) * 100.0)
        else:
            hot.append(None)
    R["hot"] = hot
    return R


def sched_delay(s, interval):
    if "ov" in s:
        return s["ov"]
    return max(0.0, s.get("dt", 0) - interval)  # sessions from v1.0: cannot separate own work from OS delay


def detect(D, R, interval, min_ms):
    n, T = D.n, D.T
    act = R["act"]
    flags = []
    # 1) activity collapse relative to the recent healthy baseline
    hist = collections.deque()
    fl = [False] * n
    for i in range(n):
        a = act[i]
        if a is None:
            continue
        while hist and T[i] - hist[0][0] > 8.0:
            hist.popleft()
        if len(hist) >= 20:
            m = statistics.median(x for _, x in hist)
            if m >= 15 and a < 0.4 * m:
                fl[i] = True
        if not fl[i]:
            hist.append((T[i], a))
    flags.append(("collapse", group_flags(fl, 2)))
    # 2) the recorder woke up late although it only asked to sleep -> CPU starvation or an OS-wide stall.
    #    (Time the recorder spent on its own work is NOT counted.)
    fl = [False] * n
    for i in range(1, n):
        if sched_delay(D.S[i], interval) >= max(0.25, 2 * interval):
            fl[i] = True
    flags.append(("sched-delay", group_flags(fl, 0)))
    eps = []
    for kind, groups in flags:
        for i0, i1 in groups:
            if kind == "collapse" and (T[i1] - T[max(i0 - 1, 0)]) * 1000 < min_ms:
                continue
            eps.append({"i0": max(i0, 1), "i1": i1, "kinds": {kind}})
    eps.sort(key=lambda e: e["i0"])
    merged = []
    for e in eps:
        if merged and T[e["i0"]] - T[merged[-1]["i1"]] <= 0.5:
            merged[-1]["i1"] = max(merged[-1]["i1"], e["i1"])
            merged[-1]["kinds"] |= e["kinds"]
        else:
            merged.append(e)
    return merged


def group_flags(fl, gap):
    out = []
    i, n = 0, len(fl)
    while i < n:
        if fl[i]:
            j = i
            k = i + 1
            while k < n and k - j <= gap + 1:
                if fl[k]:
                    j = k
                k += 1
            out.append((i, j))
            i = j + 1
        else:
            i += 1
    return out


def thread_agg(D, idxs, ck):
    agg = {}
    span = sum(D.T[i] - D.T[i - 1] for i in idxs if i > 0) or 1e-9
    for i in idxs:
        for tid, name, state, d, wch, top in D.S[i].get("thr") or []:
            a = agg.setdefault(tid, {"name": name, "ticks": 0, "st": collections.Counter(),
                                     "wch": collections.Counter(), "top": 0})
            a["ticks"] += d
            a["st"][state] += 1
            if wch:
                a["wch"][wch] += 1
            a["top"] |= top
    for a in agg.values():
        a["cpu"] = a["ticks"] / (ck * span) * 100.0
    return agg


def assess(D, R, hdr, ep, bad, logs, kl, marks):
    T, TS = D.T, D.TS
    ck = hdr.get("clk_tck", CLK_TCK)
    i0, i1 = ep["i0"], ep["i1"]
    t0, t1 = T[max(i0 - 1, 0)], T[i1]
    W = list(range(i0, i1 + 1))
    B = [i for i in range(bisect.bisect_right(T, t0 - 10), bisect.bisect_right(T, t0 - 1.0)) if i not in bad]
    if len(B) < 10:
        B = [i for i in range(D.n) if i not in bad and T[i] < t0][-100:]
    span = sum(T[i] - T[i - 1] for i in W) or 1e-9

    def bm(k):
        return med([R[k][i] for i in B])

    def sm(k):
        return mean([R[k][i] for i in W])

    def sx(k):
        xs = [R[k][i] for i in W if R[k][i] is not None]
        return max(xs) if xs else None

    def tot(k):
        return sum(R[k][i] * (T[i] - T[i - 1]) for i in W if R[k][i] is not None)

    m = {"t0": t0, "t1": t1, "ts0": TS[max(i0 - 1, 0)], "ts1": TS[i1], "dur": t1 - t0, "kinds": sorted(ep["kinds"]),
         "nB": len(B)}
    m["act"] = (bm("act"), sm("act"))
    m["depth"] = (m["act"][1] / m["act"][0]) if m["act"][0] else None
    rows = []

    def row(label, key, nd=1, unit=""):
        b, s = bm(key), sm(key)
        if b is None and s is None:
            return
        rows.append([label, fmt(b, nd, unit), fmt(s, nd, unit)])

    row(R["act_name"], "act", 0, "%")
    row("GPU busy % (global)", "busy", 0, "%")
    row("game CPU, all threads (% of 1 core)", "cpu", 0, "%")
    row("hottest game thread (% of 1 core)", "hot", 0, "%")
    row("game threads in D (uninterruptible I/O) state", "dn", 1)
    row("disk read, all disks (MB/s)", "dread", 1)
    row("disk read by game process (MB/s)", "pread", 1)
    row("disk busy (%)", "ioms", 0, "%")
    row("I/O pressure, some (%)", "psiio", 1, "%")
    row("memory pressure, some (%)", "psimem", 1, "%")
    row("CPU pressure, some (%)", "psicpu", 1, "%")
    row("major page faults (/s)", "maj", 0)
    row("GPU core clock (MHz)", "sclk", 0)
    row("GPU memory clock (MHz)", "mclk", 0)
    row("GPU hotspot temp (C)", "tj", 0)
    row("GPU power (W)", "pwr", 0)
    row("lowest CPU core clock (MHz)", "fmin", 0)
    row("network rx (MB/s)", "rx", 2)
    m["rows"] = rows
    for k in ("busy", "cpu", "hot", "dread", "pread", "psiio", "psiiof", "psimem", "psicpu", "maj", "sclk", "mclk",
              "tj", "pwr", "fmin", "rx"):
        m[k] = (bm(k), sm(k))

    # one-shot quantities inside the window
    def delta(series, a, b):
        xs = [x for x in series[max(a - 1, 0):b + 1] if x is not None]
        return (xs[-1] - xs[0]) if len(xs) >= 2 else None

    m["evict_mib"] = tot("evict")
    m["vram_end_gib"] = R["vram"][i1]
    vt = (hdr.get("env", {}).get("gpu") or {}).get("vram_total")
    m["vram_frac"] = (R["vram"][i1] * 2 ** 30 / vt) if (vt and R["vram"][i1] is not None) else None
    m["gtt_delta_mib"] = None if delta(R["gtt"], i0, i1) is None else delta(R["gtt"], i0, i1) * 1024
    m["compact"], m["allocst"] = tot("compact"), tot("allocst")
    m["swap_mb"] = tot("swap")
    m["retrans"] = tot("retrans")
    m["max_dn"] = sx("dn")

    # threads
    aggS = thread_agg(D, W, ck)
    aggB = thread_agg(D, B, ck)
    trows = []
    for tid, a in sorted(aggS.items(), key=lambda kv: -kv[1]["cpu"])[:8]:
        b = aggB.get(tid)
        states = ",".join("%s:%d%%" % (k, 100 * v // max(1, len(W))) for k, v in a["st"].most_common(3))
        trows.append([str(tid), a["name"], fmt(b["cpu"] if b else None, 0, "%"), fmt(a["cpu"], 0, "%"), states,
                      (a["wch"].most_common(1)[0][0] if a["wch"] else "")])
    m["threads"] = trows
    compile_cpu = sum(a["cpu"] for a in aggS.values() if COMPILE_RE.search(a["name"]))
    compile_base = sum(a["cpu"] for a in aggB.values() if COMPILE_RE.search(a["name"]))
    m["compile_cpu"] = (compile_base, compile_cpu)
    noncomp = [(a["cpu"], aggB.get(t, {"cpu": 0})["cpu"], a["name"]) for t, a in aggS.items()
               if not COMPILE_RE.search(a["name"])]
    noncomp.sort(reverse=True)
    m["hot_thread"] = noncomp[0] if noncomp else None
    d_frac = sum(1 for i in W if (R["dn"][i] or 0) > 0) / float(len(W))
    m["d_frac"] = d_frac
    dnames = collections.Counter()
    dw = collections.Counter()
    for i in W:
        for tid, name, st, d, wch, top in D.S[i].get("thr") or []:
            if st == "D":
                dnames[name] += 1
                if wch:
                    dw[wch] += 1
    m["d_names"] = dnames.most_common(3)
    m["d_wchan"] = dw.most_common(2)
    topw = collections.Counter()
    for a in aggS.values():
        if a["top"]:
            for w, c in a["wch"].items():
                topw[w] += c
    m["top_wchan"] = topw.most_common(3)

    # shader cache growth, new files
    slow = [i for i in range(D.n) if D.S[i].get("c")]
    before = [i for i in slow if T[i] <= t0]
    after = [i for i in slow if T[i] >= t1 + 1.5]
    grow = []
    if before and after:
        cb, ca = D.S[before[-1]]["c"], D.S[after[0]]["c"]
        for d, v in ca.items():
            ov = cb.get(d)
            if ov and v[0] > ov[0]:
                grow.append((d, (v[0] - ov[0]) / 1024.0))
    m["cache_growth"] = grow
    nf = []
    for i in range(bisect.bisect_left(T, t0 - 1), bisect.bisect_right(T, t1 + 1)):
        nf += D.S[i].get("nf") or []
    m["new_files"] = list(dict.fromkeys(nf))[:12]
    m["logs"] = [(l["ts"], l["src"], l["line"]) for l in logs if m["ts0"] - 1 <= l["ts"] <= m["ts1"] + 2][:25]
    m["klog"] = [(k["ts"], k["line"]) for k in kl if m["ts0"] - 2 <= k["ts"] <= m["ts1"] + 3][:25]
    m["marks"] = [mk["ts"] for mk in marks if m["ts0"] - 1 <= mk["ts"] <= m["ts1"] + 8]
    iv = hdr.get("interval", 0.1)
    gaps = [sched_delay(D.S[i], iv) for i in range(max(i0 - 1, 1), min(i1 + 2, D.n))]
    gaps = [g for g in gaps if g >= max(0.25, 2 * iv)]
    m["gap"] = max(gaps) if gaps else None
    m["causes"] = diagnose(m, hdr, R, W)
    return m


def diagnose(m, hdr, R, W):
    sc = collections.OrderedDict()

    def add(name, pts, ev):
        c = sc.setdefault(name, [0, []])
        c[0] += pts
        c[1].append(ev)

    N_SHADER = "Shader / pipeline compilation stall"
    N_IO = "Disk I/O / asset streaming stall"
    N_VRAM = "VRAM pressure / memory eviction"
    N_HANG = "GPU hang, fault or GPU-bound frame"
    N_CPU = "CPU-bound game thread (logic / AI / physics / animation)"
    N_WAIT = "Game threads blocked waiting (lock, GPU fence, server reply, timer)"
    N_MEM = "Kernel memory-management stall (compaction / reclaim / swap)"
    N_NET = "Network hiccup"
    N_CLK = "Clock / thermal / power throttling"
    N_SYS = "CPU starvation / OS-wide stall (the recorder itself woke up late)"

    cb, cs = m["compile_cpu"]
    if cs >= 100:
        add(N_SHADER, 45 + (20 if cs >= 300 else 0), "compile/worker-style threads burned %.0f%% CPU (baseline %.0f%%)" % (cs, cb))
    if m["cache_growth"]:
        add(N_SHADER, 25, "shader cache grew by %.0f KiB right after the stall (%s)" % (
            sum(g[1] for g in m["cache_growth"]), os.path.basename(m["cache_growth"][0][0].rstrip("/"))))
    if any(LOG_COMPILE_RE.search(l[2]) for l in m["logs"]):
        add(N_SHADER, 10, "a tailed log mentions compile/pipeline/shader during the stall")

    if m["d_frac"] >= 0.3:
        add(N_IO, 30, "game threads sat in uninterruptible I/O wait (D) in %.0f%% of samples: %s" % (
            100 * m["d_frac"], ", ".join(n for n, _ in m["d_names"])))
    if m["psiio"][1] is not None and m["psiio"][1] >= 30:
        add(N_IO, 25, "I/O pressure (some) was %.0f%% during the stall" % m["psiio"][1])
    if m["psiiof"][1] is not None and m["psiiof"][1] >= 10:
        add(N_IO, 10, "I/O pressure (full) was %.0f%%" % m["psiiof"][1])
    if m["dread"][1] is not None and m["dread"][1] >= 100 and m["dread"][1] >= 3 * max(m["dread"][0] or 0, 1):
        add(N_IO, 20, "disk reads jumped to %.0f MB/s (baseline %.0f)" % (m["dread"][1], m["dread"][0] or 0))
    if m["pread"][1] is not None and m["pread"][1] >= 100:
        add(N_IO, 15, "the game itself read %.0f MB/s from disk" % m["pread"][1])
    if m["maj"][1] is not None and m["maj"][1] >= 200 and m["maj"][1] >= 5 * max(m["maj"][0] or 0, 1):
        add(N_IO, 20, "major page faults %.0f/s (memory-mapped game archives being faulted in; baseline %.0f/s)" % (
            m["maj"][1], m["maj"][0] or 0))

    if m["evict_mib"] and m["evict_mib"] >= 64:
        add(N_VRAM, 40 + (10 if m["evict_mib"] >= 512 else 0), "%.0f MiB of the game's VRAM was evicted to system RAM" % m["evict_mib"])
    if m["vram_frac"] and m["vram_frac"] >= 0.92:
        add(N_VRAM, 25, "VRAM was %.0f%% full" % (100 * m["vram_frac"]))
    if m["gtt_delta_mib"] and m["gtt_delta_mib"] >= 512:
        add(N_VRAM, 15, "GTT (system RAM used by the GPU) grew %.0f MiB" % m["gtt_delta_mib"])
    vis, vt = (hdr.get("env", {}).get("gpu") or {}).get("vis_vram_total"), (hdr.get("env", {}).get("gpu") or {}).get("vram_total")
    if vis and vt and vis < 0.5 * vt and sc.get(N_VRAM):
        add(N_VRAM, 10, "Resizable BAR looks OFF (CPU-visible VRAM only %.0f MiB)" % (vis / 2 ** 20))
    if any(LOG_VRAM_RE.search(l[2]) for l in m["logs"]):
        add(N_VRAM, 20, "a DXVK/vkd3d log mentions memory allocation / device loss during the stall")

    if any(KERN_GPU_RE.search(k[1]) for k in m["klog"]):
        add(N_HANG, 70, "kernel log has amdgpu/drm messages in this window (see below)")
    if m["busy"][1] is not None and m["busy"][1] >= 95:
        add(N_HANG, 35, "GPU stayed ~100%% busy while frames stopped (%.0f%%): a single GPU job is very expensive, or the GPU is stuck/faulting" % (m["busy"][1] or 100))

    ht = m["hot_thread"]
    if ht and ht[0] >= 85 and m["depth"] is not None and m["depth"] < 0.6 and m["d_frac"] < 0.3:
        if ht[1] < 70:
            add(N_CPU, 50, "thread '%s' jumped to %.0f%% CPU (baseline %.0f%%) while the GPU went idle" % (ht[2], ht[0], ht[1]))
        else:
            add(N_CPU, 25, "thread '%s' pinned at %.0f%% CPU (it was already %.0f%% - look for work that suddenly takes far longer)" % (ht[2], ht[0], ht[1]))

    cpub, cpus = m["cpu"]
    if (cpub and cpus is not None and cpus < 0.35 * cpub and m["d_frac"] < 0.3 and cs < 100
            and (m["psiio"][1] or 0) < 10):
        add(N_WAIT, 40, "game CPU fell to %.0f%% (baseline %.0f%%) with no I/O wait and no compile work: everything was idle/blocked" % (cpus, cpub))
        if m["top_wchan"]:
            add(N_WAIT, 10, "busiest game threads were parked in: %s" % ", ".join(w for w, _ in m["top_wchan"]))

    if (m["compact"] or 0) >= 1 or (m["allocst"] or 0) >= 1:
        add(N_MEM, 30, "kernel direct reclaim/compaction stalls during the window (compact=%d allocstall=%d)" % (m["compact"], m["allocst"]))
    if m["psimem"][1] is not None and m["psimem"][1] >= 20:
        add(N_MEM, 30, "memory pressure (some) was %.0f%%" % m["psimem"][1])
    if (m["swap_mb"] or 0) >= 1:
        add(N_MEM, 20, "swap traffic of %.1f MB" % m["swap_mb"])

    if (m["retrans"] or 0) >= 3:
        add(N_NET, 25, "%d TCP retransmits during the stall" % m["retrans"])
    rxb, rxs = m["rx"]
    if rxb is not None and rxs is not None and rxb > 0.02 and rxs < 0.1 * rxb:
        add(N_NET, 15, "network receive rate collapsed (%.2f -> %.2f MB/s)" % (rxb, rxs))

    sb, ss = m["sclk"]
    if sb and ss and ss < 0.6 * sb and (m["busy"][1] or 0) >= 60:
        add(N_CLK, 25, "GPU core clock dropped %.0f -> %.0f MHz while busy" % (sb, ss))
    fb, fs = m["fmin"]
    if fb and fs and fs < 0.6 * fb:
        add(N_CLK, 15, "lowest CPU core clock dropped %.0f -> %.0f MHz" % (fb, fs))
    if m["tj"][1] is not None and m["tj"][1] >= 105:
        add(N_CLK, 25, "GPU hotspot reached %.0f C" % m["tj"][1])

    if m["gap"]:
        add(N_SYS, 50, "the recorder woke up %.0f ms late although it only asked to sleep: every core was starved or the OS stalled" % (m["gap"] * 1000))

    out = [(name, min(100, v[0]), v[1]) for name, v in sc.items()]
    out.sort(key=lambda x: -x[1])
    return [o for o in out if o[1] >= 20]


# ----------------------------------------------------------------------------------------------
# report
# ----------------------------------------------------------------------------------------------
def period_stats(D, R, hdr, kind, i0, i1, p90):
    T = D.T
    idx = list(range(i0, i1 + 1))

    def mn(k):
        return mean([R[k][i] for i in idx])
    agg = thread_agg(D, idx, hdr.get("clk_tck", CLK_TCK))
    nf = set()
    for i in idx:
        nf.update(D.S[i].get("nf") or [])
    t0 = T[max(i0 - 1, 0)]
    return {"kind": kind, "t0": t0, "t1": T[i1], "ts0": D.TS[max(i0 - 1, 0)], "dur": T[i1] - t0, "p90": p90,
            "act": mn("act"), "busy": mn("busy"), "cpu": mn("cpu"), "dread": mn("dread"), "pwr": mn("pwr"),
            "tj": mn("tj"), "sclk": mn("sclk"), "nfiles": len(nf),
            "n_hot": sum(1 for a in agg.values() if a["cpu"] >= 80)}


def find_periods(D, R, hdr):
    """Sustained states the baseline-relative detector cannot see."""
    n, act = D.n, R["act"]
    xs = sorted(a for a in act if a is not None)
    if len(xs) < 50:
        return []
    p90 = xs[int(0.9 * (len(xs) - 1))]
    if p90 < 30:
        return []
    out = []
    for kind, test, minlen in (("starved", lambda i: act[i] is not None and act[i] < 0.25 * p90, 4.0),
                               ("saturated", lambda i: R["busy"][i] is not None and R["busy"][i] >= 97, 1.0)):
        fl = [bool(test(i)) for i in range(n)]
        for i0, i1 in group_flags(fl, 10):
            i0 = max(i0, 1)
            if i1 >= i0 and D.T[i1] - D.T[i0 - 1] >= minlen:
                out.append(period_stats(D, R, hdr, kind, i0, i1, p90))
    out.sort(key=lambda p: p["t0"])
    return out


class Doc:
    def __init__(self):
        self.items = []

    def h(self, lvl, txt): self.items.append(("h", lvl, txt))
    def p(self, txt): self.items.append(("p", txt))
    def ul(self, lst): self.items.append(("ul", lst))
    def table(self, head, rows): self.items.append(("t", head, rows))
    def pre(self, lines): self.items.append(("pre", lines))
    def chart(self, t0, t1, eid): self.items.append(("c", t0, t1, eid))
    def raw(self, h): self.items.append(("raw", h))

    def md(self):
        o = []
        for it in self.items:
            k = it[0]
            if k == "h":
                o.append("\n%s %s\n" % ("#" * it[1], it[2]))
            elif k == "p":
                o.append(it[1] + "\n")
            elif k == "ul":
                o += ["- " + x for x in it[1]] + [""]
            elif k == "t":
                o.append("| " + " | ".join(it[1]) + " |")
                o.append("|" + "---|" * len(it[1]))
                for r in it[2]:
                    o.append("| " + " | ".join(str(c).replace("|", "/") for c in r) + " |")
                o.append("")
            elif k == "pre":
                o += ["```"] + list(it[1]) + ["```", ""]
        return "\n".join(o)

    def html(self):
        e = html.escape
        o = []
        for it in self.items:
            k = it[0]
            if k == "h":
                o.append("<h%d>%s</h%d>" % (it[1], e(it[2]), it[1]))
            elif k == "p":
                o.append("<p>%s</p>" % e(it[1]))
            elif k == "ul":
                o.append("<ul>%s</ul>" % "".join("<li>%s</li>" % e(x) for x in it[1]))
            elif k == "t":
                o.append("<table><tr>%s</tr>%s</table>" % ("".join("<th>%s</th>" % e(h) for h in it[1]),
                         "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % e(str(c)) for c in r) for r in it[2])))
            elif k == "pre":
                o.append("<pre>%s</pre>" % e("\n".join(it[1])))
            elif k == "c":
                o.append('<div class="chart" data-t0="%s" data-t1="%s" data-eid="%s"></div>' % (it[1], it[2], it[3]))
            elif k == "raw":
                o.append(it[1])
        return "\n".join(o)


HTML_TMPL = r"""<!doctype html><html><head><meta charset="utf-8"><title>d2hunt report</title><style>
body{font:14px/1.45 system-ui,sans-serif;max-width:1180px;margin:20px auto;padding:0 14px;background:#14161a;color:#d9dde3}
h1,h2,h3{color:#fff}h2{border-top:1px solid #333;padding-top:14px;margin-top:28px}
table{border-collapse:collapse;margin:8px 0}td,th{border:1px solid #333;padding:3px 9px;text-align:left;font-size:13px}
th{background:#20242b}pre{background:#0d0f12;padding:8px;overflow:auto;font-size:12px}
.chart{position:relative;margin:8px 0 18px;background:#0d0f12;border:1px solid #2a2f37}
.panel{position:relative;height:84px;border-bottom:1px solid #20242b}.panel canvas{position:absolute;left:0;top:0}
.ptitle{position:absolute;left:6px;top:2px;font-size:11px;color:#9aa4b2;z-index:2;pointer-events:none}
#tip{position:fixed;display:none;background:#000d;border:1px solid #555;padding:6px 8px;font-size:12px;pointer-events:none;z-index:9;white-space:pre}
</style></head><body>
__BODY__
<div id="tip"></div>
<script>
const D=__DATA__;
const PANELS=[
 {t:'GPU load (%)',k:['act','busy'],l:['game gfx engine','GPU busy (global)']},
 {t:'Game CPU (% of one core)',k:['cpu','hot'],l:['all threads','hottest thread']},
 {t:'VRAM / GTT used (GiB)',k:['vram','gtt'],l:['VRAM','GTT']},
 {t:'Game VRAM evicted (MiB/s)',k:['evict'],l:['evicted']},
 {t:'Disk read (MB/s)',k:['dread','pread'],l:['all disks','game process']},
 {t:'Pressure stall (%)',k:['psiio','psimem','psicpu'],l:['io','memory','cpu']},
 {t:'Major page faults (/s)',k:['maj'],l:['major faults']},
 {t:'Game threads in D state',k:['dn'],l:['blocked on I/O']},
 {t:'GPU clocks (MHz)',k:['sclk','mclk'],l:['core','memory']},
 {t:'GPU hotspot C / power W',k:['tj','pwr'],l:['hotspot C','power W']}];
const COL=['#4aa3ff','#ff6b6b','#5fd38d','#ffb84a'];
const T=D.t;
function lb(a,x){let lo=0,hi=a.length-1;while(lo<hi){const m=(lo+hi)>>1;if(a[m]<x)lo=m+1;else hi=m}return lo}
function clk(t){const d=new Date((D.ts0+t)*1000);return d.toTimeString().slice(0,8)+'.'+String(d.getMilliseconds()).padStart(3,'0')}
document.querySelectorAll('.chart').forEach(el=>{
 const t0=parseFloat(el.dataset.t0),t1=parseFloat(el.dataset.t1),eid=el.dataset.eid;
 const i0=lb(T,t0),i1=Math.min(lb(T,t1)+1,T.length);const panels=[];
 PANELS.forEach(p=>{
  const ks=p.k.filter(k=>D.s[k]&&D.s[k].slice(i0,i1).some(v=>v!==null));if(!ks.length)return;
  const div=document.createElement('div');div.className='panel';
  const ti=document.createElement('div');ti.className='ptitle';ti.innerHTML=p.t+'&nbsp;&nbsp; '+ks.map((k,j)=>'<span style="color:'+COL[j%4]+'">\u25A0</span> '+p.l[p.k.indexOf(k)]).join('&nbsp;&nbsp; ');div.appendChild(ti);
  const cv=document.createElement('canvas');div.appendChild(cv);el.appendChild(div);panels.push({div,cv,ks,p});
 });
 function draw(){
  panels.forEach(pn=>{
   const w=pn.div.clientWidth,h=pn.div.clientHeight;pn.cv.width=w;pn.cv.height=h;const c=pn.cv.getContext('2d');
   let mx=0;pn.ks.forEach(k=>{for(let i=i0;i<i1;i++){const v=D.s[k][i];if(v!==null&&v>mx)mx=v}});if(mx<=0)mx=1;mx*=1.1;
   const X=t=>(t-t0)/(t1-t0)*w,Y=v=>h-2-(v/mx)*(h-16);
   D.per.forEach(e=>{if(e.t1<t0||e.t0>t1)return;c.fillStyle=e.k=='starved'?'rgba(255,184,74,.13)':'rgba(160,100,255,.10)';c.fillRect(X(Math.max(e.t0,t0)),0,Math.max(2,X(Math.min(e.t1,t1))-X(Math.max(e.t0,t0))),h)});
   D.eps.forEach(e=>{if(e.t1<t0||e.t0>t1)return;c.fillStyle=(e.id==eid)?'rgba(255,60,60,.35)':'rgba(255,60,60,.14)';c.fillRect(X(Math.max(e.t0,t0)),0,Math.max(2,X(Math.min(e.t1,t1))-X(Math.max(e.t0,t0))),h)});
   c.strokeStyle='#4aa3ff';D.marks.forEach(m=>{if(m<t0||m>t1)return;c.beginPath();c.moveTo(X(m),0);c.lineTo(X(m),h);c.stroke()});
   c.fillStyle='#ffb84a';D.evt.forEach(e=>{if(e[0]<t0||e[0]>t1)return;c.fillRect(X(e[0])-1,h-6,3,6)});
   pn.ks.forEach((k,j)=>{c.strokeStyle=COL[j%4];c.lineWidth=1.2;c.beginPath();let pen=false;
    for(let i=i0;i<i1;i++){const v=D.s[k][i];if(v===null){pen=false;continue}const x=X(T[i]),y=Y(v);if(pen)c.lineTo(x,y);else{c.moveTo(x,y);pen=true}}c.stroke()});
   c.fillStyle='#667';c.font='10px sans-serif';c.fillText(mx.toFixed(mx<10?2:0),w-34,11);
  });
 }
 draw();addEventListener('resize',draw);
 const tip=document.getElementById('tip');
 el.addEventListener('mousemove',ev=>{
  const r=el.getBoundingClientRect(),t=t0+(ev.clientX-r.left)/r.width*(t1-t0),i=Math.min(lb(T,t),T.length-1);
  let s='t='+T[i].toFixed(2)+'s  '+clk(T[i])+'\n';
  PANELS.forEach(p=>p.k.forEach((k,j)=>{if(D.s[k]&&D.s[k][i]!==null)s+=p.l[j]+': '+D.s[k][i]+'\n'}));
  D.evt.forEach(e=>{if(Math.abs(e[0]-T[i])<0.6)s+='! '+e[1]+'\n'});
  tip.textContent=s;tip.style.display='block';tip.style.left=Math.min(ev.clientX+14,innerWidth-380)+'px';tip.style.top=(ev.clientY+14)+'px'});
 el.addEventListener('mouseleave',()=>tip.style.display='none');
});
</script></body></html>"""


def build_report(path, D, R, hdr, eps, ms, marks, logs, kl, end, forced, per=None, own=0):
    doc = Doc()
    env = hdr.get("env", {})
    g = env.get("gpu") or {}
    dur = D.T[-1]
    doc.h(1, "d2hunt report")
    doc.p("Session %s - %.0f s recorded, %d samples at %.0f ms. Detection signal: %s." % (
        os.path.basename(path), dur, D.n, 1000 * hdr.get("interval", 0.1), R["act_name"]))
    doc.p("This report lists leads, not verdicts: each ranked cause is a heuristic over passively collected counters.")

    doc.h(2, "Environment")
    rows = [["OS / kernel", "%s / %s" % (env.get("os"), env.get("kernel"))],
            ["CPU / RAM", "%s / %.0f GiB" % (env.get("cpu"), (env.get("mem_total_kib") or 0) / 2 ** 20)],
            ["CPU governor / amd_pstate / THP", "%s / %s / %s (defrag %s)" % (env.get("governor"), env.get("amd_pstate") or "n/a",
                                                                              env.get("thp"), env.get("thp_defrag"))],
            ["vm.max_map_count / swappiness", "%s / %s" % (env.get("max_map_count"), env.get("swappiness"))]]
    if g:
        rows.append(["GPU", "%s  VRAM %.1f GiB  CPU-visible VRAM %.1f GiB  PCIe max %s  DPM %s" % (
            g.get("card"), (g.get("vram_total") or 0) / 2 ** 30, (g.get("vis_vram_total") or 0) / 2 ** 30,
            g.get("link_max"), g.get("dpm_level"))])
    for v in env.get("vulkan") or []:
        rows.append(["Vulkan", v])
    gm = env.get("game") or {}
    for k, v in sorted((gm.get("env") or {}).items()):
        rows.append(["game env", "%s=%s" % (k, v)])
    doc.table(["item", "value"], rows)
    warn = []
    if g.get("vram_total") and g.get("vis_vram_total") and g["vis_vram_total"] < 0.9 * g["vram_total"]:
        warn.append("Resizable BAR appears OFF (only %.0f MiB of VRAM CPU-visible). Enable 'Above 4G Decoding' + 'Resizable BAR' in the BIOS; "
                    "with it off, VRAM-heavy scenes can stall badly." % (g["vis_vram_total"] / 2 ** 20))
    if env.get("max_map_count") and env["max_map_count"] < 1048576:
        warn.append("vm.max_map_count is %d (<1048576); some Proton games need a higher value (sudo sysctl -w vm.max_map_count=2147483642)." % env["max_map_count"])
    lnk = collections.Counter(x for x, b in zip(R["lnk"], R["busy"]) if x and b is not None and b >= 50)
    if lnk:
        doc.p("PCIe link seen while GPU busy>=50%%: %s (card max: %s)" % (", ".join("%s (%d)" % kv for kv in lnk.most_common(3)), g.get("link_max")))
    if warn:
        doc.h(3, "Configuration warnings")
        doc.ul(warn)

    doc.h(2, "Overview")
    summ = []
    for i, m in enumerate(ms, 1):
        top = m["causes"][0] if m["causes"] else None
        summ.append(["#%d" % i, clock(m["ts0"]), "%.1f" % m["t0"], "%.2f s" % m["dur"], "/".join(m["kinds"]),
                     fmt(m["depth"] * 100 if m["depth"] is not None else None, 0, "%") if m["depth"] is not None else "n/a",
                     ("%s (%d)" % (top[0], top[1])) if top else "inconclusive", "yes" if m["marks"] else ""])
    if summ:
        doc.table(["#", "clock", "t (s)", "length", "detector", "activity vs baseline", "top lead", "you marked it"], summ)
    else:
        doc.p("No stall episodes were detected by the automatic detectors.")
    unmatched = [mk for mk in marks if not any(m["ts0"] - 1 <= mk["ts"] <= m["ts1"] + 8 for m in ms)]
    if unmatched:
        doc.p("%d marker(s) did not match any detected episode (t = %s s). The stutter may be GPU-bound (activity stays high) - "
              "re-run `analyze --window T0 T1` around those times to force an assessment." % (
                  len(unmatched), ", ".join("%.1f" % mk["t"] for mk in unmatched)))
    if ms:
        cc = collections.Counter(m["causes"][0][0] for m in ms if m["causes"])
        if cc:
            doc.p("Top lead across episodes: " + "; ".join("%s x%d" % kv for kv in cc.most_common(3)))
    doc.chart(0, dur, -1)
    if own:
        doc.p("%d recorder-side slowdowns (its own sampling took >= 250 ms) were ignored, not counted as stalls." % own)
    per = per or []
    st = [p for p in per if p["kind"] == "starved"]
    sa = [p for p in per if p["kind"] == "saturated"]
    if st or sa:
        doc.h(2, "Sustained states (stretches, not single stalls)")
    if st:
        doc.h(3, "GPU starved: %d periods, %.0f s in total (game GPU activity < 25%% of this session's normal %.0f%%)" % (
            len(st), sum(p["dur"] for p in st), st[0]["p90"]))
        doc.p("If these were in-game fights, this is the classic CPU-side stutter signature: the GPU waits while the CPU is busy. "
              "Many threads near 100% plus many newly opened files means streaming/job-system work is starving the renderer.")
        doc.table(["clock", "t (s)", "length", "game GPU", "game CPU", "threads >=80%", "disk read", "new files", "marked"],
                  [[clock(p["ts0"]), "%.0f" % p["t0"], "%.1f s" % p["dur"], fmt(p["act"], 0, "%"), fmt(p["cpu"], 0, "%"),
                    p["n_hot"], fmt(p["dread"], 1, " MB/s"), p["nfiles"], "yes" if p.get("marked") else ""] for p in st])
    if sa:
        doc.h(3, "GPU saturated (>=97%% busy): %d periods, %.0f s in total" % (len(sa), sum(p["dur"] for p in sa)))
        doc.p("Sustained full GPU load. Normal for an uncapped heavy fight, but it is also what a GPU-bound slow frame looks like; "
              "without frame times these cannot be told apart.")
        doc.table(["clock", "t (s)", "length", "GPU busy", "power", "hotspot", "core clock", "marked"],
                  [[clock(p["ts0"]), "%.0f" % p["t0"], "%.1f s" % p["dur"], fmt(p["busy"], 0, "%"), fmt(p["pwr"], 0, " W"),
                    fmt(p["tj"], 0, " C"), fmt(p["sclk"], 0, " MHz"), "yes" if p.get("marked") else ""] for p in sa])

    for i, m in enumerate(ms, 1):
        doc.h(2, "Episode #%d - %s, t=%.1f s, %.2f s long (%s)%s" % (i, clock(m["ts0"]), m["t0"], m["dur"], "+".join(m["kinds"]),
                                                                       " - forced window" if "window" in m["kinds"] else ""))
        doc.chart(max(0, m["t0"] - 12), min(dur, m["t1"] + 6), i)
        if m["causes"]:
            doc.h(3, "Likely causes (ranked)")
            for name, score, evs in m["causes"][:3]:
                doc.p("%s - score %d/100" % (name, score))
                doc.ul(evs)
        else:
            doc.p("No cause rule fired. Nothing in the passive counters stands out - consistent with an in-process problem "
                  "(e.g. a game-side render/animation bug) or a GPU-bound frame.")
        doc.h(3, "Baseline (10 s before) vs during the stall")
        doc.table(["metric", "baseline", "during stall"], m["rows"])
        if m["threads"]:
            doc.h(3, "Busiest game threads during the stall")
            doc.table(["tid", "name", "baseline CPU", "stall CPU", "states", "waiting in (wchan)"], m["threads"])
        if m["new_files"]:
            doc.h(3, "Files the game newly opened around the stall")
            doc.pre(m["new_files"])
        if m["cache_growth"]:
            doc.p("Shader cache growth after the stall: " + ", ".join("%s +%.0f KiB" % (d, k) for d, k in m["cache_growth"]))
        if m["klog"]:
            doc.h(3, "Kernel log")
            doc.pre(["%s %s" % (clock(ts), l) for ts, l in m["klog"]])
        if m["logs"]:
            doc.h(3, "Tailed logs (DXVK / vkd3d / Proton)")
            doc.pre(["%s [%s] %s" % (clock(ts), src, l) for ts, src, l in m["logs"]])

    if not ms:
        doc.h(2, "What to do when nothing was detected")
        doc.ul(["Use `d2hunt.py mark` (hotkey) the moment a stutter happens, then `analyze --window T0 T1` with the marker times.",
                "Check `doctor` output: without per-process GPU fdinfo the detector falls back to global GPU busy, which is coarser.",
                "Record a second session where you stay away from the Guardians and compare the two."])
    return doc


def cmd_analyze(a):
    path = a.file
    if not path:
        fs = sorted(glob.glob(os.path.join(a.out, "session-*.jsonl")))
        if not fs:
            print("no sessions in %s" % a.out, file=sys.stderr)
            return 1
        path = fs[-1]
    hdr, S, marks, logs, kl, end = load(path)
    if len(S) < 30:
        print("session too short (%d samples)" % len(S), file=sys.stderr)
        return 1
    D = Data(S)
    R = build_series(D, hdr)
    interval = hdr.get("interval", 0.1)
    eps = detect(D, R, interval, a.min_ms)

    def add_window(t0, t1, kind):
        i0 = max(bisect.bisect_right(D.T, t0), 1)
        i1 = min(bisect.bisect_right(D.T, t1) - 1, D.n - 1)
        if i1 >= i0:
            eps.append({"i0": i0, "i1": i1, "kinds": {kind}})

    def covered(t):
        return any(D.T[max(e["i0"] - 1, 0)] - 1 <= t <= D.T[e["i1"]] + 8 for e in eps)

    for t0, t1 in a.window or []:
        add_window(t0, t1, "window")
    for mk in marks:  # a hotkey press always gets assessed, even if no detector fired
        if not covered(mk["t"]):
            add_window(mk["t"] - 4, mk["t"], "marker")
    off = D.TS[0] - D.T[0]
    for k in kl:  # so does every GPU-related kernel message
        if KERN_GPU_RE.search(k["line"]) and not covered(k["ts"] - off):
            add_window(k["ts"] - off - 3, k["ts"] - off + 1, "kernel")
    eps.sort(key=lambda e: e["i0"])
    bad = set()
    for e in eps:
        bad.update(range(max(e["i0"] - 5, 0), min(e["i1"] + 6, D.n)))
    ms = []
    for e in eps:
        m = assess_wrapper(D, R, hdr, e, bad, logs, kl, marks)
        ms.append(m)
    per = find_periods(D, R, hdr)
    for p in per:
        p["marked"] = any(p["ts0"] - 1 <= mk["ts"] <= p["ts0"] + p["dur"] + 8 for mk in marks)
    own = sum(1 for s_ in D.S if s_.get("w", 0) >= 0.25)
    doc = build_report(path, D, R, hdr, eps, ms, marks, logs, kl, end, bool(a.window), per, own)
    base = os.path.splitext(path)[0]
    with open(base + "-report.md", "w") as f:
        f.write(doc.md())
    print("hotkey markers recorded: %d" % len(marks))
    print("episodes detected: %d" % len(ms))
    for i, m in enumerate(ms, 1):
        top = m["causes"][0] if m["causes"] else None
        print("  #%d  %s  t=%.1fs  %.2fs  %s  -> %s" % (i, clock(m["ts0"]), m["t0"], m["dur"], "+".join(m["kinds"]),
                                                      ("%s (%d)" % (top[0], top[1])) if top else "no lead"))
    for kind in ("starved", "saturated"):
        sel = [p for p in per if p["kind"] == kind]
        if sel:
            print("  %s periods: %d, %.0f s total (%.0f%% of the session)" % (
                kind, len(sel), sum(p["dur"] for p in sel), 100 * sum(p["dur"] for p in sel) / max(D.T[-1], 1)))
    if not a.no_html:
        data = {"t": [round(x, 3) for x in D.T], "ts0": D.TS[0] - D.T[0], "s": {}, "marks": [mk["t"] for mk in marks],
                "eps": [{"id": i, "t0": m["t0"], "t1": m["t1"]} for i, m in enumerate(ms, 1)],
                "per": [{"t0": p["t0"], "t1": p["t1"], "k": p["kind"]} for p in per],
                "evt": [[k["ts"] - (D.TS[0] - D.T[0]), "kernel: " + k["line"][:120]] for k in kl[:200]] +
                       [[l["ts"] - (D.TS[0] - D.T[0]), "%s: %s" % (l["src"], l["line"][:120])] for l in logs
                        if LOG_COMPILE_RE.search(l["line"]) or LOG_VRAM_RE.search(l["line"])][:200]}
        for k in ("act", "busy", "cpu", "hot", "vram", "gtt", "evict", "dread", "pread", "psiio", "psimem", "psicpu",
                  "maj", "dn", "sclk", "mclk", "tj", "pwr"):
            data["s"][k] = [None if x is None else round(x, 2) for x in R[k]]
        page = HTML_TMPL.replace("__BODY__", doc.html()).replace("__DATA__", json.dumps(data, separators=(",", ":")))
        with open(base + "-report.html", "w") as f:
            f.write(page)
        print("report: %s-report.html  (and .md)" % base)
    return 0


def assess_wrapper(D, R, hdr, e, bad, logs, kl, marks):
    m = assess(D, R, hdr, e, bad, logs, kl, marks)
    return m


# ----------------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--out", default=DEFAULT_OUT, help="session directory (default ~/d2hunt)")
    common.add_argument("--match", default="thedivision2", help="process name/cmdline substring (default thedivision2)")
    common.add_argument("--pid", type=int, help="use this pid instead of searching")
    common.add_argument("--gpu", help="substring of the sysfs card to use, e.g. card1")

    r = sub.add_parser("record", parents=[common], help="record a session")
    r.add_argument("--interval", type=float, default=0.1, help="sample period in seconds (default 0.1)")
    r.add_argument("--slow", type=float, default=0.5, help="period of heavier probes (clocks, fds, meminfo)")
    r.add_argument("--cache-every", type=int, default=4, help="scan shader cache every N slow ticks (default 4 = 2 s)")
    r.add_argument("--cache-dir", action="append", default=[], help="shader cache dir to watch (repeatable; default: auto)")
    r.add_argument("--tail", action="append", default=[], help="log file to timestamp-tail (repeatable)")
    r.add_argument("--tail-dir", default="~/d2logs", help="directory whose *.log files are tailed (default ~/d2logs)")
    r.add_argument("--no-wait", action="store_true", help="exit if the game is not running")
    r.add_argument("--any-rss", action="store_true", help="lock onto a matching process of any size")
    r.add_argument("--nice", type=int, default=0, help="nice value for the recorder (default 0)")
    r.set_defaults(fn=cmd_record)

    k = sub.add_parser("mark", help="add a timestamp marker to the running recording")
    k.add_argument("--quiet", action="store_true", help="no notification/sound")
    k.set_defaults(fn=cmd_mark)
    d = sub.add_parser("doctor", parents=[common], help="check which probes work")
    d.set_defaults(fn=cmd_doctor)
    z = sub.add_parser("analyze", help="analyze a session")
    z.add_argument("file", nargs="?", help="session-*.jsonl (default: newest)")
    z.add_argument("--out", default=DEFAULT_OUT)
    z.add_argument("--min-ms", type=int, default=250, help="shortest activity collapse to report (default 250)")
    z.add_argument("--window", nargs=2, type=float, action="append", metavar=("T0", "T1"),
                   help="force an assessment of this window (seconds since recording start); repeatable")
    z.add_argument("--no-html", action="store_true")
    z.set_defaults(fn=cmd_analyze)
    a = ap.parse_args()
    sys.exit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
