# d2hunt

A passive stutter flight recorder and analyzer for **The Division 2** on Linux (Steam / Proton, AMD GPU).

It records what the PC is doing about ten times per second while you play, then helps you work out
what was going on when the game stuttered: GPU starved, CPU threads busy, disk or memory pressure,
shader compilation, VRAM overflow, a GPU fault, network activity, throttling, and so on.

- One Python file: `d2hunt.py`
- Python 3.8+, standard library only (nothing to install)
- Developed and tested on Linux Mint 22.3, kernel 7.0, Mesa RADV, Radeon RX 9070 XT, Ryzen 9 3900X,
  Proton Experimental. It should work on other recent distributions with an AMD GPU (`amdgpu`).

> The report lists **leads, not verdicts**. Each ranked cause is a heuristic over counters read from outside the game.

---

## Why it should not trigger Easy Anti-Cheat

`d2hunt` is a separate, normal-user process. It only **reads** files the kernel already exposes:

- `/proc` (per-process and per-thread CPU time, thread state, wait channel, open files, I/O)
- `/sys` (GPU clocks, temperatures, power, PCIe link, VRAM)
- DRM `fdinfo` (per-process GPU engine time, VRAM, GTT, evicted VRAM)
- the kernel log (`journalctl -k`)

It does **not** attach to the game (no ptrace, gdb, strace or perf attach), inject anything (no `LD_PRELOAD`,
Vulkan layer, overlay or MangoHud), or touch the game's memory or files. I can't promise how any anti-cheat
behaves, but nothing here runs inside the game's process or address space.

---

## Setup

```bash
mkdir -p ~/d2hunt && cp d2hunt.py ~/d2hunt/ && cd ~/d2hunt
python3 d2hunt.py doctor        # run once, ideally while the game is running
```

### Hotkey (recommended)

The `mark` command drops a timestamp into the running recording. Bind it to a global shortcut so you can press it
right after each stutter, even in a fullscreen game.

Linux Mint / Cinnamon: **Menu > Keyboard > Shortcuts > Custom Shortcuts > Add custom shortcut**, command:

```
python3 /home/YOU/d2hunt/d2hunt.py mark
```

It only appends a timestamp; no keyboard capture is involved. Each press shows a desktop notification and plays a short
sound, and warns loudly if no recorder is running. Test it once while recording: run `python3 d2hunt.py mark` in a
terminal and look for **"mark saved"**.

### Optional: DXVK / vkd3d logs

Adds timestamped driver log lines next to each stall. Steam > Properties > Launch Options:

```
DXVK_LOG_LEVEL=info DXVK_LOG_PATH=$HOME/d2logs VKD3D_DEBUG=warn VKD3D_LOG_FILE=$HOME/d2logs/vkd3d.log %command%
```

Run `mkdir ~/d2logs` first. `record` tails `~/d2logs/*.log`. Skip this if you want zero changes to how the game launches.

---

## Typical workflow

1. Start the game and get to the place where the stutter happens.
2. In a terminal: `python3 d2hunt.py record` (it waits for the game, locks onto it, and writes `~/d2hunt/session-*.jsonl`).
3. Play. Press the hotkey right after each stutter. If the hotkey does not work, write down the clock time instead.
4. Press **Ctrl+C** (or quit the game).
5. `python3 d2hunt.py analyze` writes `session-*-report.html` (charts) and `session-*-report.md` (text, easy to paste or share).

---

## Commands

### `doctor`

Checks which probes work on this machine (GPU sysfs, fdinfo keys, game process, `/proc/<pid>/io` and `fd` access,
Resizable BAR, kernel log access). Run it once, and again with the game running.

```bash
python3 d2hunt.py doctor
```

### `record`

Samples about 10 times per second (heavier probes every 0.5 s) into `~/d2hunt/session-<date>-<time>.jsonl`
until Ctrl+C or the game exits.

```bash
python3 d2hunt.py record [options]
```

| Option | Default | Meaning |
|---|---|---|
| `--out DIR` | `~/d2hunt` | where sessions are written |
| `--match TEXT` | `thedivision2` | process name or command line substring to look for |
| `--pid N` | search | use this pid instead of searching |
| `--gpu TEXT` | auto | substring of the sysfs card to use, e.g. `card1` |
| `--interval S` | `0.1` | sample period in seconds |
| `--slow S` | `0.5` | period of heavier probes (clocks, file descriptors, meminfo) |
| `--cache-every N` | `4` | scan the shader cache every N slow ticks (4 = every 2 s, in a background thread) |
| `--cache-dir DIR` | auto | shader cache directory to watch (repeatable) |
| `--tail FILE` | none | log file to timestamp-tail (repeatable) |
| `--tail-dir DIR` | `~/d2logs` | directory whose `*.log` files are tailed |
| `--no-wait` | off | exit if the game is not running |
| `--any-rss` | off | lock onto a matching process of any size (default needs at least 1.5 GiB RSS) |
| `--nice N` | `0` | nice value for the recorder |

