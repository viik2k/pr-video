#!/usr/bin/env python3
"""Turn a storyboard into a PR demo video. Needs Python 3.11+ and FFmpeg with libass; nothing else.

  screener.py render demo.toml [-o DIR]     run the scenes, write demo.mp4, demo.gif and sheet.png
  screener.py post DIR --pr N [--dry-run]   host the files and put them at the top of the PR body
"""
import argparse
import contextlib
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unicodedata
import urllib.request
import uuid
from pathlib import Path

W, H, STRIP, FPS = 1280, 720, 80, 30          # STRIP is the caption bar under the picture
SIZE, COLS, ROWS = 26, 88, 23                 # terminal font size (= line height) and grid
BG, FG, DIM, ACCENT = "0d1117", "e6edf3", "7d8590", "3fb950"
MB = 1024 * 1024
FONT = {"win32": "Consolas", "darwin": "Menlo"}.get(sys.platform, "DejaVu Sans Mono")
# Screener used to be called pr-video. The old deny file still counts, so nobody's banned words stop working.
DENY_FILES = [Path.home() / ".screener-deny", Path.home() / ".pr-video-deny"]

# Never allowed on screen: redact them.
SECRETS = {
    "private key": r"BEGIN [A-Z ]*PRIVATE KEY",
    "key-like base64 line": r"^\s*[A-Za-z0-9+/]{60,}={0,2}\s*$",
    "access token": r"\b(?:gh[pousr]_\w{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}|sk-[\w-]{16,}"
                    r"|xox[a-z]-[\w-]{10,}|AKIA[A-Z0-9]{16}|eyJ[\w-]{10,}\.[\w-]{10,})",
    "bearer token": r"(?i)\bbearer\s+[\w.~+/-]{12,}",
    "credential": r"(?i)(?:password|passwd|secret|token|api[_-]?key)[\"']?\s*[=:]\s*[\"']?[^\s\"'█]{6,}",
}
# Blocked unless the storyboard lists them under `allow`.
PRIVATE = {
    "private IP": r"\b(?:10\.\d+|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))"
                  r"\.\d{1,3}\.\d{1,3}\b",
    "internal hostname": r"(?i)\b[a-z0-9][\w-]*(?:\.[\w-]+)*\.(?:local|lan|internal|home\.arpa)\b(?!\.\w|[-(])",
    "email address": r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b",
    "home directory": r"(?i)[\\/](?:home|users)[\\/]+(?!runner\b|public\b)[\w.-]+",
}
HOME = re.compile(r"(?:[a-z]:|/[a-z](?=[\\/]))?[\\/]+(?:home|users)[\\/]+"
                  + re.escape(Path.home().name) + r"(?![\w.-])", re.I)

ANSI = re.compile(r"\x1b\[([0-9;:]*)([ -/]*[@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]|\x1b.")
BASE16 = ("484f58 ff7b72 3fb950 d29922 58a6ff bc8cff 39c5cf b1bac4 "
          "6e7681 ffa198 56d364 e3b341 79c0ff d2a8ff 56d4dd ffffff").split()
PLAIN = (FG, False)


class Fail(Exception):
    pass


def sh(args, **kw):
    """Run a tool and return its stdout, or raise with the end of its stderr."""
    kw.setdefault("encoding", "utf-8")
    p = subprocess.run([str(a) for a in args], capture_output=True, **kw)
    if p.returncode:
        err = p.stderr if isinstance(p.stderr, str) else p.stderr.decode("utf-8", "replace")
        raise Fail(f"{args[0]} {args[1]} failed:\n{err.strip()[-1500:]}")
    return p


# ---------- terminal ----------

