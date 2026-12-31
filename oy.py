#!/usr/bin/env python3
"""orqoyoutube (oy) - YouTube in your terminal: video, karaoke lyrics, downloads.

Copyright (C) 2026 orqoyoutube contributors. Licensed under the GNU GPL v3 or later (see LICENSE).

Type plain text to search, pick results by number, use /slash commands.
Backends: yt-dlp (search/info/download), mpv (playback). If they are missing
the script re-launches itself inside `nix shell` (NixOS friendly).
Optional: set ANTHROPIC_API_KEY to enable /sum (AI video summary) and /ask.
"""
import json, os, re, shutil, subprocess, sys, textwrap, urllib.request
import socket, threading, time, shlex, itertools, unicodedata, math

VERSION = "2.0"
SOCK = os.environ.get("YT_SOCK") or f"/tmp/yt-mpv-{os.getuid()}.sock"
TMUX_NAME = os.environ.get("YT_TMUX", "yt")
SELF = os.path.realpath(__file__)            # follow the ~/.local/bin/oy symlink (asr/ lives next to the real file)
PY = sys.executable
STATE = os.path.expanduser("~/.local/state/oy")

# ---- display-width helpers (emoji / CJK are 2 cells wide: len() would misalign the UI) ----------------------
_ANSI = re.compile(r"\033\[[0-9;?<]*[A-Za-z]")
def cw(ch):
    if unicodedata.combining(ch) or ch in "​‍️‎": return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
def dw(s): return sum(cw(c) for c in _ANSI.sub("", s))
def clip(s, w):
    if dw(s) <= w: return s
    out, n = [], 0
    for ch in s:
        k = cw(ch)
        if n + k > w - 1: break
        out.append(ch); n += k
    return "".join(out) + "…"
def padr(s, w): return s + " " * max(0, w - dw(s))

def touch(p):
    try: open(p, "w").close()
    except OSError: pass
def rm(p):
    try: os.remove(p)
    except OSError: pass

# ---- mpv IPC (every UI pane talks to the one player through this socket) ----------------------------------
def ipc(*cmd, timeout=1.0):
    s = socket.socket(socket.AF_UNIX); s.settimeout(timeout)
    try:
        s.connect(SOCK)
        s.sendall(json.dumps({"command": list(cmd), "request_id": 7}).encode() + b"\n")
        buf = b""
        while True:
            data = s.recv(65536)
            if not data: return None                     # player closed the connection
            buf += data
            for line in buf.split(b"\n"):
                try: o = json.loads(line)
                except ValueError: continue
                if o.get("request_id") == 7 or ("error" in o and "event" not in o):
                    return o.get("data") if o.get("error") == "success" else None
    except (OSError, ValueError): return None
    finally: s.close()

def ipc_props(*props, timeout=0.8):
    """read several mpv properties over ONE connection -> {prop: value|None}"""
    out = {p: None for p in props}
    s = socket.socket(socket.AF_UNIX); s.settimeout(timeout)
    try:
        s.connect(SOCK)
        s.sendall(b"".join(json.dumps({"command": ["get_property", p], "request_id": i + 1}).encode() + b"\n"
                           for i, p in enumerate(props)))
        need, buf = set(range(1, len(props) + 1)), b""
        while need:
            data = s.recv(65536)
            if not data: break
            buf += data; lines = buf.split(b"\n"); buf = lines.pop()
            for ln in lines:
                try: o = json.loads(ln)
                except ValueError: continue
                rid = o.get("request_id")
                if rid in need:
                    out[props[rid - 1]] = o.get("data") if o.get("error") == "success" else None; need.discard(rid)
    except (OSError, ValueError): pass
    finally: s.close()
    return out

def sf(ext): return SOCK + ext
def playing_id():
    try: return open(sf(".playing")).read().strip() or None
    except OSError: return None
def setp(name, value): return ipc("set_property", name, value)      # mpv's `set` rejects numbers; set_property doesn't
def do_stop():
    touch(sf(".stop")); ipc("quit")                   # .stop = "user asked", so the queue must not auto-advance

def mmss(x):
    x = int(x or 0); h, r = divmod(x, 3600); m, s_ = divmod(r, 60)
    return f"{h}:{m:02d}:{s_:02d}" if h else f"{m}:{s_:02d}"

def status_line():
    t = ipc("get_property", "time-pos")
    if t is None: return "#[fg=colour240]■ nothing playing"
    d = ipc("get_property", "duration") or 0
    paused = ipc("get_property", "pause"); vol = ipc("get_property", "volume") or 0
    title = (ipc("get_property", "media-title") or "")[:38].replace("#", "##")
    w = 24; f = int(w * t / d) if d else 0
    bar = "━" * f + ("╸" if d and f < w else "") + "─" * max(0, w - f - 1)
    ic = "⏸" if paused else "▶"
    return (f"#[fg=colour209]{ic} #[fg=colour252]{title}  #[fg=colour209]{mmss(t)}#[fg=colour240] {bar} "
            f"#[fg=colour252]{mmss(d) if d else 'live'}  #[fg=colour245]🔊{int(vol)}")

def ctl(action):
    """tmux key bindings and /commands: same actions as the on-screen controls"""
    run_action({"back": "back10", "fwd": "fwd10"}.get(action, action))

SPIN = "✻✺✹✸✷✶"
VERBS = ["Buffering", "Tuning in", "Fetching frames", "Cueing", "Brewing pixels",
         "Warming up", "Untangling streams", "Summoning video"]