Under Proton the game appears as `Z:\...\TheDivision2.exe`; the default `--match` handles that.

### `mark`

Adds a timestamp marker ("a stutter just happened") to the running recording. Meant to be bound to a hotkey.

```bash
python3 d2hunt.py mark [--quiet]
```

`--quiet` suppresses the notification and sound. The recorder's pid is kept in `/tmp/d2hunt-<uid>.pid`
and markers in `/tmp/d2hunt-<uid>.marks`.

### `analyze`

Finds stall episodes in a session, ranks likely causes, and writes the reports.

```bash
python3 d2hunt.py analyze [FILE] [--min-ms N] [--window T0 T1] [--no-html] [--out DIR]
```

| Option | Default | Meaning |
|---|---|---|
| `FILE` | newest session | a `session-*.jsonl` file |
| `--min-ms N` | `250` | shortest activity collapse to report. Lower it (for example `80`) to see short hitches. |
| `--window T0 T1` | none | force an assessment of this range, in seconds since the recording started. Repeatable. |
| `--no-html` | off | write only the Markdown report |
| `--out DIR` | `~/d2hunt` | where reports are written |

Examples:

```bash
python3 d2hunt.py analyze                                   # newest session
python3 d2hunt.py analyze ~/d2hunt/session-20261223-204600.jsonl --min-ms 80
python3 d2hunt.py analyze --window 312 318                  # a stutter that was not detected automatically
```

`analyze` prints `hotkey markers recorded: N`. If that is 0 while you pressed the hotkey, the hotkey did not reach the recorder.

---

## What gets recorded

| Signal | What it tells you |
|---|---|
| Per-process GPU engine time, VRAM, GTT, evicted VRAM (DRM fdinfo) | GPU idle versus saturated; VRAM overflowing into system RAM |
| Per-thread CPU time, thread state (R/S/D), wait channel, thread names | which game or Proton thread is busy or blocked, and on what |
| Disk reads, I/O / memory / CPU pressure (PSI), major page faults | asset streaming, memory pressure |
| Files the game newly opens, shader-cache growth | which resource was loaded or compiled at the stutter |
| Kernel log (amdgpu faults, ring timeouts, OOM, hung tasks) | GPU hangs and resets |
| Network receive rate | downloads or server data arriving during a stall |
| GPU and CPU clocks, temperatures, power, PCIe link, Resizable BAR, Mesa and kernel versions | throttling and configuration problems |
| The recorder's own loop delay | whole-OS stalls |

---

## Reading the report

### Overview table

One row per episode: clock time, seconds since start, length, which detector fired, how far activity fell relative to
the recent baseline, the top-ranked lead, and whether you marked it.

Detectors:

- **collapse**: the game's GPU activity fell below 40% of its rolling 8 s median
- **sched-delay**: the recorder itself woke late, which points to an OS-wide stall
- **kernel**: an amdgpu/drm line appeared in the kernel log
- **window**: a range you forced with `--window`, or a hotkey marker

Markers and kernel-log lines are always assessed, even if no detector fired.

### Sustained states

- **GPU starved**: game GPU activity below 25% of the session's normal level for at least 4 s. Many threads near 100% and
  many newly opened files together usually mean **loading or streaming**, not a stutter. Check what you were doing at that time.
- **GPU saturated**: GPU at 97% busy or more. Normal in heavy scenes, but also what a GPU-bound slow frame looks like.

### Cause rules and typical patterns

| Pattern | Likely meaning |
|---|---|
| Loader / worker threads at 100% while the GPU idles, many new files | streaming or job-system burst starving the renderer |
| Compile-worker threads busy plus shader-cache growth | shader or pipeline compilation |
| Threads in `D` state plus I/O pressure | storage or memory-mapped file stall |
| Evicted VRAM above 0 | VRAM pressure |
| GPU 100% busy plus amdgpu kernel lines | GPU fault or hang |
| One non-worker thread at 100% while the GPU idles | CPU-bound game logic, or a render-thread serialization |
| One thread of the graphics layer (`dxvk-cs` under DX11) at about 100% while everything else sleeps | the DXVK command thread is the bottleneck |
| Everything asleep and the GPU idle | waiting on a lock, a server reply or a timer |
| Network receive burst during a stall | data arriving, or another application downloading |