def colour256(n):
    if n < 16:
        return BASE16[n]
    if n > 231:
        return f"{8 + (n - 232) * 10:02x}" * 3
    n -= 16
    return "".join(f"{v and 55 + v * 40:02x}" for v in (n // 36, n // 6 % 6, n % 6))


def sgr(params, style):
    """Apply one colour escape. A background colour becomes the text colour, so badges stay readable."""
    colour, bold = style
    codes = [int(c or 0) for c in re.split("[;:]", params)]
    while codes:
        c = codes.pop(0)
        if c == 0:
            colour, bold = PLAIN
        elif c == 1:
            bold = True
        elif c == 2:
            colour = DIM
        elif c == 22:
            bold, colour = False, FG if colour == DIM else colour
        elif c in (39, 49):
            colour = FG
        elif 30 <= c <= 37 or 90 <= c <= 97 or 40 <= c <= 47 or 100 <= c <= 107:
            colour = BASE16[c % 10 + (8 if c >= 90 else 0)]
        elif c in (38, 48) and codes:
            kind = codes.pop(0)
            if kind == 5 and codes:
                colour = colour256(codes.pop(0) & 255)
            elif kind == 2 and len(codes) >= 3:
                colour = "".join(f"{codes.pop(0) & 255:02x}" for _ in range(3))
    return colour, bold


def parse(text, style):
    """One raw output line -> ([(char, style)], style carried to the next line)."""
    cells, pos = [], 0
    text = text.expandtabs(8)
    for m in ANSI.finditer(text):
        cells += [(c, style) for c in text[pos:m.start()]]
        if m.group(2) == "m":
            style = sgr(m.group(1), style)
        pos = m.end()
    cells += [(c, style) for c in text[pos:]]
    return [c for c in cells if unicodedata.category(c[0]) != "Cc"], style


def swap(cells, pattern, make):
    plain, out, pos = "".join(c for c, _ in cells), [], 0
    for m in re.finditer(pattern, plain):
        if m.end() > m.start():
            out += cells[pos:m.start()] + [(c, cells[m.start()][1]) for c in make(m.group())]
            pos = m.end()
    return out + cells[pos:]


def wrap(cells):
    rows, row, width = [], [], 0
    for c, style in cells:
        w = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        if width + w > COLS:
            rows.append(row)
            row, width = [], 0
        row.append((c, style))
        width += w
    return rows + [row]


def kill_tree(proc):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(5)


def capture(cmd, cwd, shell, timeout):
    """Really run cmd. Returns ([(seconds, line, replaces_previous)], exit code, seconds taken)."""
    env = os.environ | {"COLUMNS": str(COLS), "LINES": str(ROWS), "FORCE_COLOR": "1", "CLICOLOR_FORCE": "1",
                        "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"}
    start = time.monotonic()
    proc = subprocess.Popen([*shell, cmd] if shell else cmd, shell=not shell, cwd=cwd, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=os.name != "nt")
    # A thread does the reading: a stray child can hold the pipe open long after the command itself is gone.
    chunks = queue.Queue()

    def read():
        with proc.stdout as pipe:
            while chunk := pipe.read1(65536):
                chunks.put((time.monotonic() - start, chunk))
        chunks.put((time.monotonic() - start, b""))
    threading.Thread(target=read, daemon=True).start()
    # Only whole lines are kept, so half a secret never flashes up before it can be redacted.
    lines, buf, over = [], b"", False
    chunk = took = None
    while chunk != b"":
        if time.monotonic() - start > timeout:
            kill_tree(proc)
            raise Fail(f"timed out after {timeout} s: {cmd}")
        try:
            now, chunk = chunks.get(timeout=0.5)
        except queue.Empty:
            if proc.poll() is None:
                continue
            now, chunk = time.monotonic() - start, b""   # it exited and has gone quiet
        if took is None and proc.poll() is not None:
            took = time.monotonic() - start
        buf += chunk
        while m := re.search(rb"\r*\n|\r+(?=[^\r\n])" if chunk else rb"\r*\n|\r+|$", buf):
            line, end = buf[:m.start()], m.group()
            if not end and not line:
                break
            lines.append((now, line.decode("utf-8", "replace"), over))
            buf, over = buf[m.end():], bool(end) and b"\n" not in end
    try:
        code = proc.wait(max(1, timeout - (time.monotonic() - start)))
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        raise Fail(f"timed out after {timeout} s: {cmd}")
    return lines, code, took or time.monotonic() - start


class Guard:
    """Redacts what the storyboard says to, and refuses to render anything else that looks private."""

    def __init__(self, board):
        self.redact = board.get("redact", [])
        self.allow = board.get("allow", [])
        self.deny = dict(PRIVATE)
        for file in DENY_FILES:
            if file.exists():
                words = [x.strip() for x in file.read_text("utf-8").splitlines()]
                self.deny |= {f"{file.name} entry {i}": w for i, w in enumerate(words, 1)
                              if w and not w.startswith("#")}
        self.found = []

    def clean(self, cells, where):
        cells = swap(cells, HOME, lambda _: "~")
        for pattern in self.redact:
            cells = swap(cells, pattern, lambda s: "█" * len(s))
        plain = "".join(c for c, _ in cells)
        self.found += [f"{where}: {name} (must be redacted)" for name, p in SECRETS.items() if re.search(p, plain)]
        for name, p in self.deny.items():
            self.found += [f"{where}: {name}: {m.group()}" for m in re.finditer(p, plain)
                           if not any(re.fullmatch(a, m.group()) for a in self.allow)]
        return cells

    def text(self, s, where):
        return "".join(c for c, _ in self.clean([(c, PLAIN) for c in s], where))

    def verdict(self):
        if self.found:
            raise Fail("private details would be on screen, so nothing was rendered:\n  "
                       + "\n  ".join(dict.fromkeys(self.found))
                       + "\nAdd a regex to `redact` (blacks it out) or, if it is safe to show, to `allow`.")


# ---------- drawing (ASS subtitles, rendered by FFmpeg's libass) ----------

def bgr(rgb):
    return f"&H{rgb[4:6]}{rgb[2:4]}{rgb[0:2]}&"


def esc(s):
    # U+2060 is invisible; it stops libass reading a real backslash as the start of an escape.
    return "".join({"\\": "\\\u2060", "{": "\\{", "}": "\\}", " ": "\\h"}.get(c, c) for c in s)


def stamp(t):
    cs = round(t * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02}:{cs // 100 % 60:02}.{cs % 100:02}"


def event(start, end, tags, text):
    return f"Dialogue: 0,{stamp(start)},{stamp(end)},D,,0,0,0,,{{{tags}}}{text}"


def write_ass(path, font, events):
    path.write_text(f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, Bold, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV
Style: D,{font},{SIZE},&H00{bgr(FG)[2:-1]},0,1,0,0,7,40,40,0

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
""" + "\n".join(events) + "\n", "utf-8")


def caption_events(text, extra=""):
    if not text and not extra:
        return []
    note = f"{{\\1c{bgr(DIM)}}} {esc(extra)}" if extra else ""
    # Real spaces here, so libass can wrap a long caption onto a second line.
    return [event(0, 9999, f"\\an5\\pos({W // 2},{H - STRIP // 2})\\fs28", esc(text).replace("\\h", " ") + note)]


def row_text(row):
    out, style = "", None
    for c, s in row:
        if s != style:
            out += f"{{\\1c{bgr(s[0])}\\b{int(s[1])}}}"
            style = s
        out += esc(c)
    return out


def terminal_events(frames, total):
    """frames: [(time, rows)]. One event per row per stretch of time it stays the same."""
    events, live = [], {}
    for t, rows in [*frames, (total, [])]:
        rows = rows[-ROWS:]
        for i in range(ROWS):
            text = row_text(rows[i]) if i < len(rows) else ""
            since, old = live.get(i, (0, ""))
            if text != old or t == total:
                if old and t > since:
                    events.append(event(since, t, f"\\an7\\q2\\pos(40,{28 + i * SIZE})", old))
                live[i] = (t, text)
    return events


# ---------- scenes ----------

def ffmpeg(*args, cwd=None):
    return sh(["ffmpeg", "-hide_banner", "-nostdin", "-y", *args], cwd=cwd)


def seconds(path):
    p = sh(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path])
    return float(p.stdout.strip())


def run_scene(scene, board, base, guard, n):
    cmd = scene["run"].strip()
    lines, code, took = capture(cmd, base / scene.get("cwd", board.get("cwd", ".")),
                                scene.get("shell", board.get("shell")), scene.get("timeout", 120))
    want = scene.get("exit", 0)
    tail = "\n".join(ANSI.sub("", text) for _, text, _ in lines[-15:])
    if code != want:
        raise Fail(f"scene {n}: exit {code}, expected {want}: {cmd}\n{tail}")

    parsed, style = [], PLAIN
    for i, (t, text, over) in enumerate(lines, 1):
        cells, style = parse(text, style)
        parsed.append((t, guard.clean(cells, f"scene {n}, output line {i}"), over))
    if "expect" in scene:
        seen = "\n".join("".join(c for c, _ in cells) for _, cells, _ in parsed)
        if not re.search(scene["expect"], seen, re.M):
            raise Fail(f"scene {n}: output never matched {scene['expect']!r}: {cmd}\n{tail}")

    # Type the command, then play the output at its own pace with long pauses cut short.
    typed = guard.text(cmd, f"scene {n}, command").splitlines()
    prompt = [[(c, (ACCENT, True)) for c in ("> " if i else "$ ")] + [(c, (FG, True)) for c in line]
              for i, line in enumerate(typed)]
    chars = sum(map(len, prompt))
    typing = min(1.6, 0.04 * chars)
    frames = []
    for k in range(2, chars + 1):
        left, shown = k, []
        for line in prompt:
            if left > 0:
                shown += wrap(line[:left])
            left -= len(line)
        frames.append((0.3 + typing * k / chars, shown))
    top = [r for line in prompt for r in wrap(line)]
    clock = play_from = 0.3 + typing + 0.3
    pace, limit = min(0.04, 3 / max(1, len(parsed))), scene.get("seconds", 20)
    gaps, prev = [], 0
    for t, _, _ in parsed:
        gaps.append(max(pace, min(t - prev, 1.0)))
        prev = t
    squeeze = min(1, limit / max(sum(gaps), 0.01))
    screen = []
    for gap, (_, cells, over) in zip(gaps, parsed):
        clock += gap * squeeze
        if over and screen and cells:
            screen[-1] = wrap(cells)
        elif not over or not screen:
            screen.append(wrap(cells))
        frames.append((clock, [*top, *(r for line in screen[-ROWS:] for r in line)]))
    note = f"[exit {code}, took {took:.1f} s"
    if took - (clock - play_from) > 1:
        note += f", shown in {clock - play_from:.1f} s"
    clock += 0.3
    body = [r for line in screen[-ROWS:] for r in line]
    frames.append((clock, [*top, *body, [], [(c, (DIM, False)) for c in note + "]"]]))
    total = clock + scene.get("hold", min(5, 2 + 0.12 * min(len(body), ROWS)))
    # Keep one state per video frame.
    frames = list({round(t * FPS): (t, rows) for t, rows in frames}.values())
    return ["-f", "lavfi", "-i", f"color=c=0x{BG}:s={W}x{H}:r={FPS}:d={total:.3f}"], "", terminal_events(frames, total), ""


FIT = (f"scale={{w}}:{H - STRIP}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
       f"pad={{w}}:{H - STRIP}:(ow-iw)/2:(oh-ih)/2:color=0x{BG},setsar=1")
FULL = f"pad={W}:{H}:0:0:color=0x{BG}"


def media(base, name):
    path = (base / name).resolve()
    if not path.is_file():
        raise Fail(f"no such file: {path}")
    return path


def picture_scene(scene, base):
    """Returns (ffmpeg inputs, filter chain that ends at W x H, events, caption note)."""
    still = ["-loop", "1", "-framerate", str(FPS), "-t", str(scene.get("seconds", 4)), "-i"]
    if "clip" in scene:
        speed, start = scene.get("speed", 1), scene.get("start", 0)
        cut = ["-ss", str(start)] + (["-t", str(scene["end"] - start)] if "end" in scene else [])
        chain = f"[0:v]setpts=(PTS-STARTPTS)/{speed},fps={FPS},{FIT.format(w=W)},{FULL}"
        return [*cut, "-i", media(base, scene["clip"])], chain, [], f"({speed}x speed)" if speed != 1 else ""
    if "image" in scene:
        return [*still, media(base, scene["image"])], f"[0:v]{FIT.format(w=W)},{FULL}", [], ""
    half = W // 2 - 8
    chain = (f"[0:v]{FIT.format(w=half)}[a];[1:v]{FIT.format(w=half)},pad={half + 16}:ih:16:0:color=0x30363d[b];"
             f"[a][b]hstack,{FULL}")
    tags = f"\\an7\\fs22\\b1\\bord8\\3c{bgr('30363d')}"
    labels = [event(0, 9999, f"{tags}\\pos(18,16)", "BEFORE"),
              event(0, 9999, f"{tags}\\pos({W // 2 + 26},16)", "AFTER")]
    return [*still, media(base, scene["before"]), *still, media(base, scene["after"])], chain, labels, ""


def title_events(board, guard):
    title = esc(guard.text(board["title"], "title")).replace("\\h", " ")
    events = [event(0, 9999, f"\\an5\\pos({W // 2},{H // 2 - 30})\\fs52\\b1", title)]
    if board.get("subtitle"):
        sub = esc(guard.text(board["subtitle"], "subtitle")).replace("\\h", " ")
        events.append(event(0, 9999, f"\\an5\\pos({W // 2},{H // 2 + 90})\\fs28\\1c{bgr(ACCENT)}", sub))
    return events


KINDS = ("run", "clip", "image", "before")
SCENE_KEYS = {"run": {"cwd", "shell", "timeout", "exit", "expect", "seconds", "hold"},
              "clip": {"start", "end", "speed"}, "image": {"seconds"}, "before": {"after", "seconds"}}
BOARD_KEYS = {"title", "subtitle", "scene", "setup", "cwd", "shell", "redact", "allow", "font", "max_seconds", "max_mb"}


def load(path):
    try:
        board = tomllib.loads(path.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise Fail(f"{path}: {e}")
    if not board.get("title") or not board.get("scene"):
        raise Fail("the storyboard needs a title and at least one [[scene]]")
    if extra := board.keys() - BOARD_KEYS:
        raise Fail(f"unknown key: {', '.join(sorted(extra))}")
    for n, scene in enumerate(board["scene"], 1):
        kinds = [k for k in KINDS if k in scene]
        if len(kinds) != 1:
            raise Fail(f"scene {n} needs exactly one of: run, clip, image, before (with after)")
        if extra := scene.keys() - SCENE_KEYS[kinds[0]] - {kinds[0], "caption"}:
            raise Fail(f"scene {n}: a {kinds[0]} scene has no key {', '.join(sorted(extra))}")
        if "before" in scene and "after" not in scene:
            raise Fail(f"scene {n} has before but no after")
        if len(scene.get("caption", "")) > 140:
            raise Fail(f"scene {n}: caption is over 140 characters")
    for shell in [board.get("shell"), *(s.get("shell") for s in board["scene"])]:
        if shell is not None and not isinstance(shell, list):
            raise Fail('shell must be a list, such as ["bash", "-c"]')
    return board


def render(args):
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise Fail(f"{tool} is not on PATH")
    story = Path(args.storyboard).resolve()
    board, base, guard = load(story), story.parent, None
    out = Path(args.out).resolve() if args.out else base / ".screener"
    out.mkdir(parents=True, exist_ok=True)
    (out / ".gitignore").write_text("*\n")
    names = ("demo.mp4", "demo.gif", "sheet.png")
    for name in names:                                   # a failed render must not leave the last one behind
        (out / name).unlink(missing_ok=True)
    guard, font = Guard(board), board.get("font", FONT)

    for cmd in board.get("setup", []):
        print(f"setup (not shown): {cmd}")
        lines, code, _ = capture(cmd, base / board.get("cwd", "."), board.get("shell"), 300)
        if code:
            raise Fail(f"setup failed with exit {code}: {cmd}\n" + "\n".join(x[1] for x in lines[-15:]))

    # Run everything before drawing anything, so the guard sees every line first.
    jobs = [(["-f", "lavfi", "-i", f"color=c=0x{BG}:s={W}x{H}:r={FPS}:d=2.5"], "", title_events(board, guard))]
    for n, scene in enumerate(board["scene"], 1):
        print(f"scene {n}: {scene.get('caption') or scene.get('run') or 'no caption'}")
        inputs, chain, events, note = (run_scene(scene, board, base, guard, n) if "run" in scene
                                       else picture_scene(scene, base))
        caption = guard.text(scene.get("caption", ""), f"scene {n}, caption")
        jobs.append((inputs, chain, events + caption_events(caption, note)))
    guard.verdict()

    with tempfile.TemporaryDirectory(prefix="screener-") as tmp:
        tmp, stills = Path(tmp), 0
        for i, (inputs, chain, events) in enumerate(jobs):
            write_ass(tmp / f"{i}.ass", font, events)
            log = ffmpeg(*inputs, "-filter_complex", f"{chain or '[0:v]null'},ass={i}.ass,format=yuv420p[v]",
                         "-map", "[v]", "-an", "-r", FPS, "-c:v", "libx264", "-preset", "veryfast", "-crf", "12",
                         f"{i}.mp4", cwd=tmp).stderr
            got = re.search(r"fontselect: \(([^,]+),.*?-> ([^,\s]+)", log)
            if i == 0 and got and re.sub(r"\W", "", font).lower() not in re.sub(r"\W", "", got[2]).lower():
                print(f"warning: font {font!r} is missing, FFmpeg used {got[2]}. Set `font` to a monospace one.")
            length = seconds(tmp / f"{i}.mp4")
            for at in ([length / 2] if i == 0 else [length / 2, length - 0.15]):
                ffmpeg("-ss", f"{max(0, at):.2f}", "-i", f"{i}.mp4", "-frames:v", "1", f"still{stills:03}.png", cwd=tmp)
                stills += 1
        (tmp / "list.txt").write_text("".join(f"file '{i}.mp4'\n" for i in range(len(jobs))))
        ffmpeg("-f", "concat", "-i", "list.txt", "-c", "copy", "all.mp4", cwd=tmp)

        length, most = seconds(tmp / "all.mp4"), board.get("max_seconds", 90)
        if length > most:
            raise Fail(f"the video is {length:.0f} s, over the {most} s limit. Cut a scene, or lower `seconds`.")
        cap = board.get("max_mb", 10) * MB
        for crf in (20, 25, 30, 35):
            ffmpeg("-i", "all.mp4", "-c:v", "libx264", "-preset", "slow", "-crf", crf, "-pix_fmt", "yuv420p",
                   "-movflags", "+faststart", "demo.mp4", cwd=tmp)
            if (tmp / "demo.mp4").stat().st_size <= cap:
                break
        for fps, width in ((12, 960), (10, 800), (8, 640), (5, 480)):
            ffmpeg("-i", "all.mp4", "-filter_complex",
                   f"fps={fps},scale={width}:-2:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];"
                   "[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle", "demo.gif", cwd=tmp)
            if (tmp / "demo.gif").stat().st_size <= cap:
                break
        ffmpeg("-i", "still%03d.png", "-vf", f"scale=800:-2,tile=2x{(stills + 1) // 2}:padding=6:color=0x30363d",
               "-frames:v", "1", "sheet.png", cwd=tmp)
        for name in names[:2]:
            if (tmp / name).stat().st_size > cap:
                raise Fail(f"{name} is still over {cap // MB} MB at the lowest quality. Shorten the clips.")
        for name in names:
            shutil.copyfile(tmp / name, out / name)

    print(f"\n{length:.0f} s")
    for name in names:
        print(f"{(out / name).stat().st_size / MB:6.2f} MB  {out / name}")
    if any("run" not in s for s in board["scene"]):
        print("Clips and images are not scanned for private details. Look at sheet.png before posting.")
    if "expect" not in board["scene"][-1]:
        print("The last scene does not check anything. End on a `run` scene with `expect`.")


# ---------- posting ----------

START, END = "<!-- screener:start -->", "<!-- screener:end -->"
# Also matches videos posted under the old name, so posting again replaces them.
POSTED = re.compile(r"<!-- (screener|pr-video):start -->.*?<!-- \1:end -->", re.S)


def with_video(body, gif, mp4):
    block = f"{START}\n[![Demo video]({gif})]({mp4})\n\n[Watch the video]({mp4})\n{END}"
    if POSTED.search(body):
        return POSTED.sub(lambda _: block, body, count=1)
    return f"{block}\n\n{body}".rstrip() + "\n"


def parse_remote(url):
    m = (re.match(r"(https?)://(?:[^@/]+@)?([^/]+)/(.+?)/([^/]+?)(?:\.git)?/?$", url)
         or re.match(r"(ssh)://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+?)/([^/]+?)(?:\.git)?/?$", url)
         or re.match(r"()(?:[^@/]+@)?([^/:]+):(.+?)/([^/]+?)(?:\.git)?/?$", url))
    if not m:
        raise Fail("cannot read the owner and repo from the git remote")
    return "http" if m[1] == "http" else "https", m[2], m[3], m[4]


def push_media(files, remote, branch, dry):
    """Commit files to a branch with no shared history, without touching the index or working tree."""
    git = lambda *a, **kw: sh(["git", *a], **kw).stdout.strip()
    tip = git("ls-remote", remote, f"refs/heads/{branch}").split("\t")[0]
    if dry:
        return
    tree = {}
    if tip:
        git("fetch", "--quiet", "--no-tags", remote, f"refs/heads/{branch}")
        tree = {line.split("\t")[1]: line for line in git("ls-tree", tip).splitlines()}
    for name, path in files.items():
        tree[name] = f"100644 blob {git('hash-object', '-w', '--no-filters', path)}\t{name}"
    # Bytes, because text mode on Windows would add a CR to every file name.
    made = sh(["git", "mktree"], input=("\n".join(tree.values()) + "\n").encode(), encoding=None).stdout
    commit = git("commit-tree", made.decode().strip(), *(["-p", tip] if tip else []), "-m", f"Add {', '.join(files)}")
    git("push", "--quiet", remote, f"{commit}:refs/heads/{branch}")


def post_github(args, files, owner, repo):
    pr = json.loads(sh(["gh", "pr", "view", args.pr, "--json", "url,body"]).stdout)
    push_media(files, args.remote, args.branch, args.dry_run)
    gif, mp4 = (f"https://github.com/{owner}/{repo}/blob/{args.branch}/{name}?raw=true" for name in files)
    body = with_video(pr["body"], gif, mp4)
    if not args.dry_run:
        sh(["gh", "pr", "edit", pr["url"], "--body-file", "-"], input=body)
    return pr["url"], body


def post_forgejo(args, files, scheme, host, owner, repo):
    token = os.environ.get("FORGEJO_TOKEN") or os.environ.get("GITEA_TOKEN")
    if not token:
        raise Fail(f"{host} is not GitHub, so it is treated as Forgejo/Gitea: set FORGEJO_TOKEN")
    api = f"{(args.url or f'{scheme}://{host}').rstrip('/')}/api/v1/repos/{owner}/{repo}"

    def call(method, path, data=None, kind="application/json"):
        req = urllib.request.Request(api + path, data, {"Authorization": f"token {token}", "Content-Type": kind},
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except OSError as e:
            raise Fail(f"{method} {api + path}: {e}")

    pr = call("GET", f"/pulls/{args.pr}")
    links = []
    for name, path in files.items():
        if args.dry_run:
            links.append(f"(uploaded {name})")
            continue
        edge = uuid.uuid4().hex
        head = (f'--{edge}\r\nContent-Disposition: form-data; name="attachment"; filename="{name}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n")
        data = head.encode() + path.read_bytes() + f"\r\n--{edge}--\r\n".encode()
        links.append(call("POST", f"/issues/{args.pr}/assets", data,
                          f"multipart/form-data; boundary={edge}")["browser_download_url"])
    body = with_video(pr.get("body") or "", *links)
    if not args.dry_run:
        call("PATCH", f"/pulls/{args.pr}", json.dumps({"body": body}).encode())
    return pr["html_url"], body


def post(args):
    folder = Path(args.dir).resolve()
    files = {}
    for ext in ("gif", "mp4"):
        path = folder / f"demo.{ext}"
        if not path.is_file():
            raise Fail(f"no {path}: run render first")
        # The hash gives a re-cut video a new address, so nobody is served the old one from a cache.
        files[f"pr-{args.pr}-{hashlib.sha256(path.read_bytes()).hexdigest()[:8]}.{ext}"] = path
    scheme, host, owner, repo = parse_remote(sh(["git", "remote", "get-url", args.remote]).stdout.strip())
    if host in ("github.com", "ssh.github.com"):
        url, body = post_github(args, files, owner, repo)
    else:
        url, body = post_forgejo(args, files, scheme, host, owner, repo)
    print(f"dry run, nothing sent. {url} would start with:\n" if args.dry_run else f"posted to {url}\n")
    print(body[:body.index(END)] + END)


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    r = sub.add_parser("render", help="run the scenes and write the video")
    r.add_argument("storyboard")
    r.add_argument("-o", "--out", help="output folder (default: .screener next to the storyboard)")
    r.set_defaults(go=render)
    p = sub.add_parser("post", help="host the video and put it at the top of the PR body")
    p.add_argument("dir", help="the folder render wrote to")
    p.add_argument("--pr", required=True, type=int, help="pull request number")
    p.add_argument("--remote", default="origin", help="git remote that hosts the video (default: origin)")
    p.add_argument("--branch", default="pr-media", help="GitHub only: unmerged branch for the files")
    p.add_argument("--url", help="Forgejo/Gitea only: web address, if it differs from the remote's host")
    p.add_argument("--dry-run", action="store_true", help="show the result without sending anything")
    p.set_defaults(go=post)
    args = ap.parse_args()
    try:
        args.go(args)
    except (Fail, OSError, re.error) as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