class Spinner:
    """Claude-Code style: ✻ Verb… (3s · esc to cancel)"""
    def __init__(self, label=None, out=sys.stdout, center=False):
        self.label, self.out, self.center = label, out, center
    def __enter__(self):
        self.stop_ev = threading.Event(); self.t0 = time.time()
        self.th = threading.Thread(target=self._run, daemon=True); self.th.start(); return self
    def _run(self):
        for i in itertools.count():
            if self.stop_ev.is_set(): return
            el = int(time.time() - self.t0)
            verb = self.label or VERBS[(i // 12) % len(VERBS)]
            dots = "." * (1 + (i // 3) % 3)
            txt = f"\033[38;5;209m{SPIN[i % 6]}\033[0m {verb}{dots:<3} \033[2m({el}s · ctrl-c to cancel)\033[0m"
            if self.center:
                w, h = shutil.get_terminal_size()
                self.out.write(f"\033[?25l\033[{h//2};{max(1,(w-40)//2)}H\033[2K{txt}")
            else:
                self.out.write("\r\033[2K  " + txt)
            self.out.flush(); time.sleep(0.09)
    def __exit__(self, *a):
        self.stop_ev.set(); self.th.join()
        self.out.write("\r\033[2K\033[?25h" if not self.center else "\033[2J\033[H\033[?25h"); self.out.flush()

RES_LIST = [144, 240, 360, 480, 720, 1080]
VO_MODES = {"tct": ["--vo=tct", "--vo-tct-algo=half-blocks", "--vo-tct-buffering=frame"],
            "tct-256": ["--vo=tct", "--vo-tct-algo=half-blocks", "--vo-tct-256=yes", "--vo-tct-buffering=frame"],
            "sixel": ["--vo=sixel"], "kitty": ["--vo=kitty", "--vo-kitty-use-shm=yes"]}

def switching():
    try: return time.time() - os.path.getmtime(sf(".busy")) < 45          # a stale flag must never freeze the UI
    except OSError: return False

def friendly_err(msg):
    m = msg or "unknown error"
    for pat, txt in (("429", "YouTube is rate-limiting this network (HTTP 429) — wait a minute and retry"),
                     ("Sign in to confirm", "YouTube wants a sign-in (bot/age check) for this video"),
                     ("Private video", "this video is private"), ("Video unavailable", "this video is unavailable"),
                     ("not available in your country", "blocked in your country"),
                     ("Unable to download", "network problem while talking to YouTube"),
                     ("Temporary failure", "no network connection")):
        if pat.lower() in m.lower(): return txt
    return re.sub(r"^ERROR:\s*(\[\w+\]\s*[\w-]+:\s*)?", "", m).strip()[:160]

def resolve_stream(url, res, audio=False):
    fmt = "bestaudio/b" if audio else f"b[height<={res}]/bv*[height<={res}]+ba/b"
    err = ""
    for attempt in (1, 2):                                    # one retry: YouTube sometimes fails the first call
        p = subprocess.run(["yt-dlp", "-4", "--no-playlist", "--no-warnings", "-f", fmt,
                            "--print", "%(title)s", "--print", "%(urls)s", url], capture_output=True, text=True)
        lines = p.stdout.split("\n")
        title = lines[0].strip() if lines and lines[0].strip() else url
        urls = [u for u in lines[1:] if u.startswith("http")]
        if urls: return title, urls
        err = (p.stderr.strip().splitlines() or ["could not resolve video"])[-1]
        if "unavailable" in err.lower() or "private" in err.lower(): break
        time.sleep(1)
    raise RuntimeError(friendly_err(err))

EQ = " ▁▂▃▄▅▆▇█"
def equalizer(w, rows, tt, amp=1.0):
    """animated bars, returns `rows` strings (top first), orange gradient"""
    n = max(8, min(34, w // 2 - 2)); vals = []
    for i in range(n):
        v = (math.sin(tt * 2.1 + i * 0.55) + math.sin(tt * 3.3 + i * 0.9) + math.sin(tt * 1.3 + i * 0.21) + 3) / 6
        vals.append(max(0.04, v * amp))
    lines = []
    for r in range(rows - 1, -1, -1):
        row = ""
        for v in vals:
            rem = int(v * rows * 8) - r * 8
            row += (EQ[8] if rem >= 8 else EQ[rem] if rem > 0 else " ") + " "
        lines.append(f"\033[38;5;{[196, 202, 208, 214, 220, 226][min(5, r * 6 // max(1, rows))]}m{row}\033[0m")
    return lines, n * 2

LOGO = ["┏━┓ ╻ ╻", "┃ ┃ ┗┳┛", "┗━┛  ╹ "]
def draw_splash(note="", audio_title=None, paused=False):
    w, h = shutil.get_terminal_size(); tt = time.time()
    rows = max(3, min(8, h // 4))
    eq, ew = equalizer(w, rows, tt, 0.12 if paused else 1.0)
    out = ["\033[H"]; lines = []
    if audio_title is None:
        lines += [f"\033[1;38;5;209m{l}\033[0m" for l in LOGO]; widths = [7] * 3
        lines += ["", "\033[1m" + " ".join("orqoyoutube") + "\033[0m", "\033[2mYouTube, right in your terminal\033[0m", ""]
        widths += [0, 21, 31, 0]
    else:
        lines += ["", f"\033[1;38;5;209m♪\033[0m", f"\033[1m{clip(audio_title, w - 6)}\033[0m", ""]; widths = [0, 1, dw(clip(audio_title, w - 6)), 0]
    lines += eq; widths += [ew] * len(eq)
    if audio_title is None:
        tips = ["type to search · pick a number to play", "⌥p pause · ⌥←/→ seek · ⌥↑/↓ volume · ⌥q stop", "/help shows everything"]
        lines += [""] + [f"\033[2m{t_}\033[0m" for t_ in tips]; widths += [0] + [dw(t_) for t_ in tips]
        if note: lines += ["", note]; widths += [0, dw(note)]
    top = max(0, (h - len(lines)) // 2)
    out.append("\n" * 0)
    for i in range(h):
        j = i - top
        if 0 <= j < len(lines):
            pad = max(0, (w - (widths[j] if widths[j] else dw(lines[j]))) // 2)
            out.append(f"\033[{i + 1};1H\033[2K" + " " * pad + lines[j])
        else: out.append(f"\033[{i + 1};1H\033[2K")
    sys.stdout.write("".join(out)); sys.stdout.flush()

_mfd = None
def screen_mouse():
    """click on the picture = play / pause, wheel = volume (like a web player)"""
    import select
    global _mfd
    if _mfd is None or not select.select([_mfd], [], [], 0)[0]: return
    try: data = os.read(_mfd, 512).decode(errors="ignore")
    except OSError: return
    for m in re.finditer(r"\033\[<(\d+);(\d+);(\d+)([Mm])", data):
        b, ev = int(m.group(1)), m.group(4)
        if ev != "M": continue
        if b == 0 and playing_id(): ipc("cycle", "pause")
        elif b == 64: ipc("add", "volume", 5)
        elif b == 65: ipc("add", "volume", -5)

def screen_main():
    """The right-hand pane for the whole session: splash <-> player. It never exits, so the layout never jumps."""
    global _mfd
    import termios, tty
    _old = None
    if sys.stdin.isatty():
        _mfd = sys.stdin.fileno(); _old = termios.tcgetattr(_mfd); tty.setcbreak(_mfd)
        sys.stdout.write("\033[?1000h\033[?1006h")
    prefs = {"res": int(os.environ.get("YT_RES", "480")), "vo": os.environ.get("YT_VO", "tct")}
    note = ""
    sys.stdout.write("\033[2J\033[?25l")
    try:
        while True:
            for e_ in (".playing", ".busy", ".state", ".req", ".stop"): rm(sf(e_))
            touch(sf(".idle")); req = None
            while req is None:
                if os.path.exists(sf(".play")):
                    try: req = json.load(open(sf(".play")))
                    except ValueError: pass
                    rm(sf(".play"))
                    if req: break
                draw_splash(note); screen_mouse(); time.sleep(0.12)
            rm(sf(".idle")); note = ""
            open(sf(".playing"), "w").write(str(req.get("id", "0")))
            reason, msg = play_session(req, prefs)
            for e_ in (".playing", ".busy", ".state", ".req"): rm(sf(e_))
            if reason == "ended": touch(sf(".ended")); note = "\033[32m✓ finished\033[0m"
            elif reason == "failed": open(sf(".failed"), "w").write(msg); note = f"\033[31m✗ {clip(msg, 70)}\033[0m"
            sys.stdout.write("\033[2J")
    finally:
        sys.stdout.write("\033[?25h\033[?1000l\033[?1006l")
        if _old is not None: termios.tcsetattr(_mfd, termios.TCSADRAIN, _old)

def play_session(req, prefs):
    url, audio = req["url"], bool(req.get("audio")); start = None
    while True:
        touch(sf(".busy")); rm(sf(".req"))
        json.dump({"res": prefs["res"], "vo": prefs["vo"], "audio": audio}, open(sf(".state"), "w"))
        sys.stdout.write("\033[2J")
        try:
            with Spinner(f"Loading {prefs['res']}p" if start is None and not audio else "Loading audio" if audio and start is None
                         else f"Switching to {prefs['res']}p · {prefs['vo']}", center=True):
                title, urls = resolve_stream(url, prefs["res"], audio)
        except KeyboardInterrupt: return "stopped", ""
        except Exception as ex: return "failed", str(ex)
        rm(sf(".busy"))
        log = sf(".mpvlog"); rm(log)
        cmd = ["mpv", "--really-quiet", "--no-input-terminal", "--hwdec=no", "--framedrop=vo", "--profile=fast", f"--input-ipc-server={SOCK}",
               f"--log-file={log}", "--msg-level=all=error", f"--force-media-title={title}", urls[0]]
        cmd += ["--no-video"] if audio else VO_MODES.get(prefs["vo"], [f"--vo={prefs['vo']}"])
        if len(urls) > 1: cmd.append(f"--audio-file={urls[1]}")
        try:
            dev = open(sf(".out")).read().strip()
            if dev: cmd.append(f"--audio-device={dev}")
        except OSError: pass
        if start: cmd.append(f"--start={start:.1f}")
        sys.stdout.write("\033[2J\033[H"); sys.stdout.flush()
        t_start = time.time()
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL); sw = None; last_pp = 0; paused = False
        while proc.poll() is None:
            if os.path.exists(sf(".req")):
                try: sw = json.load(open(sf(".req")))
                except ValueError: sw = {}
                rm(sf(".req")); touch(sf(".busy")); break
            if audio:
                if time.time() - last_pp > 0.6: paused = bool(ipc("get_property", "pause")); last_pp = time.time()
                draw_splash("", title, paused); screen_mouse(); time.sleep(0.1)
            else: screen_mouse(); time.sleep(0.08)
        if not sw:
            rc = proc.returncode
            if os.path.exists(sf(".stop")): rm(sf(".stop")); return "stopped", ""
            if rc != 0 or time.time() - t_start < 2.5:
                try: tail = [l for l in open(log).read().splitlines() if l.strip()][-1]
                except Exception: tail = f"player exited with code {rc}"
                return "failed", re.sub(r"^\[\w+\]\s*", "", tail)
            return "ended", ""
        pos = ipc("get_property", "time-pos"); ipc("quit")
        try: proc.wait(4)
        except subprocess.TimeoutExpired: proc.kill()
        prefs["res"] = int(sw.get("res", prefs["res"])); prefs["vo"] = sw.get("vo", prefs["vo"]); start = pos

def request_switch(**kw):
    if not playing_id(): raise ValueError("nothing is playing")
    try: cur = json.load(open(sf(".state")))
    except Exception: cur = {"res": 480, "vo": "tct"}
    cur.update(kw); json.dump(cur, open(sf(".req"), "w"))

# ---- audio output control (one device, or several at once via a PipeWire combine-sink) --------------------
def list_outputs():
    """[(node_name, description)] from mpv itself (works for any PipeWire sink incl. bluetooth)"""
    devs = ipc("get_property", "audio-device-list", timeout=2) or []
    out = []
    for d_ in devs:
        n = d_.get("name", "")
        if n.startswith("pipewire/") and n != "pipewire" and "oy_combined" not in n:
            out.append((n.split("/", 1)[1], d_.get("description") or n))
    return out

def read_sel():
    try: return json.load(open(sf(".outsel")))
    except Exception: return []

def kill_combiner():
    try:
        pid = int(open(sf(".comb")).read()); os.kill(pid, 15)
    except Exception: pass
    try: os.remove(sf(".comb"))
    except OSError: pass

def apply_outputs(nodes):
    kill_combiner()
    if not nodes: dev = "auto"
    elif len(nodes) == 1: dev = "pipewire/" + nodes[0]
    else:
        subprocess.Popen([PY, SELF, "--combine", ",".join(nodes)], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(30):                                   # wait for the virtual sink to appear
            time.sleep(0.15)
            if "oy_combined" in subprocess.run(["pw-cli", "ls", "Node"], capture_output=True, text=True).stdout: break
        dev = "pipewire/oy_combined"
    setp("audio-device", dev)
    open(sf(".out"), "w").write(dev); json.dump(nodes, open(sf(".outsel"), "w"))

def next_output():
    outs = [n for n, _ in list_outputs()]; sel = read_sel()
    order = [[]] + [[n] for n in outs]
    cur = order.index(sel) if sel in order else 0
    apply_outputs(order[(cur + 1) % len(order)])

def out_label(cache={"t": 0, "m": {}}):
    sel = read_sel()
    if not sel: return "DEFAULT"
    if len(sel) > 1: return f"{len(sel)} OUTPUTS"
    if time.time() - cache["t"] > 5: cache["m"] = dict(list_outputs()); cache["t"] = time.time()
    return cache["m"].get(sel[0], sel[0]).upper()

def combine_main(names):
    open(sf(".comb"), "w").write(str(os.getpid()))
    rules = " ".join('{ matches = [ { media.class = "Audio/Sink" node.name = "%s" } ] actions = { create-stream = { } } }' % n
                     for n in names.split(","))
    conf = ('{ combine.mode = sink node.name = oy_combined node.description = "orqoyoutube (all outputs)" '
            'combine.latency-compensate = true combine.props = { audio.position = [ FL FR ] } stream.props = { } '
            f'stream.rules = [ {rules} ] }}')
    p = subprocess.Popen(["pw-cli"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    p.stdin.write(f"load-module libpipewire-module-combine-stream {conf}\n"); p.stdin.flush()
    import signal
    def bye(*a): p.kill(); sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
    while True:                                               # live while the oy session lives
        time.sleep(2)
        if subprocess.run(["tmux", "-L", TMUX_NAME, "list-sessions"], capture_output=True).returncode != 0: bye()

def out_main():
    import termios, tty, select
    outs = list_outputs(); sel = set(read_sel())
    if not outs: print("no audio outputs found (is a video playing?)"); time.sleep(2); return
    fd = sys.stdin.fileno(); old = termios.tcgetattr(fd); tty.setcbreak(fd)
    sys.stdout.write("\033[2J\033[?25l\033[?1000h\033[?1006h"); sys.stdout.flush()
    OR, DM, R = "\033[38;5;209m", "\033[2m", "\033[0m"; cur = 0
    try:
        while True:
            out = ["\033[H\033[J", f"\n  {OR}🔊 Output{R}   {DM}tick one = that speaker · tick several = all at once (synced){R}\n\n"]
            for i, (n, d_) in enumerate(outs):
                out.append(f"  {OR + '▸' + R if i == cur else ' '} {OR + '[x]' + R if n in sel else DM + '[ ]' + R}  {d_}\n")
            out.append(f"\n  {OR + '▸' + R if cur == len(outs) else ' '} \033[48;5;209;38;5;234;1m  Apply  {R}   "
                       f"{DM}ticked: {len(sel) or 'default output'}{R}\n\n  {DM}↑↓ move · space/click toggle · enter apply · c clear · esc close{R}")
            sys.stdout.write("".join(out)); sys.stdout.flush()
            if not select.select([fd], [], [], 1)[0]: continue
            b = os.read(fd, 64).decode(errors="ignore")
            while b:
                m = re.match(r"\033\[<(\d+);(\d+);(\d+)([Mm])", b)
                if m:
                    bt, x, y, ev = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4); b = b[m.end():]
                    if bt == 0 and ev == "M":
                        i = y - 4
                        if 0 <= i < len(outs): cur = i; sel ^= {outs[i][0]}
                        elif i == len(outs) + 1: apply_outputs([n for n, _ in outs if n in sel]); return
                    continue
                if b.startswith("\033[A"): cur = (cur - 1) % (len(outs) + 1); b = b[3:]
                elif b.startswith("\033[B"): cur = (cur + 1) % (len(outs) + 1); b = b[3:]
                elif b[0] == " ":
                    b = b[1:]
                    if cur < len(outs): sel ^= {outs[cur][0]}
                elif b[0] == "c": sel.clear(); b = b[1:]
                elif b[0] in "\r\n":
                    apply_outputs([n for n, _ in outs if n in sel]); return
                elif b[0] in "q\x1b" and len(b) == 1: return
                else: b = b[1:]
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\033[?1000l\033[?1006l\033[?25h"); sys.stdout.flush()

# ---- karaoke / subtitles pane (sits UNDER the video) ------------------------
import html as _html, tempfile, urllib.parse
def _ts(x):
    p = x.split(":"); v = 0.0
    for q in p: v = v * 60 + float(q)
    return v

def parse_vtt(path):
    txt = open(path, encoding="utf-8", errors="ignore").read().replace("\r", "")
    cues = []
    for b in re.split(r"\n\s*\n", txt):
        ls = b.strip().split("\n")
        i = next((k for k, l in enumerate(ls) if "-->" in l), None)
        if i is None: continue
        m = re.match(r"\s*([\d:.]+)\s*-->\s*([\d:.]+)", ls[i])
        st, en = _ts(m.group(1)), _ts(m.group(2))
        if en - st < 0.05: continue
        body = ls[i + 1:]
        tagged = [l for l in body if re.search(r"<\d\d:\d\d:\d\d\.\d+>", l)]
        clean = lambda t: _html.unescape(re.sub(r"</?c[^>]*>|</?[a-z][^>]*>", "", t)).strip()
        if tagged:
            parts = re.split(r"<(\d\d:\d\d:\d\d\.\d+)>", tagged[-1])
            words = [(st, clean(parts[0]))] if clean(parts[0]) else []
            for k in range(1, len(parts), 2):
                w = clean(parts[k + 1]) if k + 1 < len(parts) else ""
                if w: words.append((_ts(parts[k]), w))
            if not words: continue
            cues.append({"s": st, "e": en, "w": words})
        else:
            t = " ".join(clean(l) for l in body if clean(l))
            if t and (not cues or cues[-1]["w"] is not None or cues[-1]["t"] != t):
                cues.append({"s": st, "e": en, "w": None, "t": t})
    for a, b in zip(cues, cues[1:]):          # no overlap between neighbouring lines
        if a["e"] > b["s"]: a["e"] = b["s"]
    return cues

import unicodedata, difflib
_CYR = {"а":"a","б":"b","в":"v","г":"g","д":"d","е":"e","ё":"yo","ж":"j","з":"z","и":"i","й":"y","к":"k","л":"l","м":"m",
        "н":"n","о":"o","п":"p","р":"r","с":"s","т":"t","у":"u","ф":"f","х":"x","ц":"ts","ч":"ch","ш":"sh","щ":"sh",
        "ъ":"","ы":"i","ь":"","э":"e","ю":"yu","я":"ya","ў":"o","қ":"q","ғ":"g","ҳ":"h","ә":"a","ө":"o","ү":"u",
        "ң":"ng","һ":"h","і":"i","ї":"i","є":"e","ı":"i","ş":"s","ğ":"g","ç":"c","ö":"o","ü":"u","ä":"a","ʻ":"","’":"","'":"","`":"","‘":""}
def _norm(x):
    """lowercase + Cyrillic/Latin/Turkish diacritics folded so 'Ёр' == 'Yor', 'Güzel' == 'guzel'"""
    x = "".join(_CYR.get(ch, ch) for ch in x.lower())
    x = "".join(ch for ch in unicodedata.normalize("NFKD", x) if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", x).strip()

def clean_title(t):
    t = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", t)                 # (Official Video) [Lyrics] ...
    t = re.sub(r"(?i)\b(official|lyrics?|video|audio|hd|4k|remaster(ed)?|mv|music video|visualizer|klip|клип|rasmiy|"
               r"yangi|new|премьера|premyera|konsert|concert|live)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip(" -|~–—/")

def _curl(url, post=None, headers=()):
    cmd = ["curl", "-4", "-s", "--max-time", "9", "-H", "User-Agent: Mozilla/5.0 yt-cli"]
    for h in headers: cmd += ["-H", h]
    if post: cmd += ["-X", "POST", "-d", post]
    try: return subprocess.run([*cmd, url], capture_output=True, text=True).stdout
    except Exception: return ""

def _curl_json(url, **k):
    try: return json.loads(_curl(url, **k))
    except ValueError: return None

def spread_words(st, nxt, txt):
    words = txt.split()
    span = min(nxt - st, max(2.0, 0.5 * len(words) + 1.0))         # don't stretch over instrumental gaps
    wt = [len(w) + 1 for w in words]; tot = sum(wt) or 1; acc = 0; ws = []
    for w, k in zip(words, wt): ws.append((st + span * acc / tot, w)); acc += k
    return {"s": st, "e": nxt, "we": st + span, "w": ws}

def lrc_to_cues(lrc):
    rows = []
    for ln in lrc.splitlines():
        stamps = re.findall(r"\[(\d+):(\d+(?:\.\d+)?)\]", ln)
        txt = re.sub(r"\[[^\]]*\]", "", ln).strip()
        for mm, ss in stamps: rows.append((int(mm) * 60 + float(ss), txt))
    rows.sort()
    cues = []
    for i, (st, txt) in enumerate(rows):
        if not txt: continue
        nxt = rows[i + 1][0] if i + 1 < len(rows) else st + 6
        cues.append(spread_words(st, nxt, txt))
    return cues

def plain_to_cues(text, dur):
    """lyrics without timing: spread lines over the song (user can nudge with the sync buttons)"""
    lines = [l.strip() for l in text.splitlines() if l.strip() and not re.match(r"^\[.*\]$", l.strip())]
    if len(lines) < 4 or not dur: return None
    a0, a1 = min(20.0, 0.08 * dur), dur * 0.94
    w = [len(l) + 12 for l in lines]; tot = sum(w); acc = 0; cues = []
    for l, k in zip(lines, w):
        st = a0 + (a1 - a0) * acc / tot; acc += k; en = a0 + (a1 - a0) * acc / tot
        cues.append(spread_words(st, en, l))
    return cues

def cues_to_lrc(cues, title=""):
    out = [f"[ti:{title}]", "[by:yt-cli]"] if title else []
    for c in cues:
        t = " ".join(x for _, x in c["w"]) if c.get("w") else c.get("t", "")
        out.append(f"[{int(c['s'] // 60):02d}:{c['s'] % 60:05.2f}]{t}")
    return "\n".join(out) + "\n"

def parse_srt(path):
    txt = open(path, encoding="utf-8", errors="ignore").read().replace("\r", "")
    cues = []
    for b in re.split(r"\n\s*\n", txt):
        m = re.search(r"([\d:,]+)\s*-->\s*([\d:,]+)\n(.+)", b, re.S)
        if not m: continue
        t = re.sub(r"<[^>]+>|\s+", " ", m.group(3)).strip()
        if t: cues.append(spread_words(_ts(m.group(1).replace(",", ".")), _ts(m.group(2).replace(",", ".")), t))
    return cues

# --- sources ----------------------------------------------------------------
def _match(trackname, vnorm, vtok):
    tn = _norm(trackname)
    if len(tn) < 3: return False
    if tn in vnorm: return True
    tt = set(tn.split())
    return len(tt) >= 2 and len(tt & vtok) / len(tt) >= 0.75

def _queries(meta, q):
    artist, track, title, channel = meta
    ct = clean_title(title)
    qs = [q] if q else []
    if not q:
        if artist and track: qs.append(f"{artist} {track}")
        parts = [p.strip() for p in re.split(r"\s+[-–—|]\s+|\s*/\s*", ct) if p.strip()]
        if len(parts) >= 2: qs += [" ".join(parts[:2]), parts[1], parts[0]]
        qs.append(ct)
        ch = re.sub(r"(?i)\s*-\s*topic$|vevo$|official$|music$", "", channel or "").strip()
        if ch and ch.lower() not in ct.lower(): qs.append(f"{ch} {ct}")
    seen, out = set(), []
    for x in qs:
        if x and _norm(x) not in seen: seen.add(_norm(x)); out.append(x)
    return out

def _pick(cands, dur, vnorm, vtok, forced):
    best = None
    for name, d, payload in cands:
        if not forced and not _match(name, vnorm, vtok): continue
        dd = abs(d - dur) if (dur and d) else 0
        if dur and d and dd > (30 if forced else 9): continue
        if best is None or dd < best[0]: best = (dd, payload)
    return best[1] if best else None

def src_lrclib(meta, dur, q, vnorm, vtok):
    artist, track = meta[0], meta[1]
    if artist and track and not q:
        r = _curl_json("https://lrclib.net/api/get?" + urllib.parse.urlencode(
            {"artist_name": artist, "track_name": track, "duration": int(dur or 0)}))
        if isinstance(r, dict) and r.get("syncedLyrics"):
            c = lrc_to_cues(r["syncedLyrics"]);
            if len(c) >= 3: return c, "synced lyrics · LRCLIB"
    for qq in _queries(meta, q):
        res = _curl_json("https://lrclib.net/api/search?q=" + urllib.parse.quote(qq)) or []
        r = _pick([(x.get("trackName") or "", x.get("duration") or 0, x) for x in res if x.get("syncedLyrics")],
                  dur, vnorm, vtok, bool(q))
        if r:
            c = lrc_to_cues(r["syncedLyrics"])
            if len(c) >= 3: return c, "synced lyrics · LRCLIB"
    return None

def src_netease(meta, dur, q, vnorm, vtok):
    hd = ("Referer: https://music.163.com",)
    for qq in _queries(meta, q)[:4]:
        res = _curl_json("https://music.163.com/api/search/get", post=urllib.parse.urlencode(
            {"s": qq, "type": 1, "offset": 0, "limit": 8}), headers=hd)
        songs = ((res or {}).get("result") or {}).get("songs") or []
        sid = _pick([(x.get("name") or "", (x.get("duration") or 0) / 1000, x["id"]) for x in songs],
                    dur, vnorm, vtok, bool(q))
        if sid:
            ly = _curl_json(f"https://music.163.com/api/song/lyric?id={sid}&lv=1&kv=1&tv=-1", headers=hd) or {}
            c = lrc_to_cues((ly.get("lrc") or {}).get("lyric") or "")
            if len(c) >= 3: return c, "synced lyrics · NetEase"
    return None

def src_description(desc, dur):
    if not desc: return None
    lines = desc.splitlines()
    ts = []
    for l in lines:
        m = re.match(r"^\s*[\[\(]?((?:\d{1,2}:)?\d{1,2}:\d{2})[\]\)]?\s*[-–—:]?\s*(\S.*)$", l)
        if m: ts.append((_ts(m.group(1)), m.group(2).strip()))
    if len(ts) >= 12 and dur and (dur / len(ts)) < 20:                    # timestamped lyrics (not chapters)
        cues = [spread_words(st, ts[i + 1][0] if i + 1 < len(ts) else st + 5, tx) for i, (st, tx) in enumerate(ts)]
        return cues, "lyrics from description"
    bad = re.compile(r"(?i)http|www\.|@\w|^[#•▶►→]|^(subscribe|follow|instagram|facebook|telegram|tiktok|copyright|provided to|"
                     r"released on|music by|produced by|stream|listen (on|to us)|obuna|подпис|abone|reklama|homiy|contact|booking)|©")
    runs, cur, gap = [], [], 0
    for l in lines + [""]:
        t = l.strip()
        if t and len(t) <= 90 and not bad.search(t): cur.append(t); gap = 0
        elif not t and cur and gap == 0: gap = 1
        else:
            if cur: runs.append(cur)
            cur, gap = [], 0
    runs = [r for r in runs if len(r) >= 8]
    if not runs: return None
    c = plain_to_cues("\n".join(max(runs, key=len)), dur)
    return (c, "lyrics from description · estimated timing") if c else None

def src_ovh(meta, dur):
    artist, track, title, channel = meta
    ct = clean_title(title); parts = [p.strip() for p in re.split(r"\s+[-–—|]\s+", ct) if p.strip()]
    pairs = []
    if artist and track: pairs.append((artist, track))
    if len(parts) >= 2: pairs += [(parts[0], parts[1]), (parts[1], parts[0])]
    for a, t in pairs:
        r = _curl_json(f"https://api.lyrics.ovh/v1/{urllib.parse.quote(a)}/{urllib.parse.quote(t)}") or {}
        c = plain_to_cues(r.get("lyrics") or "", dur)
        if c: return c, "plain lyrics · estimated timing"
    return None

# --- Telegram's tinyasr: offline speech recognition with word timestamps (Uzbek, Turkish, Kazakh, ...) ----------
ASRD = os.path.expanduser("~/.cache/yt/tinyasr")
ASRBIN = os.path.join(os.path.dirname(SELF), "asr", "yt-asr")
HFM = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models/"
PACK = {"uz": "uz", "tr": "tr-az", "az": "tr-az", "kk": "kk-ky", "ky": "kk-ky", "tt": "tt-ba", "ba": "tt-ba", "tk": "tk",
        "tg": "tg", "ru": "en-ru-uk", "uk": "en-ru-uk", "en": "en-ru-uk", "fa": "fa", "ar": "ar", "mn": "mn", "he": "he",
        "hi": "hi-mr-ur", "ur": "hi-mr-ur", "ja": "ja", "ko": "ko", "zh": "zh", "es": "en-es-it-pt", "it": "en-es-it-pt",
        "pt": "en-es-it-pt", "fr": "fr-de", "de": "fr-de", "ka": "ka-hy", "hy": "ka-hy", "pl": "pl-cs-sk", "id": "id-ms"}

def _tool(cmd, **k):
    if shutil.which(cmd[0]) is None and cmd[0] in ("cargo", "gcc", "git"):
        cmd = ["nix", "shell", "nixpkgs#cargo", "nixpkgs#rustc", "nixpkgs#gcc", "nixpkgs#git", "--command", *cmd]
    return subprocess.run(cmd, capture_output=True, text=True, **k)

def _model(name, status):
    os.makedirs(os.path.join(ASRD, "models"), exist_ok=True)
    p = os.path.join(ASRD, "models", name)
    if os.path.exists(p): return p
    status(f"AI: downloading {name} (first time)")
    import gzip
    subprocess.run(["curl", "-4", "-sL", "-o", p + ".gz", HFM + name + ".gz"])
    try:
        with gzip.open(p + ".gz") as g, open(p + ".part", "wb") as o: shutil.copyfileobj(g, o)
    except Exception: raise RuntimeError(f"could not download {name}")
    os.rename(p + ".part", p); os.remove(p + ".gz")
    return p

def ensure_asr(status):
    if os.path.exists(ASRBIN): return
    src = os.path.join(ASRD, "src-repo"); os.makedirs(ASRD, exist_ok=True)
    if not os.path.isdir(os.path.join(src, "src")):
        status("AI: fetching speech engine (first time)")
        _tool(["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--sparse", "https://github.com/dkaraush/tinyasr.git", src])
        _tool(["git", "sparse-checkout", "set", "src", "include"], cwd=src)
    lib = os.path.join(src, "target/release/libtinyasr.a")
    if not os.path.exists(lib):
        status("AI: building speech engine (first time only, ~1 min)")
        _tool(["cargo", "build", "--release", "--features", "c-api"], cwd=src)
    status("AI: linking")
    c = os.path.join(os.path.dirname(ASRBIN), "yt-asr.c")
    _tool(["gcc", "-O2", "-o", ASRBIN, c, f"-I{src}/include", lib, "-lpthread", "-ldl", "-lm"])
    if not os.path.exists(ASRBIN): raise RuntimeError("could not build tinyasr (need cargo + gcc)")

def uz_classic(t):
    """tinyasr writes the new Uzbek Latin (ş ç ö ğ); YT_ALPHABET=new keeps it, default = sh ch o' g'"""
    if os.environ.get("YT_ALPHABET", "old") == "new": return t
    for a_, b_ in (("ş", "sh"), ("Ş", "Sh"), ("ç", "ch"), ("Ç", "Ch"), ("ö", "o'"), ("Ö", "O'"), ("ğ", "g'"), ("Ğ", "G'")): t = t.replace(a_, b_)
    return t

def words_to_cues(words):
    cues, cur = [], []
    def flush():
        if not cur: return
        ws = [(w["start"], w["text"]) for w in cur]
        cues.append({"s": max(0, cur[0]["start"] - 0.25), "e": cur[-1]["end"] + 1.0, "we": cur[-1]["end"] + 0.4, "w": ws})
    prev = None
    for w in words:
        if cur and (w["start"] - prev["end"] > 1.1 or re.search(r"[.!?…]$", prev["text"]) or len(cur) >= 8
                    or sum(len(x["text"]) + 1 for x in cur) > 46):
            flush(); cur.clear()
        cur.append(w); prev = w
    flush()
    for x, y in zip(cues, cues[1:]):
        if x["e"] > y["s"]: x["e"] = y["s"]
        x["we"] = min(x["we"], x["e"])
    return cues

def src_tinyasr(url, status, lang=None):
    ensure_asr(status)
    d = tempfile.mkdtemp(prefix="ytasr")
    status("AI: extracting audio")
    subprocess.run(["yt-dlp", "-4", "--no-playlist", "-q", "--no-warnings", "-x", "--audio-format", "wav",
                    "--postprocessor-args", "ffmpeg:-ar 16000 -ac 1", "-o", f"{d}/a.%(ext)s", url], capture_output=True)
    if not os.path.exists(f"{d}/a.wav"): raise RuntimeError("could not get audio")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", f"{d}/a.wav", "-f", "f32le", "-ar", "16000", "-ac", "1", f"{d}/a.f32"])
    vad = _model("silero_vad.onnx", status)
    lang = lang or os.environ.get("YT_ASR_LANG")
    if not lang:
        status("AI: detecting language")
        r = subprocess.run([ASRBIN, "lid", f"{d}/a.f32", _model("tinylid.bin", status), vad, ",".join(PACK)],
                           capture_output=True, text=True).stdout.split()
        # singing confuses language-ID: trust it only when it is confident, else assume Uzbek (the usual case here)
        lang = r[0] if len(r) == 2 and r[0] in PACK and float(r[1]) >= 0.6 else "uz"
    model = _model(PACK.get(lang, "uz") + ".tzf", status)
    status(f"AI: listening ({lang}) 0%")
    out = open(f"{d}/out.jsonl", "w")
    p = subprocess.Popen([ASRBIN, "asr", f"{d}/a.f32", model, vad, lang], stdout=out, stderr=subprocess.PIPE, text=True)
    for ln in p.stderr:
        try: status(f"AI: listening ({lang}) {int(float(ln) * 100)}%")
        except ValueError: pass
    p.wait(); out.close()
    words = []
    for ln in open(f"{d}/out.jsonl"):
        try: words += json.loads(ln)
        except ValueError: pass
    if lang == "uz":
        for w in words: w["text"] = uz_classic(w["text"])
    c = words_to_cues(words)
    return (c, f"AI lyrics · tinyasr ({lang})") if len(c) >= 2 else None

LYC = os.path.expanduser("~/.cache/yt/lyrics")
def vid_of(url):
    m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url); return m.group(1) if m else None

def fetch_lyrics(url, q=None, ai=False, file=None, status=lambda s: None):
    """-> (cues, label) | (None, None).
    captions > LRCLIB > NetEase > description > auto-captions/ovh ...  (AI/Whisper on demand)"""
    vid = vid_of(url); cf = os.path.join(LYC, f"{vid}.json") if vid else None
    if file:
        ext = os.path.splitext(file)[1].lower(); p = os.path.expanduser(file)
        if ext == ".lrc": return lrc_to_cues(open(p, encoding="utf-8", errors="ignore").read()), "file · " + os.path.basename(p)
        if ext == ".srt": return parse_srt(p), "file · " + os.path.basename(p)
        if ext == ".vtt": return parse_vtt(p), "file · " + os.path.basename(p)
        return plain_to_cues(open(p, encoding="utf-8", errors="ignore").read(), 240), "file (estimated timing)"
    if ai:
        try: r = src_tinyasr(url, status, None if ai is True else ai)
        except Exception as ex: status(f"AI failed: {ex}"); time.sleep(3); r = None
        if r and cf: _save(cf, r)
        return r or (None, None)
    if cf and not q and os.path.exists(cf):
        try:
            j = json.load(open(cf)); return j["cues"], j["label"] + " · cached"
        except Exception: pass
    d = tempfile.mkdtemp(prefix="ytsubs")
    langs = os.environ.get("YT_SUBLANG", "en.*,en,.*-orig,uz.*,tr.*,ru.*,az.*,kk.*,ky.*")
    status("Reading video info")
    ps = subprocess.Popen(["yt-dlp", "-4", "--skip-download", "--write-subs", "--write-auto-subs", "--sub-langs", langs,
                           "--sub-format", "vtt", "--no-warnings", "-q", "--no-playlist", "-o", f"{d}/s", url],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        j = json.loads(subprocess.run(["yt-dlp", "-4", "-J", "--no-playlist", "--no-warnings", url],
                                      capture_output=True, text=True).stdout)
    except ValueError: j = {}
    meta = tuple((j.get(k) or "") for k in ("artist", "track", "title", "channel"))
    dur = float(j.get("duration") or 0); desc = j.get("description") or ""
    music = "Music" in (j.get("categories") or [])
    vnorm = _norm(meta[2]); vtok = set(vnorm.split())
    ps.wait()
    vtts = sorted(x for x in os.listdir(d) if x.endswith(".vtt"))
    vtts.sort(key=lambda x: (".en" not in x, "orig" in x))
    auto = manual = None
    for x in vtts:
        c = parse_vtt(os.path.join(d, x))
        if len(c) < 3: continue
        if any(q_["w"] for q_ in c):
            if auto is None: auto = (c, "auto-captions")
        elif manual is None:
            out = []
            for c_ in c:
                txt = re.sub(r"[♪♫]", "", c_["t"]).strip()
                if txt: out.append(spread_words(c_["s"], c_["e"], txt))
            if len(out) >= 3: manual = (out, "captions")
    def done(r):
        if r and cf and not q: _save(cf, r)
        return r
    if manual and not q: return done(manual)
    for name, fn in (("LRCLIB", lambda: src_lrclib(meta, dur, q, vnorm, vtok)),
                     ("NetEase", lambda: src_netease(meta, dur, q, vnorm, vtok))):
        status(f"Searching {name}")
        try: r = fn()
        except Exception: r = None
        if r: return done(r)
    status("Checking description")
    dsc = src_description(desc, dur)
    if dsc and dsc[1] == "lyrics from description": return done(dsc)       # timestamped = reliable
    def asr():
        if os.environ.get("YT_ASR", "1") == "0": return None
        try: return src_tinyasr(url, status)
        except Exception as ex: status(f"AI skipped: {ex}"); time.sleep(1.5); return None
    if music:                       # songs: real speech timing beats estimated timing
        r = asr()
        if r: return done(r)
    if auto and not (music and dsc): return done(auto)
    if not music:
        r = asr()
        if r: return done(r)
    if dsc: return done(dsc)
    status("Searching lyrics.ovh")
    try: r = src_ovh(meta, dur)
    except Exception: r = None
    return done(r) if r else ((auto) if auto else (None, None))

def _save(cf, r):
    try:
        os.makedirs(os.path.dirname(cf), exist_ok=True); json.dump({"cues": r[0], "label": r[1]}, open(cf, "w"))
    except Exception: pass

def wrap_words(words, width):
    """words: [(plain, rendered)] -> list of lines, each a list of (plain, rendered)"""
    lines, cur, n = [], [], 0
    for w, st in words:
        if cur and n + 1 + dw(w) > width: lines.append(cur); cur, n = [], 0
        cur.append((w, st)); n += dw(w) + (1 if n else 0)
    if cur: lines.append(cur)
    return lines

def paint(line, width):
    """line: [(plain, rendered)] -> centred string"""
    plain = " ".join(w for w, _ in line)
    pad = " " * max(0, (width - dw(plain)) // 2)
    return pad + " ".join(r for _, r in line)

def off_file(): return SOCK + ".off"
def read_off():
    try: return float(open(off_file()).read())
    except (OSError, ValueError): return 0.0

def lyrics_main(url, extras=()):
    import bisect
    ex = list(extras); ai = False; q = file = None
    if "--ai" in ex:
        i = ex.index("--ai"); ai = ex[i + 1] if i + 1 < len(ex) and not ex[i + 1].startswith("--") else True
    if "--q" in ex: q = ex[ex.index("--q") + 1]
    if "--file" in ex: file = ex[ex.index("--file") + 1]
    sys.stdout.write("\033[2J\033[?25l")
    ORG, WHT, DIM, MUT = "\033[1;38;5;209m", "\033[1;97m", "\033[2;37m", "\033[38;5;240m"
    myid = playing_id()
    with Spinner("Looking for lyrics & captions", center=True) as sp:
        try: cues, label = fetch_lyrics(url, q=q, ai=ai, file=file, status=lambda m: setattr(sp, "label", m))
        except Exception as e_: cues, label = None, str(e_)
    if not cues:
        w, h = shutil.get_terminal_size()
        sys.stdout.write("\033[2J\033[H" + f"{MUT}{'─ ♪ lyrics '.ljust(w, '─')}\033[0m\n\n" +
            f"{DIM}  no lyrics or captions found for this video\n\n"
            f"  • AI lyrics button — transcribe the singing with Telegram's tinyasr\n"
            f"  • /lyrics <artist song> — search another title    • /lyrics file <path.lrc|srt|txt>\033[0m")
        sys.stdout.flush()
        seen, t0 = False, time.time()
        while True:
            alive = ipc("get_property", "time-pos") is not None
            seen = seen or alive
            if playing_id() != myid or (seen and not alive and not switching()) or (not seen and time.time() - t0 > 180): return
            time.sleep(1)
    t0 = time.time()
    while ipc("get_property", "time-pos") is None:           # wait for the player
        if time.time() - t0 > 180 or playing_id() != myid: return
        time.sleep(0.4)
    starts = [c["s"] for c in cues]
    for c in cues: c.setdefault("we", c["e"])
    text = lambda c: " ".join(x for _, x in c["w"]) if c["w"] else c["t"]
    last, gone, off, offt = None, 0, 0.0, 0
    while True:
        t = ipc("get_property", "time-pos")
        if time.time() - offt > 0.4:
            off, offt = read_off(), time.time()
            if playing_id() != myid: break
        if t is None:
            if not switching(): gone += 1
            if gone > 10: break
            time.sleep(0.3); continue
        gone = 0
        t -= off
        w, h = shutil.get_terminal_size()
        i = bisect.bisect_right(starts, t) - 1
        cur = cues[i] if i >= 0 and t < cues[i]["e"] + 0.5 and (t < cues[i]["we"] + 3 or not cues[i]["w"]) else None
        key = (w, h, i if cur else -1, int(t * 12) if cur and cur["w"] else None, off)
        if key == last: time.sleep(0.06); continue
        last = key
        hdr = "─ ♪ " + label + (f" · sync {off:+.1f}s" if off else "") + " "
        out = ["\033[H\033[J" + f"{MUT}{hdr.ljust(w, '─')}\033[0m"]
        base = i if cur else i + 1                       # index of the line "now / next up"
        def line(j, st):
            tx = clip(text(cues[j]), w - 2)
            return [paint([(tx, f"{st}{tx}\033[0m")], w)] if 0 <= j < len(cues) else [""]
        out.append("")
        out += line(base - 1, DIM)
        if cur:
            ws = []
            for k, (tw, x) in enumerate(cur["w"] or [(0, x) for x in cur["t"].split()]):
                te = cur["w"][k + 1][0] if cur["w"] and k + 1 < len(cur["w"]) else cur["we"]
                if not cur["w"] or t < tw: ws.append((x, f"{WHT}{x}\033[0m"))
                elif t >= te: ws.append((x, f"{ORG}{x}\033[0m"))
                else:
                    n = max(1, int(round(len(x) * (t - tw) / max(0.05, te - tw))))
                    ws.append((x, f"{ORG}{x[:n]}{WHT}{x[n:]}\033[0m"))
            out += [paint(ln, w) for ln in wrap_words(ws, w - 4)[:2]]
        else:
            out.append(paint([("♪", f"{DIM}♪\033[0m")], w))
        out += line(base + 1, DIM) if cur else line(base, DIM)
        if cur: out += line(base + 2, MUT)
        sys.stdout.write("\n".join(out)); sys.stdout.flush()
        time.sleep(0.06)

# ---- downloads: engine + popup menu ----------------------------------------
DLCFG = os.path.expanduser("~/.cache/yt/dl.json")
DL_DEFAULT = {"fmt": "mp4", "vq": "1080", "ab": "192", "thumb": True, "meta": True, "subs": False, "lyrics": True, "sponsor": False}
FMTS = ["mp4", "mp3", "m4a", "opus", "flac"]
VQS = ["best", "2160", "1440", "1080", "720", "480", "360"]
ABS = ["320", "256", "192", "128", "96"]
def dl_dir(): return os.path.expanduser(os.environ.get("YT_DIR", "~/Videos/yt"))
def load_dl():
    d = dict(DL_DEFAULT)
    try: d.update(json.load(open(DLCFG)))
    except Exception: pass
    return d
def save_dl(o):
    try: os.makedirs(os.path.dirname(DLCFG), exist_ok=True); json.dump(o, open(DLCFG, "w"))
    except Exception: pass

def dl_args(url, o, outdir):
    a = ["yt-dlp", "-4", "--no-playlist", "--newline", "--no-warnings", "-P", outdir, "-o", "%(title).80s [%(id)s].%(ext)s"]
    if o["fmt"] == "mp4":
        h = "" if o["vq"] == "best" else f"[height<={o['vq']}]"
        a += ["-f", f"bv*{h}[ext=mp4]+ba[ext=m4a]/bv*{h}+ba/b{h}/b", "--merge-output-format", "mp4"]
    else:
        a += ["-f", "bestaudio/best", "-x", "--audio-format", o["fmt"]]
        if o["fmt"] == "mp3": a += ["--audio-quality", f"{o['ab']}K"]
    if o["thumb"]: a += ["--embed-thumbnail", "--convert-thumbnails", "jpg"]
    if o["meta"]: a += ["--embed-metadata", "--embed-chapters"]
    if o["subs"]: a += ["--write-subs", "--write-auto-subs", "--sub-langs", "en.*,.*-orig,uz.*,tr.*,ru.*", "--convert-subs", "srt"]
    if o["sponsor"]: a += ["--sponsorblock-remove", "sponsor,selfpromo"]
    return a + [url]

def fmt_size(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB": return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024

def dl_run(url, o, cb):
    outdir = dl_dir(); os.makedirs(outdir, exist_ok=True); t0 = time.time()
    st = {"stage": "starting", "pct": 0.0, "speed": "", "eta": "", "title": "", "file": None, "err": None, "lyrics": None, "done": False}
    p = subprocess.Popen(dl_args(url, o, outdir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    last = ""
    for ln in p.stdout:
        ln = ln.rstrip(); last = ln or last
        m = re.match(r"\[download\] Destination: (.+)", ln)
        if m:
            st["title"] = re.sub(r" \[[\w-]{11}\](\.f\d+)?\.\w+$", "", os.path.basename(m.group(1)))
            st["stage"] = ("downloading video" if re.search(r"\.f\d+\.(mp4|webm|mkv)$", m.group(1)) or
                           (o["fmt"] == "mp4" and not re.search(r"\.f\d+\.", m.group(1))) else "downloading audio")
        m = re.match(r"\[download\]\s+([\d.]+)%.*?(?:at\s+(\S+))?(?:\s+ETA\s+(\S+))?", ln)
        if m: st["pct"] = float(m.group(1)); st["speed"] = m.group(2) or st["speed"]; st["eta"] = m.group(3) or ""
        for tag, lab in (("Merger", "merging video + audio"), ("ExtractAudio", f"converting to {o['fmt']}"),
                         ("ThumbnailsConvertor", "thumbnail"), ("EmbedThumbnail", "embedding cover"),
                         ("Metadata", "writing metadata"), ("EmbedSubtitle", "subtitles"), ("ModifyChapters", "sponsor cut")):
            if ln.startswith(f"[{tag}]"): st["stage"], st["pct"] = lab, 100.0
        cb(st)
    if p.wait() != 0: st["err"] = last or "yt-dlp failed"; st["done"] = True; cb(st); return st
    vid = vid_of(url); exts = {"mp4": ("mp4",), "mp3": ("mp3",), "m4a": ("m4a",), "opus": ("opus",), "flac": ("flac",)}[o["fmt"]]
    cands = [os.path.join(outdir, f) for f in os.listdir(outdir)
             if (not vid or f"[{vid}]" in f) and f.rsplit(".", 1)[-1] in exts and os.path.getmtime(os.path.join(outdir, f)) >= t0 - 5]
    if cands:
        st["file"] = max(cands, key=os.path.getmtime)
        if o["lyrics"]:
            st["stage"] = "fetching lyrics"; cb(st)
            try:
                cues, label = fetch_lyrics(url, status=lambda m_: (st.__setitem__("stage", m_), cb(st)))
                if cues:
                    base = st["file"].rsplit(".", 1)[0]
                    open(base + ".lrc", "w", encoding="utf-8").write(cues_to_lrc(cues, st["title"]))
                    st["lyrics"] = label
            except Exception: pass
    st["stage"], st["pct"], st["done"] = "done", 100.0, True; cb(st)
    return st

def dl_bar(pct, w):
    f = int(w * pct / 100)
    return "\033[38;5;209m" + "━" * f + "\033[38;5;240m" + "─" * (w - f) + "\033[0m"

def dl_main(url, preset):
    import termios, tty, select
    o = load_dl()
    if preset in ("mp4", "mp3"): o["fmt"] = preset
    fd = sys.stdin.fileno(); old = termios.tcgetattr(fd); tty.setcbreak(fd)
    sys.stdout.write("\033[2J\033[?25l\033[?1000h\033[?1006h"); sys.stdout.flush()
    OR, DM, R = "\033[38;5;209m", "\033[2m", "\033[0m"
    def keyread(timeout):
        if select.select([fd], [], [], timeout)[0]:
            b = os.read(fd, 64).decode(errors="ignore"); return b
        return ""
    try:
        if preset == "menu":
            sel, start = 0, False
            labels = ["Format", "Quality", "Embed cover art", "Embed metadata + chapters", "Subtitles (.srt)", "Lyrics (.lrc file)", "Skip sponsor segments"]
            keys = ["fmt", "q", "thumb", "meta", "subs", "lyrics", "sponsor"]
            while True:
                w, h = shutil.get_terminal_size(); cells = {}
                out = ["\033[H\033[J", f"\n  {OR}⬇  Download{R}  {DM}{vid_of(url) or url}  →  {dl_dir()}{R}\n\n"]
                for i, lab in enumerate(labels):
                    k = keys[i]; mark = f"{OR}▸{R}" if i == sel else " "
                    if k in ("fmt", "q"):
                        if k == "fmt": choices, cur_ = FMTS, o["fmt"]
                        elif o["fmt"] == "mp4": choices, cur_ = VQS, o["vq"]
                        elif o["fmt"] == "mp3": choices, cur_ = ABS, o["ab"]
                        else: choices, cur_ = [], ""
                        lab = lab if k == "fmt" else ("Quality (max height)" if o["fmt"] == "mp4" else "Bitrate (kbps)" if o["fmt"] == "mp3" else "Quality")
                        x = 4 + 28; cs = []
                        txt = ""
                        if not choices: txt = f"{DM}best available (lossless/native){R}"
                        for c_ in choices:
                            lbl = f" {c_} "; cs.append((x, x + len(lbl) - 1, c_)); x += len(lbl) + 1
                            txt += (f"\033[48;5;209;38;5;234;1m{lbl}{R} " if c_ == cur_ else f"\033[48;5;236m{lbl}{R} ")
                        cells[i] = cs
                    else:
                        txt = (f"{OR}[x]{R} on" if o[k] else f"{DM}[ ] off{R}")
                    out.append(f"  {mark} {lab:<26}{txt}\n")
                out.append(f"\n  {'▸' if sel == 7 else ' '} \033[48;5;209;38;5;234;1m  ⬇ Download  {R}   {'▸' if sel == 8 else ' '} \033[48;5;236m  Cancel  {R}\n")
                out.append(f"\n  {DM}↑↓ move · ←→ change · space toggle · enter download · esc cancel · mouse works too{R}")
                sys.stdout.write("".join(out)); sys.stdout.flush()
                b = keyread(0.5)
                while b:
                    m = re.match(r"\033\[<(\d+);(\d+);(\d+)([Mm])", b)
                    if m:
                        bt, x, y, ev = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4); b = b[m.end():]
                        if bt != 0 or ev != "M": continue
                        r_ = y - 4                                    # first option row is screen row 4
                        if 0 <= r_ < 7:
                            sel = r_
                            hit = next((v for x0, x1, v in cells.get(r_, []) if x0 <= x <= x1), None)
                            if keys[r_] == "fmt" and hit: o["fmt"] = hit
                            elif keys[r_] == "q" and hit: o["vq" if o["fmt"] == "mp4" else "ab"] = hit
                            elif keys[r_] not in ("fmt", "q"): o[keys[r_]] = not o[keys[r_]]
                        elif y == 4 + 7 + 1:
                            if x <= 24: start = True
                            else: return
                        if start: break
                        continue
                    if b.startswith("\033[A"): sel = (sel - 1) % 9; b = b[3:]
                    elif b.startswith("\033[B"): sel = (sel + 1) % 9; b = b[3:]
                    elif b.startswith(("\033[C", "\033[D")):
                        d_ = 1 if b[2] == "C" else -1; b = b[3:]
                        if sel == 0: o["fmt"] = FMTS[(FMTS.index(o["fmt"]) + d_) % len(FMTS)]
                        elif sel == 1 and o["fmt"] in ("mp4", "mp3"):
                            L_, kk = (VQS, "vq") if o["fmt"] == "mp4" else (ABS, "ab"); o[kk] = L_[(L_.index(o[kk]) + d_) % len(L_)]
                        elif 2 <= sel <= 6: o[keys[sel]] = not o[keys[sel]]
                    elif b[0] == " ":
                        b = b[1:]
                        if 2 <= sel <= 6: o[keys[sel]] = not o[keys[sel]]
                        elif sel == 0: o["fmt"] = FMTS[(FMTS.index(o["fmt"]) + 1) % len(FMTS)]
                    elif b[0] in "\r\n":
                        b = b[1:]
                        if sel == 8: return
                        start = True; break
                    elif b[0] in "q\x1b" and len(b) == 1: return
                    else: b = b[1:]
                if start: break
        save_dl(o)
        state = {}; ev = threading.Event()
        th = threading.Thread(target=lambda: (dl_run(url, o, lambda s_: state.update(s_)), ev.set()), daemon=True); th.start()
        t0 = time.time(); i = 0
        while True:
            w, h = shutil.get_terminal_size(); st = dict(state) if state else {"stage": "starting", "pct": 0, "title": "", "speed": "", "eta": ""}
            what = f"{o['fmt']}" + (f" ≤{o['vq']}p" if o["fmt"] == "mp4" and o["vq"] != "best" else f" {o['ab']}k" if o["fmt"] == "mp3" else "")
            out = ["\033[H\033[J", f"\n  {OR}⬇  Downloading {what}{R}\n\n", f"  \033[1m{(st.get('title') or '…')[:w - 6]}{R}\n\n"]
            if st.get("done"):
                if st.get("err"): out.append(f"  \033[31m✗ {st['err'][:w - 8]}{R}\n")
                else:
                    sz = fmt_size(os.path.getsize(st["file"])) if st.get("file") else ""
                    out.append(f"  \033[32m✓ saved\033[0m  {sz}\n  {DM}{st.get('file') or dl_dir()}{R}\n")
                    if st.get("lyrics"): out.append(f"  \033[32m♪\033[0m lyrics saved next to it ({st['lyrics']})\n")
                out.append(f"\n  {DM}[o] open folder   [p] play file   [enter] close{R}")
            else:
                i += 1
                out.append(f"  {OR}{SPIN[i % 6]}{R} {st['stage']}  {DM}{int(time.time() - t0)}s{R}\n")
                out.append("  " + dl_bar(st["pct"], max(10, w - 14)) + f" {st['pct']:5.1f}%\n")
                out.append(f"  {DM}{st.get('speed', '')}  {('ETA ' + st['eta']) if st.get('eta') else ''}{R}")
            sys.stdout.write("".join(out)); sys.stdout.flush()
            b = keyread(0.12)
            if st.get("done") and b:
                if b[0] == "o": subprocess.Popen(["xdg-open", dl_dir()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                elif b[0] == "p" and st.get("file"): subprocess.Popen(["mpv", st["file"]]); return
                elif b[0] in "\r\nq\x1b": return
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\033[?1000l\033[?1006l\033[?25h"); sys.stdout.flush()

def open_popup(video_pane, url, preset):
    cmd = f"{shlex.quote(PY)} {shlex.quote(SELF)} --dl {shlex.quote(url)} {preset}"
    pr = subprocess.Popen(["tmux", "-L", TMUX_NAME, "display-popup", "-E", "-w", "80%", "-h", "75%", "-b", "rounded",
                           "-T", " ⬇ Download ", cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.6)
    if pr.poll() not in (None, 0):          # no popup support / no client: fall back to a pane
        _tm("split-window", "-v", "-t", video_pane, "-l", "16", cmd)

# ---- controls bar (sits ABOVE the video, mouse + keyboard) ------------------
def _tm(*a): return subprocess.run(["tmux", "-L", TMUX_NAME, *a], capture_output=True, text=True).stdout

def find_subs_pane():
    for ln in _tm("list-panes", "-F", "#{pane_id}\t#{pane_start_command}").splitlines():
        if "--subs" in ln: return ln.split("\t")[0]

def open_lyrics_pane(video_pane, url, extra=()):
    p = find_subs_pane()
    if p: _tm("kill-pane", "-t", p)
    _tm("split-window", "-v", "-d", "-t", video_pane, "-l", os.environ.get("YT_LYR_ROWS", "10"),
        f"{shlex.quote(PY)} {shlex.quote(SELF)} --subs {shlex.quote(url)} " + " ".join(shlex.quote(x) for x in extra))

def toggle_lyrics(video_pane, url):
    p = find_subs_pane()
    if p: _tm("kill-pane", "-t", p)
    else: open_lyrics_pane(video_pane, url)

def nudge_sync(d):
    try: o = read_off()
    except Exception: o = 0.0
    open(off_file(), "w").write(str(0.0 if d is None else round(o + d, 2)))

def popup(video_pane, argline, title, w="70%", h="70%"):
    cmd = f"{shlex.quote(PY)} {shlex.quote(SELF)} {argline}"
    pr = subprocess.Popen(["tmux", "-L", TMUX_NAME, "display-popup", "-E", "-w", str(w), "-h", str(h), "-b", "rounded", "-T", title, cmd],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.6)
    if pr.poll() not in (None, 0): _tm("split-window", "-v", "-t", video_pane, "-l", "16", cmd)

# ---- every control, in one list: used by the keypad, the palette menu, key bindings and the mouse ----------------
ACTIONS = [  # (group, label, action, shortcut)
    ("Playback", "Play / pause", "pause", "click video · ⌥p"), ("Playback", "Back 10 s", "back10", "⌥←"), ("Playback", "Forward 10 s", "fwd10", "⌥→"),
    ("Playback", "Back 30 s", "back30", ""), ("Playback", "Forward 30 s", "fwd30", ""), ("Playback", "Stop", "stop", "⌥q"),
    ("Playback", "Loop this video on / off", "loop", ""), ("Playback", "Slower", "slow", ""), ("Playback", "Normal speed", "speed1", ""), ("Playback", "Faster", "fast", ""),
    ("Sound", "Volume up", "volup", "scroll up · ⌥↑"), ("Sound", "Volume down", "voldn", "scroll down · ⌥↓"), ("Sound", "Mute / unmute", "mute", "⌥m"),
    ("Sound", "Choose speakers…  (one or several at once)", "out_menu", "⌥o"), ("Sound", "Next speaker", "out_next", ""),
    *[("Quality", f"{r}p" + ("  (smallest)" if r == 144 else "  (default)" if r == 480 else "  (sharpest)" if r == 1080 else ""), f"res={r}", "") for r in RES_LIST],
    ("Quality", "Renderer: blocks  (works everywhere)", "vo=tct", ""), ("Quality", "Renderer: blocks, 256 colours", "vo=tct-256", ""),
    ("Quality", "Renderer: sixel  (sharp, experimental)", "vo=sixel", ""), ("Quality", "Renderer: kitty graphics  (experimental)", "vo=kitty", ""),
    ("Quality", "Video pane wider", "size+", ""), ("Quality", "Video pane narrower", "size-", ""), ("Quality", "Wide mode on / off", "wide", ""),
    ("Lyrics", "Show / hide lyrics", "lyrics", "⌥l"), ("Lyrics", "AI lyrics — transcribe the singing", "ai", ""),
    ("Lyrics", "Lyrics earlier  (−0.5 s)", "earlier", ""), ("Lyrics", "Lyrics later  (+0.5 s)", "later", ""), ("Lyrics", "Reset lyrics timing", "sync0", ""),
    ("Get", "Download MP4 video", "dl_mp4", ""), ("Get", "Download MP3 audio", "dl_mp3", ""), ("Get", "Download options…", "dl_menu", ""),
    ("Get", "Open downloads folder", "folder", ""), ("Get", "★ Save to favourites", "fav", ""),
]

def now_info():
    try: return json.load(open(sf(".now")))
    except Exception: return {}

def run_action(a, vp=None, url=None):
    """do one control action; returns a short feedback text"""
    n = now_info(); vp = vp or n.get("pane"); url = url or n.get("url")
    try: st = json.load(open(sf(".state")))
    except Exception: st = {}
    if a == "pause": ipc("cycle", "pause"); return "play / pause"
    if a in ("back30", "back10", "fwd10", "fwd30"):
        k = {"back30": -30, "back10": -10, "fwd10": 10, "fwd30": 30}[a]; ipc("seek", k, "relative"); return f"{'◀◀' if k < 0 else '▶▶'} {abs(k)} s"
    if a == "volup": ipc("add", "volume", 5); return "volume +5"
    if a == "voldn": ipc("add", "volume", -5); return "volume −5"
    if a.startswith("vol="): setp("volume", int(a[4:])); return f"volume {a[4:]}"
    if a == "mute": ipc("cycle", "mute"); return "mute toggled"
    if a == "slow": ipc("add", "speed", -0.25); return "slower"
    if a == "fast": ipc("add", "speed", 0.25); return "faster"
    if a == "speed1": setp("speed", 1.0); return "normal speed"
    if a == "loop": ipc("cycle-values", "loop-file", "inf", "no"); return "loop toggled"
    if a == "stop": do_stop(); return "stopped"
    if a == "wide":
        info = _tm("display-message", "-p", "-t", vp, "#{pane_width} #{window_width}").split()
        if len(info) == 2: _tm("resize-pane", "-t", vp, "-x", "58%" if int(info[0]) > 0.7 * int(info[1]) else "85%")
        return "video pane resized"
    if a == "size+": _tm("resize-pane", "-t", vp, "-L", "5"); return "video wider"
    if a == "size-": _tm("resize-pane", "-t", vp, "-R", "5"); return "video narrower"
    if a.startswith("res="): request_switch(res=int(a[4:])); return f"quality → {a[4:]}p  (keeps your place)"
    if a.startswith("vo="): request_switch(vo=a[3:]); return f"renderer → {a[3:]}"
    if a.startswith("menu:"):
        g = a[5:]; cnt = len([x for x in ACTIONS if g == "All" or x[0] == g]) + (6 if g == "All" else 5)
        popup(vp, f"--palette {g}", f" {'⋯ All controls' if g == 'All' else g} ", 64, min(28, cnt)); return ""
    if a == "out_menu": popup(vp, "--out", " 🔊 Speakers ", "62%", "60%"); return ""
    if a == "out_next": next_output(); return "next speaker"
    if a == "lyrics": toggle_lyrics(vp, url); return "lyrics toggled"
    if a == "ai": open_lyrics_pane(vp, url, ["--ai"]); return "AI lyrics: listening…"
    if a.startswith("lyricq:"): open_lyrics_pane(vp, url, ["--q", a[7:]]); return "searching lyrics…"
    if a == "earlier": nudge_sync(-0.5); return "lyrics earlier"
    if a == "later": nudge_sync(0.5); return "lyrics later"
    if a == "sync0": nudge_sync(None); return "lyrics timing reset"
    if a == "dl_mp4": open_popup(vp, url, "mp4"); return ""
    if a == "dl_mp3": open_popup(vp, url, "mp3"); return ""
    if a == "dl_menu": open_popup(vp, url, "menu"); return ""
    if a == "folder": subprocess.Popen(["xdg-open", dl_dir()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); return "opening folder"
    if a == "fav":
        f_ = [x for x in jload_state("favs.json") if x.get("id") != n.get("id")]
        jsave_state("favs.json", [{"id": n.get("id"), "title": n.get("title"), "url": url, "webpage_url": url}] + f_); return "★ saved to favourites"
    return ""

def jload_state(name):
    try: return json.load(open(os.path.join(STATE, name)))
    except Exception: return []
def jsave_state(name, obj):
    try: os.makedirs(STATE, exist_ok=True); json.dump(obj, open(os.path.join(STATE, name), "w"))
    except Exception: pass

def read_keys(fd, timeout):
    import select
    if select.select([fd], [], [], timeout)[0]: return os.read(fd, 256).decode(errors="ignore")
    return ""

def palette_main(group="All"):
    """searchable list of every control: type to filter, ↑↓ + enter, or click"""
    import termios, tty
    fd = sys.stdin.fileno(); old = termios.tcgetattr(fd); tty.setcbreak(fd)
    sys.stdout.write("\033[2J\033[?25l\033[?1000h\033[?1006h"); sys.stdout.flush()
    OR, DM, R = "\033[38;5;209m", "\033[2m", "\033[0m"
    filt, sel, top = "", 0, 0
    try: st = json.load(open(sf(".state")))
    except Exception: st = {}
    try:
        while True:
            w, h = shutil.get_terminal_size()
            items = [x for x in ACTIONS if group in ("All", x[0]) and filt.lower() in (x[0] + " " + x[1]).lower()]
            if not items and filt and group in ("All", "Lyrics"):
                items = [("Lyrics", f"Search lyrics for “{filt}”", f"lyricq:{filt}", "")]
            sel = max(0, min(sel, len(items) - 1)); vis = max(3, h - 4)
            top = min(top, sel); top = max(top, sel - vis + 1)
            out = ["\033[H\033[J", f" {OR}❯{R} {filt}{OR}▌{R}" + (f"  {DM}type to filter{R}" if not filt else "") + "\n", f" {DM}{'─' * (w - 2)}{R}\n"]
            rows, last_g = {}, None
            for i in range(top, min(len(items), top + vis)):
                g_, lab, act, sc = items[i]
                cur = (act == f"res={st.get('res')}") or (act == f"vo={st.get('vo')}")
                text = f" {'●' if cur else ' '} {lab}"; scs = sc
                line = padr(text, w - 2 - dw(scs) - 1) + (f" {scs}" if scs else "")
                out.append(f"\033[{3 + (i - top) + 1};1H" + (f"\033[48;2;255;176;0m\033[38;2;40;28;0m\033[1m {line}{R}" if i == sel else f" {line}"))
                rows[3 + (i - top) + 1] = i
            out.append(f"\033[{h};1H{DM} ↑↓ move · enter run · esc close · click works{R}")
            sys.stdout.write("".join(out)); sys.stdout.flush()
            b = read_keys(fd, 1.0)
            while b:
                m = re.match(r"\033\[<(\d+);(\d+);(\d+)([Mm])", b)
                if m:
                    bt, x, y, ev = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4); b = b[m.end():]
                    if bt == 64: sel -= 1
                    elif bt == 65: sel += 1
                    elif bt == 0 and ev == "M" and y in rows:
                        run_action(items[rows[y]][2]); return
                    continue
                if b.startswith("\033[A"): sel -= 1; b = b[3:]
                elif b.startswith("\033[B"): sel += 1; b = b[3:]
                elif b[0] in "\r\n":
                    if items: run_action(items[sel][2])
                    return
                elif b[0] == "\x1b" and len(b) == 1: return
                elif b[0] in "\x7f\b": filt = filt[:-1]; sel = 0; b = b[1:]
                elif b[0] == "\x15": filt = ""; sel = 0; b = b[1:]
                elif b[0].isprintable(): filt += b[0]; sel = 0; b = b[1:]
                else: b = b[1:]
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\033[?1000l\033[?1006l\033[?25h"); sys.stdout.flush()

TIPS = ["click the video to play / pause", "scroll over the video to change volume", "click the bar to jump anywhere",
        "QUALITY · SPEAKERS · LYRICS · GET open their own menus", "⋯ MORE lists every control — type to search", "⌥/ opens all controls from anywhere",
        "click the quality or speaker name on the screen to change it"]

def controls_main(video_pane, url):
    import termios, tty, select
    fd = sys.stdin.fileno(); old = termios.tcgetattr(fd); tty.setcbreak(fd)
    sys.stdout.write("\033[2J\033[?25l\033[?1000h\033[?1006h"); sys.stdout.flush()
    R = "\033[0m"
    LBG, LFG, LDIM = "\033[48;2;199;240;216m", "\033[38;2;67;82;61m", "\033[38;2;140;178;156m"      # Nokia 3310 LCD
    def key_colors(on): return ((255, 214, 120), (255, 176, 0), (150, 96, 0)) if on else ((104, 120, 144), (66, 79, 102), (32, 38, 50))
    def fg(c_): return f"\033[38;2;{c_[0]};{c_[1]};{c_[2]}m"
    def bg(c_): return f"\033[48;2;{c_[0]};{c_[1]};{c_[2]}m"
    KEYS = [("◀◀ 10", "back10"), ("PAUSE", "pause"), ("10 ▶▶", "fwd10"), ("■ STOP", "stop"), ("− VOL", "voldn"), ("VOL +", "volup"), ("MUTE", "mute"),
            ("QUALITY", "menu:Quality"), ("SPEAKERS", "out_menu"), ("LYRICS ▾", "menu:Lyrics"), ("⬇ GET ▾", "menu:Get"), ("⋯ MORE", "menu:All")]
    DROP = ["menu:Get", "menu:Lyrics", "out_menu", "menu:Quality", "mute", "stop"]               # first to disappear on narrow panes
    pressed, spans, lspans = {}, [], []
    connected, gone, t0, tick, buf = False, 0, time.time(), 0, ""
    st, stt, outl, outt, off, offt = {}, 0, "DEFAULT", 0, 0.0, 0
    toast, toast_until = "", 0
    myid = playing_id()
    def act(a):
        nonlocal toast, toast_until
        pressed[a] = time.time() + 0.18
        try: msg = run_action(a, video_pane, url)
        except Exception as ex: msg = f"✗ {ex}"
        if msg: toast, toast_until = msg, time.time() + 2.2
    keymap = {" ": "pause", "m": "mute", "q": "stop", "l": "lyrics", "\033[D": "back10", "\033[C": "fwd10", "\033[A": "volup", "\033[B": "voldn"}
    try:
        while True:
            w, h = shutil.get_terminal_size()
            P = ipc_props("time-pos", "duration", "pause", "volume", "mute", "speed", "loop-file", "media-title")
            t = P["time-pos"]
            if playing_id() != myid: break                         # a new video / stop / end: this bar's job is done
            if t is None:
                if switching(): gone = 0
                elif connected:
                    gone += 1
                    if gone > 12: break
                elif time.time() - t0 > 180: break
            else: connected, gone = True, 0
            tick += 1; now = time.time()
            if now - stt > 1:
                try: st = json.load(open(sf(".state")))
                except Exception: pass
                stt = now
            if now - outt > 2: outl, outt = out_label(), now
            if now - offt > 0.5: off, offt = read_off(), now
            d = P["duration"] or 0
            paused = P["pause"]; vol = int(P["volume"] or 0)
            muted = P["mute"]; spd = P["speed"] or 1
            loop = P["loop-file"] not in (None, False, "no"); title = P["media-title"] or ""
            iw = w - 2
            out = []
            def lcd(row, txt_plain, rendered=None):
                pad = max(0, iw - dw(txt_plain))
                out.append(f"\033[{row};1H\033[2K\033[{row};2H{LBG}{LFG}{rendered or txt_plain}{' ' * pad}{R}")
            lspans = []
            if t is None:
                lcd(1, f" {SPIN[tick % 6]} {'switching…' if switching() else 'waiting for video…'}"); lcd(2, ""); lcd(3, "")
            else:
                tm = f"{mmss(t)}/{mmss(d) if d else 'live'} "
                left1 = f" {'❚❚' if paused else '▶ '} {clip(title, max(5, iw - len(tm) - 5))}"
                lcd(1, left1 + " " * max(1, iw - len(tm) - dw(left1)) + tm)
                bw = iw - 2; f = int(bw * t / d) if d else 0
                out.append(f"\033[2;1H\033[2K\033[2;2H{LBG} {LFG}{'█' * f}{LDIM}{'░' * (bw - f)} {R}")
                # row 3: clickable parts  [◂ speaker ▸] [480p·tct] [VOL ▮▮▮▮▯▯] [1x] [⟲]
                parts = [(f" ◂ {outl[:18]} ▸ ", "out_menu"), (f"{st.get('res', '?')}p·{st.get('vo', 'tct')}", "menu:Quality"),
                         (f"{'MUTE ' if muted else 'VOL '}" + "▮" * (vol // 10) + "▯" * (10 - vol // 10) + f" {vol}", "vol"),
                         (f"{spd:g}x", "speed1"), ("⟲" if loop else "", "loop")]
                total = sum(dw(p_[0]) for p_ in parts); gaps = max(1, (iw - total) // 4); x = 2; line = ""
                for i_, (txt, a_) in enumerate(parts):
                    seg = txt + (" " * gaps if i_ < len(parts) - 1 else "")
                    if txt: lspans.append((x, x + dw(txt) - 1, a_, x + (5 if a_ == "vol" else 0)))
                    line += seg; x += dw(seg)
                lcd(3, line)
            # keypad: as many big keys as fit, the rest live under MORE
            keys = list(KEYS)
            while len(keys) > 4 and (iw - (len(keys) - 1)) // len(keys) < 8:
                dropped = next((d_ for d_ in DROP if any(k[1] == d_ for k in keys)), None)
                if not dropped: break
                keys = [k for k in keys if k[1] != dropped]
            n = len(keys); kw = max(8, min(17, (iw - (n - 1)) // n)); spans = []; x = 2
            for label, a_ in keys:
                if a_ == "pause": label = "▶ PLAY" if paused else "❚❚ PAUSE"
                if a_ == "mute": label = "MUTED" if muted else "MUTE"
                on = (a_ == "mute" and muted) or (a_ == "pause" and paused) or pressed.get(a_, 0) > now
                hi, body, lo = key_colors(on)
                lc = "\033[38;2;40;28;0m" if on else "\033[38;2;245;248;252m"
                lab = clip(label, kw - 1).center(kw)
                for r_, txt in enumerate((f"{fg(hi)}{'▄' * kw}", f"{bg(body)}{lc}\033[1m{lab}", f"{fg(lo)}{'▀' * kw}")):
                    if x == 2: out.append(f"\033[{4 + r_};1H\033[2K")
                    out.append(f"\033[{4 + r_};{x}H{txt}{R}")
                spans.append((x, x + kw - 1, a_)); x += kw + 1
            hint = toast if now < toast_until else TIPS[int(now // 7) % len(TIPS)]
            out.append(f"\033[7;1H\033[2K\033[7;2H" + (f"\033[38;5;209m✓ {hint}{R}" if now < toast_until else f"\033[38;5;240m· {hint}{R}"))
            sys.stdout.write("".join(out)); sys.stdout.flush()
            # input
            if select.select([fd], [], [], 0.2)[0]: buf += os.read(fd, 256).decode(errors="ignore")
            while buf:
                m = re.match(r"\033\[<(\d+);(\d+);(\d+)([Mm])", buf)
                if m:
                    b, mx, my, ev = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4); buf = buf[m.end():]
                    if b == 64 and ev == "M": act("volup")
                    elif b == 65 and ev == "M": act("voldn")
                    elif b == 0 and ev == "M":
                        if my == 2 and d: ipc("seek", max(0, min(1, (mx - 3) / max(1, iw - 2))) * d, "absolute")
                        elif my == 3:
                            for x0, x1, a_, bx in lspans:
                                if x0 <= mx <= x1:
                                    if a_ == "vol":
                                        v = max(0, min(100, (mx - bx + 1) * 10)); act(f"vol={v}")
                                    else: act(a_)
                                    break
                        elif 4 <= my <= 6:
                            for x0, x1, a_ in spans:
                                if x0 <= mx <= x1: act(a_); break
                    continue
                if buf[0] == "\033":
                    k = next((k for k in keymap if buf.startswith(k) and len(k) > 1), None)
                    if k: act(keymap[k]); buf = buf[len(k):]; continue
                    if len(buf) < 3 and buf.startswith("\033["): break
                    buf = buf[1:]; continue
                if buf[0] in keymap: act(keymap[buf[0]])
                elif buf[0] in "/?": act("menu:All")
                buf = buf[1:]
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\033[?1000l\033[?1006l\033[?25h"); sys.stdout.flush()
        p = find_subs_pane()
        if p: _tm("kill-pane", "-t", p)

if len(sys.argv) > 1 and sys.argv[1] in ("--status", "--ctl", "--pane", "--subs", "--controls", "--dl", "--out", "--combine", "--screen", "--palette", "--version", "-V", "--help", "-h"):
    if sys.argv[1] == "--status": print(status_line())
    elif sys.argv[1] == "--ctl": ctl(sys.argv[2])
    elif sys.argv[1] == "--subs": lyrics_main(sys.argv[2], sys.argv[3:])
    elif sys.argv[1] == "--controls": controls_main(sys.argv[2], sys.argv[3])
    elif sys.argv[1] in ("--version", "-V"): print(f"orqoyoutube {VERSION}")
    elif sys.argv[1] in ("--help", "-h"): print(USAGE)
    elif sys.argv[1] == "--screen": screen_main()
    elif sys.argv[1] == "--palette": palette_main(sys.argv[2] if len(sys.argv) > 2 else "All")
    elif sys.argv[1] == "--out": out_main()
    elif sys.argv[1] == "--combine": combine_main(sys.argv[2])
    elif sys.argv[1] == "--dl": dl_main(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "menu")
    sys.exit(0)

# ---- bootstrap deps via nix if needed -------------------------------------
NEED = ("yt-dlp", "mpv", "tmux", "ffmpeg")
if any(shutil.which(x) is None for x in NEED):
    if shutil.which("nix") and not os.environ.get("YT_NIX"):
        os.environ["YT_NIX"] = "1"
        os.execvp("nix", ["nix", "shell", "nixpkgs#yt-dlp", "nixpkgs#mpv", "nixpkgs#ffmpeg", "nixpkgs#tmux",
                          "--command", sys.executable, *sys.argv])
    miss = [x for x in NEED if shutil.which(x) is None]
    sys.exit(f"oy needs {', '.join(miss)} in PATH (install them, or install nix). PATH={os.environ.get('PATH', '')[:200]}")

os.makedirs(STATE, exist_ok=True)
try:
    import readline
    hist = os.path.join(STATE, "history")
    try: readline.read_history_file(hist)
    except OSError: pass
    readline.set_history_length(500)
    import atexit; atexit.register(readline.write_history_file, hist)
except ImportError:
    readline = None

TTY = sys.stdout.isatty()
def c(code, s): return f"\033[{code}m{s}\033[0m" if TTY else s
dim = lambda s: c("2", s); bold = lambda s: c("1", s)
red = lambda s: c("31", s); green = lambda s: c("32", s)
cyan = lambda s: c("36", s); orange = lambda s: c("38;5;209", s)

MODEL = os.environ.get("YT_MODEL", "claude-sonnet-5-5")
results, current, queue = [], None, []
right = None
TM = ["tmux", "-L", TMUX_NAME]
def tmux(*a, **k): return subprocess.run([*TM, *a], capture_output=True, text=True, **k)
def pane_ids(): return tmux("list-panes", "-F", "#{pane_id}").stdout.split()

# ---- small persistent stores (recent / favourites) --------------------------------------------------------
def jload(name, default):
    try: return json.load(open(os.path.join(STATE, name)))
    except Exception: return default
def jsave(name, obj):
    try: json.dump(obj, open(os.path.join(STATE, name), "w"))
    except Exception: pass
def slim(e):
    return {k: e.get(k) for k in ("id", "title", "channel", "uploader", "duration", "view_count", "url", "webpage_url", "live_status")}
def remember(e):
    rec = [x for x in jload("recent.json", []) if x.get("id") != e.get("id")]
    jsave("recent.json", ([slim(e)] + rec)[:60])

# ---- helpers ---------------------------------------------------------------
def fmt_dur(s):
    if not s: return "live"
    s = int(s); h, r = divmod(s, 3600); m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

def fmt_num(n):
    if n is None: return None
    for u, d in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= d: return f"{n/d:.1f}{u}"
    return str(n)

def ytdlp_json(args, label=None):
    with Spinner(label):
        p = subprocess.run(["yt-dlp", "-4", "-J", "--no-warnings", *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(friendly_err(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "yt-dlp failed"))
    return json.loads(p.stdout)

def to_url(entry):
    return entry.get("webpage_url") or entry.get("url") or f"https://youtu.be/{entry['id']}"

def resolve(arg):
    """arg may be a result number, a URL, or empty (= current video)."""
    arg = arg.strip()
    if not arg:
        if current: return current
        raise ValueError("no video selected — search first, or give a number / URL")
    if arg.isdigit():
        i = int(arg) - 1
        if 0 <= i < len(results): return results[i]
        raise ValueError(f"no result #{arg} (the list has {len(results)})")
    if re.match(r"https?://", arg) or re.fullmatch(r"[\w-]{11}", arg):
        u = arg if arg.startswith("http") else f"https://youtu.be/{arg}"
        return {"url": u, "title": arg, "id": vid_of(u)}
    raise ValueError("expected a result number or a YouTube URL")

def show_results(items, header, tips=True):
    W = shutil.get_terminal_size().columns
    print(dim(f"  {header}\n"))
    for i, e in enumerate(items, 1):
        live = e.get("live_status") == "is_live" or (not e.get("duration") and e.get("live_status") != "was_live")
        dur = red("● LIVE") if live else cyan(fmt_dur(e.get("duration")))
        views = fmt_num(e.get("view_count"))
        meta = [x for x in (e.get("channel") or e.get("uploader"),) if x]
        print(f"  {orange(str(i).rjust(2))}  {bold(clip(e.get('title') or '?', W - 8))}")
        print(f"      {dim(clip(' · '.join(meta), max(10, W - 30)))}  {dur}" + (dim(f"  {views} views") if views else ""))
    if tips and items: print(dim("\n  3 play · a3 audio · d3 download · i3 info · q3 queue · g3 get-menu · /help"))

# ---- notifications that don't wreck the half-typed line ----------------------------------------------------
PROMPT_PLAIN = "❯ "
def notify(msg):
    try: buf = readline.get_line_buffer() if readline else ""
    except Exception: buf = ""
    sys.stdout.write("\r\033[2K" + msg + "\n" + "\033[38;5;209m" + PROMPT_PLAIN + "\033[0m" + buf); sys.stdout.flush()

# ---- commands --------------------------------------------------------------
def do_search(q, n=10):
    global results
    d = ytdlp_json([f"ytsearch{n}:{q}", "--flat-playlist"], f"Searching YouTube for “{q}”")
    results = d.get("entries", [])
    if not results: print(dim("  no results — try other words")); return
    show_results(results, f"{len(results)} results for “{q}”")

def do_list(url):
    global results
    d = ytdlp_json([url, "--flat-playlist", "--playlist-end", "40"], "Loading list")
    results = d.get("entries", [])
    show_results(results, d.get("title", "list"))

def ensure_screen():
    """the right pane exists for the whole session (splash when idle)"""
    global right
    if right and right in pane_ids(): return
    r = tmux("split-window", "-h", "-d", "-l", os.environ.get("YT_PANE", "58%"), "-P", "-F", "#{pane_id}",
             f"{shlex.quote(PY)} {shlex.quote(SELF)} --screen")
    right = r.stdout.strip() or None

def stop_ui(wait=True):
    for ln in tmux("list-panes", "-F", "#{pane_id}\t#{pane_start_command}").stdout.splitlines():
        if "--subs" in ln or "--controls" in ln: tmux("kill-pane", "-t", ln.split("\t")[0])
    if playing_id():
        do_stop()
        if wait:
            for _ in range(40):
                if not playing_id(): break
                time.sleep(0.1)
    rm(sf(".ended"))

def do_play(arg, audio=False):
    global current
    e = arg if isinstance(arg, dict) else resolve(arg); current = e; url = to_url(e)
    stop_ui(); ensure_screen()
    if not right: raise RuntimeError("could not create the player pane (is tmux running?)")
    seq = str(int(time.time() * 1000))
    tmp = sf(".play.tmp"); json.dump({"url": url, "audio": audio, "id": seq}, open(tmp, "w")); os.replace(tmp, sf(".play"))
    for _ in range(60):                                         # wait until the screen has taken the request
        if playing_id() == seq: break
        time.sleep(0.1)
    json.dump({"pane": right, "url": url, "title": e.get("title"), "id": e.get("id")}, open(sf(".now"), "w"))
    tmux("split-window", "-v", "-b", "-d", "-t", right, "-l", "7",
         f"{shlex.quote(PY)} {shlex.quote(SELF)} --controls {right} {shlex.quote(url)}")
    if os.environ.get("YT_SUBS", "1") != "0":
        tmux("split-window", "-v", "-d", "-t", right, "-l", os.environ.get("YT_LYR_ROWS", "10"),
             f"{shlex.quote(PY)} {shlex.quote(SELF)} --subs {shlex.quote(url)}")
    if not e.get("title") or e.get("title") == e.get("id") or str(e.get("title")).startswith("http"):
        for _ in range(25):                                     # plain URL: learn the real title from the player
            tt = ipc("get_property", "media-title")
            if tt and not str(tt).startswith("http"): e["title"] = tt; break
            time.sleep(0.4)
    remember(e)
    print(orange("  ▶ ") + bold(clip(e.get("title") or url, shutil.get_terminal_size().columns - 6)) +
          (dim("  (audio)") if audio else "") + (dim(f"  · {len(queue)} queued") if queue else ""))

def play_next():
    if not queue: return False
    do_play(queue.pop(0)); return True

def watcher():
    """background: auto-advance the queue, surface playback errors"""
    while True:
        time.sleep(0.8)
        try:
            if os.path.exists(sf(".failed")):
                msg = open(sf(".failed")).read(); rm(sf(".failed"))
                notify(red("  ✗ cannot play: ") + msg)
            if os.path.exists(sf(".ended")):
                rm(sf(".ended"))
                if queue:
                    sys.stdout.write("\r\033[2K" + dim("  ▣ finished — next in queue") + "\n"); play_next()
                    notify("")
                else: notify(dim("  ▣ finished"))
        except Exception as ex:
            notify(red(f"  ✗ {ex}"))

def do_dl(arg, audio=False):
    parts = arg.split()
    tgt = parts[0] if parts and (parts[0].isdigit() or parts[0].startswith("http")) else ""
    rest = parts[1:] if tgt else parts
    e = resolve(tgt); o = load_dl()
    o["fmt"] = "mp3" if audio else ("mp4" if o["fmt"] in ("mp3", "m4a", "opus", "flac") else o["fmt"])
    for r_ in rest:
        r_ = r_.lower().rstrip("kp")
        if r_ in FMTS: o["fmt"] = r_
        elif r_ in VQS and not audio: o["vq"] = r_
        elif r_ in ABS and audio: o["ab"] = r_
    def cb(st):
        sys.stdout.write("\r\033[2K  " + orange("⬇ ") + f"{st['stage']}  {st['pct']:5.1f}%  {dim(st.get('speed', '') + ' ' + st.get('eta', ''))}")
        sys.stdout.flush()
    st = dl_run(to_url(e), o, cb); print("\r\033[2K", end="")
    if st["err"]: print(red(f"  ✗ {friendly_err(st['err'])}"))
    else:
        print(green("  ✓ saved ") + dim(st["file"] or dl_dir()))
        if st["lyrics"]: print(green("  ♪ ") + dim(f"lyrics saved ({st['lyrics']})"))

def do_info(arg):
    global current
    e = resolve(arg)
    d = ytdlp_json([to_url(e), "--no-playlist"], "Reading video info"); current = d
    print(bold(f"  {d['title']}"))
    print(dim(f"  {d.get('channel')} · {fmt_dur(d.get('duration'))} · {fmt_num(d.get('view_count')) or '?'} views · "
              f"{fmt_num(d.get('like_count')) or '?'} likes · {d.get('upload_date','')}"))
    desc = (d.get("description") or "").strip()
    for line in textwrap.wrap(desc[:600], max(40, shutil.get_terminal_size().columns - 6)): print("  " + line)
    if d.get("chapters"):
        print(dim("  chapters:"))
        for ch in d["chapters"][:15]: print(dim(f"   {fmt_dur(ch['start_time']):>7}  {ch['title']}"))

def get_transcript(e):
    tmp = os.path.expanduser(f"~/.cache/yt-subs-{os.getpid()}"); os.makedirs(tmp, exist_ok=True)
    subprocess.run(["yt-dlp", "-4", "--skip-download", "--write-auto-subs", "--write-subs",
                    "--sub-langs", "en.*,en", "--sub-format", "vtt", "--no-warnings", "-q",
                    "-o", f"{tmp}/s", to_url(e)], capture_output=True)
    files = [f for f in os.listdir(tmp) if f.endswith(".vtt")]
    if not files: raise RuntimeError("no English captions for this video")
    out, last = [], ""
    for line in open(os.path.join(tmp, files[0]), encoding="utf-8"):
        line = re.sub(r"<[^>]+>", "", line).strip()
        if not line or "-->" in line or line.startswith(("WEBVTT", "Kind:", "Language:")): continue
        if line != last: out.append(line); last = line
    shutil.rmtree(tmp, ignore_errors=True)
    return " ".join(out)

def claude(prompt, system):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key: raise RuntimeError("set ANTHROPIC_API_KEY to use AI commands")
    req = urllib.request.Request("https://api.anthropic.com/v1/messages",
        data=json.dumps({"model": MODEL, "max_tokens": 1500, "system": system,
                         "messages": [{"role": "user", "content": prompt}]}).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)["content"][0]["text"]

def do_sum(arg, question=None):
    e = resolve(arg)
    with Spinner("Fetching transcript"): tr = get_transcript(e)[:120_000]
    with Spinner("Thinking"):
        if question: ans = claude(f"Transcript:\n{tr}\n\nQuestion: {question}", "Answer using only the video transcript. Be concise.")
        else: ans = claude(f"Transcript:\n{tr}", "Summarize this YouTube video: a 2-sentence TL;DR then 5 bullet key points.")
    print("\n".join("  " + l for l in ans.splitlines()))

def sect(t): return "\n  " + orange(t)
def row(k, v): return f"    {bold(padr(k, 34))}{dim(v)}"
def help_text():
    return "\n".join([
        sect("Find & play"),
        row("<words>", "search YouTube"), row("3", "play result 3 (video + lyrics)"),
        row("a3  d3  i3  q3  g3", "audio · download · info · queue · download menu"),
        row("<url>", "play a link"), row("/channel @x  /playlist <url>", "list videos"), row("/history  /favs  /fav", "recent · favourites · save current"),
        sect("Player  (also the Nokia keypad on the right, and ⌥p ⌥←→ ⌥↑↓ ⌥q)"),
        row("/pause  /stop  /next  p  n", "transport"), row("/seek +10 | 1:30   /vol 60 | +5", "seek · volume"),
        row("/quality 720   /render sixel", "stream quality · renderer (live, keeps position)"),
        row("/out  /out all  /out 1 2", "audio outputs, one or several at once"), row("/size 70   /wide", "right-hand pane width"),
        sect("Lyrics"),
        row("/lyrics", "toggle karaoke pane"), row("/lyrics ai [lang]", "transcribe the singing (Telegram tinyasr)"),
        row("/lyrics <artist song>", "search another title"), row("/lyrics file x.lrc", "load a lyrics file"), row("/sync +0.5", "shift timing"),
        sect("Download"),
        row("/dl 3 720   /mp3 3 320", "quick mp4 / mp3"), row("/get [n]", "full options popup"),
        sect("Queue"),
        row("/queue 1 4 7 | all | clear", "build the queue (plays on, automatically)"), row("/shuffle  /next", ""),
        sect("Other"),
        row("/sum  /ask <q>", "AI summary / questions (needs ANTHROPIC_API_KEY)"), row("/doctor  /clear  /exit", ""), ""])

COMMANDS = ["play", "audio", "pause", "stop", "next", "seek", "vol", "mute", "quality", "render", "out", "size", "wide", "lyrics", "sync",
            "dl", "mp3", "get", "info", "sum", "ask", "search", "more", "channel", "playlist", "queue", "shuffle", "history", "fav",
            "favs", "unfav", "open", "doctor", "clear", "help", "exit", "quit", "version"]

def handle(line):
    global current, queue, results
    line = line.strip()
    if not line: return
    if re.fullmatch(r"\d+", line): return do_play(line)
    if re.match(r"https?://", line): return do_play(line)
    m = re.fullmatch(r"([adigq])\s*(\d+)", line)
    if m:
        k, n = m.groups()
        if k == "a": return do_play(n, audio=True)
        if k == "d": return do_dl(n)
        if k == "i": return do_info(n)
        if k == "q":
            queue.append(resolve(n)); return print(dim(f"  + queued “{clip(queue[-1].get('title') or '', 50)}” — {len(queue)} in queue"))
        if k == "g": return handle(f"/get {n}")
    if line in ("n", "p"): return handle("/next" if line == "n" else "/pause")
    if not line.startswith("/"): return do_search(line)
    cmd, _, arg = line[1:].partition(" ")
    arg = arg.strip()
    if cmd in ("exit", "quit"): raise EOFError
    elif cmd in ("help", "h", "?"): print(help_text())
    elif cmd == "version": print(f"  orqoyoutube {VERSION}")
    elif cmd == "doctor": doctor()
    elif cmd == "clear": os.system("clear")
    elif cmd in ("pause", "resume"): ctl("pause")
    elif cmd == "stop": stop_ui(); print(dim("  ■ stopped"))
    elif cmd == "next":
        if not play_next(): stop_ui(); print(dim("  queue is empty"))
    elif cmd in ("seek", "s"):
        if not arg: raise ValueError("usage: /seek +10 | -10 | 1:30")
        if ":" in arg: t = [int(x) for x in arg.split(":")]; sec = sum(v * 60**i for i, v in enumerate(reversed(t))); ipc("seek", sec, "absolute")
        else: ipc("seek", int(arg), "relative" if arg[0] in "+-" else "absolute")
    elif cmd in ("vol", "v"):
        if not arg: raise ValueError("usage: /vol 50 | +10 | -10")
        (ipc("add", "volume", int(arg)) if arg[0] in "+-" else setp("volume", int(arg)))
    elif cmd == "mute": ctl("mute")
    elif cmd in ("quality", "res"):
        if not arg: raise ValueError("usage: /quality " + "|".join(str(x) for x in RES_LIST))
        request_switch(res=int(arg.rstrip("p")))
    elif cmd == "render":
        if arg not in VO_MODES: raise ValueError("usage: /render " + "|".join(VO_MODES))
        request_switch(vo=arg)
    elif cmd in ("out", "output"):
        if not arg: popup(right, "--out", " 🔊 Output ", "62%", "60%")
        elif arg == "all": apply_outputs([n for n, _ in list_outputs()])
        elif arg in ("default", "auto"): apply_outputs([])
        else:
            outs = list_outputs(); names = []
            for a_ in arg.replace(",", " ").split():
                hit = [n for i, (n, d_) in enumerate(outs, 1) if a_ == str(i) or a_.lower() in d_.lower()]
                if not hit: raise ValueError(f"no output matches {a_!r} (try /out to see them)")
                names.append(hit[0])
            apply_outputs(names)
    elif cmd == "get":
        e = resolve(arg) if arg else current
        if not e: raise ValueError("nothing selected")
        ensure_screen(); popup(right, f"--dl {shlex.quote(to_url(e))} menu", " ⬇ Download ", "80%", "75%")
    elif cmd == "sync":
        if not arg: raise ValueError("usage: /sync +0.5 | -1 | 0")
        nudge_sync(None if arg == "0" else float(arg))
    elif cmd in ("lyrics", "subs", "cc"):
        if not (right and current and playing_id()): raise ValueError("play something first")
        u = to_url(current); w_ = arg.split(None, 1)
        if not arg: toggle_lyrics(right, u)
        elif w_[0] == "ai": open_lyrics_pane(right, u, ["--ai"] + w_[1:2])
        elif w_[0] == "file" and len(w_) > 1: open_lyrics_pane(right, u, ["--file", w_[1]])
        elif w_[0] == "off":
            p_ = find_subs_pane()
            if p_: tmux("kill-pane", "-t", p_)
        else: open_lyrics_pane(right, u, ["--q", arg])
    elif cmd == "wide": tmux("resize-pane", "-t", right, "-x", "85%")
    elif cmd == "size":
        if right: tmux("resize-pane", "-t", right, "-x", arg if arg.endswith("%") else arg + "%")
    elif cmd == "play": do_play(arg)
    elif cmd == "audio": do_play(arg, audio=True)
    elif cmd == "dl": do_dl(arg)
    elif cmd == "mp3": do_dl(arg, audio=True)
    elif cmd == "info": do_info(arg)
    elif cmd == "sum": do_sum(arg)
    elif cmd == "ask":
        if not arg: raise ValueError("usage: /ask <question>")
        do_sum("", question=arg)
    elif cmd == "search": do_search(arg)
    elif cmd == "more":
        if not arg: raise ValueError("usage: /more <query>")
        do_search(arg, 25)
    elif cmd in ("channel", "playlist"):
        if not arg: raise ValueError(f"usage: /{cmd} <url{' or @handle' if cmd == 'channel' else ''}>")
        u = arg if arg.startswith("http") else f"https://www.youtube.com/{arg}"
        if cmd == "channel" and not u.rstrip("/").endswith("/videos"): u = u.rstrip("/") + "/videos"
        do_list(u)
    elif cmd == "queue":
        if not arg:
            if not queue: return print(dim("  queue is empty — q3 adds result 3, /queue all adds the list"))
            for i, e in enumerate(queue, 1): print(f"  {orange(str(i).rjust(2))}  {clip(e.get('title') or '?', 70)}")
            return
        if arg == "clear": queue.clear(); return print(dim("  queue cleared"))
        if arg == "all": queue += list(results)
        else: queue += [resolve(x) for x in arg.split()]
        print(dim(f"  {len(queue)} in queue — plays on automatically when the video ends"))
        if not playing_id() and queue: play_next()
    elif cmd == "shuffle":
        import random; random.shuffle(queue); print(dim(f"  shuffled {len(queue)} queued"))
    elif cmd == "history":
        results = jload("recent.json", [])
        if not results: return print(dim("  nothing played yet"))
        show_results(results, "recently played")
    elif cmd == "fav":
        if not current: raise ValueError("nothing to save — play or select something first")
        f_ = [x for x in jload("favs.json", []) if x.get("id") != current.get("id")]
        jsave("favs.json", [slim(current)] + f_); print(green("  ★ saved ") + dim(clip(current.get("title") or "", 60)))
    elif cmd == "favs":
        results = jload("favs.json", [])
        if not results: return print(dim("  no favourites yet — /fav saves the current video"))
        show_results(results, "★ favourites")
    elif cmd == "unfav":
        f_ = jload("favs.json", []); i = int(arg) - 1
        if not 0 <= i < len(f_): raise ValueError("usage: /unfav <number in /favs>")
        f_.pop(i); jsave("favs.json", f_); print(dim("  removed"))
    elif cmd == "open":
        e = resolve(arg); subprocess.Popen(["xdg-open", to_url(e)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif cmd == "run":
        if queue: play_next()
    else:
        import difflib
        sug = difflib.get_close_matches(cmd, COMMANDS, 2, 0.6)
        raise ValueError(f"unknown command /{cmd}" + (f" — did you mean /{' or /'.join(sug)}?" if sug else " — try /help"))

# ---- tab completion --------------------------------------------------------------------------------------
def completer(text, state):
    buf = readline.get_line_buffer(); parts = buf.split(" ")
    if buf.startswith("/") and len(parts) == 1: opts = ["/" + c_ for c_ in COMMANDS]
    elif buf.startswith("/") and len(parts) == 2:
        opts = {"/quality": [str(x) for x in RES_LIST], "/render": list(VO_MODES), "/lyrics": ["ai", "file", "off"],
                "/out": ["all", "default"] + [d_.split()[0].lower() for _, d_ in (list_outputs() if playing_id() else [])],
                "/queue": ["all", "clear"], "/dl": VQS + FMTS, "/mp3": ABS, "/size": ["40", "58", "70", "85"]}.get(parts[0], [])
    else: opts = []
    m = [o for o in opts if o.startswith(text)]
    return m[state] if state < len(m) else None

# ---- doctor ----------------------------------------------------------------------------------------------
def doctor():
    ok = lambda t, d="": print(f"  {green('✓')} {t}" + (dim(f"  {d}") if d else ""))
    bad = lambda t, d="": print(f"  {red('✗')} {t}" + (dim(f"  {d}") if d else ""))
    warn = lambda t, d="": print(f"  {c('33', '!')} {t}" + (dim(f"  {d}") if d else ""))
    def ver(cmd, flag="--version"):
        try: return subprocess.run([cmd, flag], capture_output=True, text=True, timeout=8).stdout.splitlines()[0][:50]
        except Exception: return ""
    print(bold(f"\n  orqoyoutube {VERSION} — system check\n"))
    for t in ("yt-dlp", "mpv", "tmux", "ffmpeg", "curl"):
        (ok if shutil.which(t) else bad)(t, ver(t, "-V" if t == "tmux" else "--version") if shutil.which(t) else "missing — install it")
    (ok if os.environ.get("COLORTERM") in ("truecolor", "24bit") else warn)(
        "truecolor terminal", "the Nokia keypad needs it" if os.environ.get("COLORTERM") not in ("truecolor", "24bit") else "")
    for fam in ("-4", "-6"):
        t0 = time.time()
        r = subprocess.run(["curl", fam, "-s", "-o", "/dev/null", "--max-time", "6", "https://www.youtube.com"], capture_output=True)
        dt = time.time() - t0
        (ok if r.returncode == 0 and dt < 3 else warn if r.returncode == 0 else bad)(
            f"IPv{fam[1]} → youtube.com", f"{dt:.1f}s" + (" — slow; oy forces IPv4" if fam == "-6" and dt >= 3 else ""))
    if shutil.which("pw-cli"):
        ok("PipeWire", "multi-output playback available")
    else: warn("PipeWire not found", "audio output control / simultaneous output unavailable")
    ok("tinyasr speech engine", "built") if os.path.exists(ASRBIN) else warn("tinyasr speech engine", "not built yet — builds on first AI lyrics (needs cargo+gcc)")
    md = os.path.join(ASRD, "models")
    if os.path.isdir(md): ok("speech models", ", ".join(sorted(f.split(".")[0] for f in os.listdir(md) if f.endswith(".tzf"))) or "none yet")
    try: os.makedirs(dl_dir(), exist_ok=True); open(os.path.join(dl_dir(), ".w"), "w").close(); rm(os.path.join(dl_dir(), ".w")); ok("download folder", dl_dir())
    except OSError: bad("download folder", f"{dl_dir()} is not writable")
    print()

# ---- tmux session -----------------------------------------------------------------------------------------
CONF = """set -g default-shell /bin/sh
set -g mouse on
set -g remain-on-exit failed
set -g allow-passthrough on
set -g escape-time 0
set -g set-titles on
set -g set-titles-string "orqoyoutube"
set -g status on
set -g status-interval 30
set -g status-style "bg=colour234,fg=colour245"
set -g status-left-length 40
set -g status-right-length 120
set -g status-left "#[fg=colour209,bold] ✻ orqoyoutube #[default,fg=colour240]│ "
set -g status-right "#[fg=colour240]⌥/ all controls  ⌥p pause  ⌥←→ seek  ⌥↑↓ volume  ⌥o speakers  ⌥l lyrics  ⌥q stop  #[fg=colour245]│ %H:%M "
set -g status-justify left
set -g window-status-format ""
set -g window-status-current-format ""
set -g pane-border-style "fg=colour238"
set -g pane-active-border-style "fg=colour238"
bind -n MouseDown1Pane if -F "#{pane_in_mode}" "select-pane -t=" "if -F '#{mouse_any_flag}' 'send-keys -M' 'select-pane -t='"
bind -n M-p run-shell -b "{py} {me} --ctl pause"
bind -n M-Left run-shell -b "{py} {me} --ctl back"
bind -n M-Right run-shell -b "{py} {me} --ctl fwd"
bind -n M-Up run-shell -b "{py} {me} --ctl volup"
bind -n M-Down run-shell -b "{py} {me} --ctl voldn"
bind -n M-m run-shell -b "{py} {me} --ctl mute"
bind -n M-q run-shell -b "{py} {me} --ctl stop"
bind -n M-l run-shell -b "{py} {me} --ctl lyrics"
bind -n M-o display-popup -E -w 62% -h 60% -b rounded -T " 🔊 Speakers " "{py} {me} --out"
bind -n M-/ display-popup -E -w 64 -h 28 -b rounded -T " ⋯ All controls " "{py} {me} --palette All"
"""

def launch_tmux():
    d = os.path.expanduser("~/.cache/yt"); os.makedirs(d, exist_ok=True)
    conf = os.path.join(d, "tmux.conf")
    open(conf, "w").write(CONF.replace("{py}", shlex.quote(PY)).replace("{me}", shlex.quote(SELF)))
    pid = os.getpid()
    os.environ["YT_TMUX"] = f"yt{pid}"; os.environ["YT_SOCK"] = f"/tmp/yt-mpv-{os.getuid()}-{pid}.sock"
    inner = (f"YT_INNER=1 {shlex.quote(PY)} {shlex.quote(SELF)}; rc=$?; "
             "if [ $rc -ne 0 ]; then echo; echo \"oy stopped with an error (code $rc) - press Enter to close\"; read x; fi")
    os.execvp("tmux", ["tmux", "-L", f"yt{pid}", "-f", conf, "new-session", "-s", f"yt{pid}", inner])

def shutdown():
    try:
        stop_ui(wait=False); kill_combiner()
        import glob
        for f in glob.glob(SOCK + "*"): rm(f)
        tmux("kill-session")
    except Exception: pass

def rule():
    W = shutil.get_terminal_size().columns
    if playing_id():
        P = ipc_props("time-pos", "duration", "media-title", "pause")
        if P["time-pos"] is not None:
            tag = f" {'❚❚' if P['pause'] else '▶'} {clip(P['media-title'] or '', max(10, W - 34))}  {mmss(P['time-pos'])}/{mmss(P['duration']) if P['duration'] else 'live'}" + \
                  (f"  · {len(queue)} queued" if queue else "") + " "
            return dim("──") + orange(tag) + dim("─" * max(0, W - 2 - dw(tag)))
    return dim("─" * W)

def main():
    args = sys.argv[1:]
    if args and args[0] in ("--doctor", "doctor"): return doctor()
    if args and not os.environ.get("YT_INNER"): os.environ["YT_INIT"] = " ".join(args)
    if not os.environ.get("YT_INNER"): launch_tmux()
    print(orange("  ✻ ") + bold("orqoyoutube") + dim(f"  v{VERSION}"))
    print(dim("    YouTube in your terminal · type to search · /help · ctrl-d quits\n"))
    ensure_screen()
    threading.Thread(target=watcher, daemon=True).start()
    if readline:
        readline.set_completer(completer); readline.set_completer_delims(" "); readline.parse_and_bind("tab: complete")
    init = os.environ.pop("YT_INIT", "")
    while True:
        try:
            if init:
                line, init = init, ""; print(orange("❯ ") + line)
            else:
                print(rule())
                line = input("\001\033[38;5;209m\002" + PROMPT_PLAIN + "\001\033[0m\002")
        except EOFError: print(); break
        except KeyboardInterrupt: print(dim("  (ctrl-d or /exit to quit)")); continue
        try: handle(line)
        except EOFError: break
        except KeyboardInterrupt: print(dim("\n  cancelled"))
        except Exception as ex: print(red(f"  ✗ {ex}"))
    shutdown()

if __name__ == "__main__":
    main()