---

## Limits and known issues

- **Time resolution is 100 ms.** Hitches shorter than about 100 ms are not reliably visible.
- **It sees activity, not frame times.** A slow frame while the GPU stays busy looks normal to the recorder. For that you
  need frame-time tracing (for example from kernel amdgpu submission tracing, which needs sudo) or an in-process tool,
  which is exactly what risks the anti-cheat.
- **Long episodes are cut off at about 6 s.** The detector's baseline adapts as it goes, so it stops reporting a long
  collapse after roughly 6 s. Use the "Sustained states" table for the real duration of long starved stretches.
- **Loading screens look like stalls.** GPU idle, many cores busy and hundreds of new files is a load, not a stutter.
- It identifies the *kind* of resource involved (threads, files, memory class), not which in-game asset or effect caused it.
- Measured GPU power and temperature lag behind activity by a short time, so they can look odd right at a stall.

---

## Good test practice

- Change **one thing at a time** between sessions: API (DX11 / DX12), frame cap, Proton build, VRR, overlay, settings.
- Keep a short baseline session (same area, no trigger) next to a session that reproduces the problem.
- Repeat the same encounter twice. If a hitch disappears the second time, it was first-use work such as shader
  compilation; if it comes back at the same moment, it is not.
- Press the hotkey right after each stutter, or write down the clock time.

---

## Investigation log (The Division 2, Central Park Containment, Guardians)

Kept here as a reference for next time.

**Problem:** with a Striker/shield build, getting close to the Guardians and having them dodge sideways dropped the game
from about 170 fps to about 1 frame per 2 seconds in intervals.

**System:** Linux Mint 22.3, kernel 7.0.0-56, Ryzen 9 3900X, 64 GB RAM, RX 9070 XT 16 GB, Mesa 25.2.8 RADV,
Proton Experimental, game on a separate ext4/SSD library.

**Housekeeping found by `doctor`:** Resizable BAR was off (only 0.2 GiB of VRAM visible to the CPU). Fixed in UEFI by
enabling Above 4G Decoding and Resizable BAR and disabling CSM; the card then reported 15.9 GiB visible.

**Run 1: DX11, no frame cap, with Guardians**

- Ruled out: disk I/O, memory pressure, VRAM overflow, kernel GPU faults, throttling, PCIe link speed.
- Short stalls (0.3 to 0.4 s) with about 20 of 24 threads (`Loader N` plus main game threads) at 100% while the GPU activity
  fell to 20 to 40%. This is a streaming or job-system burst starving the renderer.
- The DXVK command thread (`dxvk-cs`) pinned at about 98% while all other threads slept and the GPU idled.
- A main thread at 95% with the rest asleep.
- Network receive bursts of 11 to 31 MB/s at some stalls.
- One kernel line: `dm_handle_vmin_vmax_update [amdgpu] hogged CPU` (the variable refresh rate update).

**Run 2: DX12, 120 fps cap, New York baseline (no Guardians)**

- No short stalls, no kernel lines, no network bursts, no saturated GPU.
- The long GPU-starved stretches were loading screens.

**Run 3: DX12, 120 fps cap, with Guardians**

- No multi-second stalls in the fights. About six 0.1 s hitches and one 0.9 s loader burst in roughly 23 minutes of
  fighting, compared with four bursts in 27 minutes under DX11.
- The GPU was at 97% busy or more for about a third of the session (hotspot 96 to 98 degrees C, about 290 W, clocks steady),
  so those scenes were GPU-bound under the 120 fps cap.
- Some hitches coincided with writes to the game's own `ShaderCache/dx12` folder, which fits first-use pipeline compilation.
- The stutters felt near the end of the session left no trace in the 100 ms data.

**Open ideas:** repeat the same encounter twice to test the shader-compile theory; test VRR off; try another Proton build
(GE-Proton or Stable); disable the Steam overlay; lower the frame cap to 90 to 100; frame-time tracing via the amdgpu kernel
tracepoints (needs sudo).

---

## Files

| Path | Purpose |
|---|---|
| `~/d2hunt/session-*.jsonl` | raw samples (one JSON object per line) |
| `~/d2hunt/session-*-report.md` | text report |
| `~/d2hunt/session-*-report.html` | report with charts |
| `/tmp/d2hunt-<uid>.pid` | pid of the running recorder (removed on exit) |
| `/tmp/d2hunt-<uid>.marks` | hotkey markers for the running session |

## License

Add the license of your choice before publishing.
