#!/usr/bin/env python3
"""Live camera viewer and clip recorder for the EdgeGuard board (no internet).

Serves a web page on 127.0.0.1:8000 showing the 160x120 frame the NNPA sees,
scaled 4x, with the counting line (red), the detection boxes and the in/out
counts parsed from the UART.

Frames come over SPIS. With the current firmware (fast preview, protocol
6 -> 11, tools/spis_fast.py) the board copies a frame to SRAM and carries on;
the PC reads the copy with big SPI transfers (size checked against the SDK
read at start-up). The board never waits. The copy carries the number of its
'F' UART line, so boxes are drawn on exactly the frame they belong to.
Older firmware only knows the vendor handshake (5 -> 10, vendor
stream_img_spi.py, --legacy-spis): the board waits ~1.5 s per frame.

"Reset counts" writes EG_CMD_RESET_COUNTS to SCU_CORE_MSG_1 over SPIS; the
run firmware zeroes in/out on its next frame and prints EG_COUNTS_RESET.
"Calibrate background" (room empty!) writes EG_CMD_CALIB_BG: the firmware
learns a new background (EG_BG_CALIB, then an EG_BG line with ev=learned).
Boxes the background gate dropped are drawn red and dashed with their "% of
cells that differ" (eg_bg.c); kept boxes green.

Clip recording ("Record clip", with a place name) saves EVERY streamed frame,
the UART log and the board's detections/counters to
dataset/clips/<subset>/<place>_<time>/ (--clips-subset, default aidge_15fps)
(it resets the counts first). Annotate the crossings with
tools/annotate_clip.py, then score the board with tools/clip_report.py.

Run from the project root, board running the bench firmware (docs/getting_started.md, section 6):
    uv run python tools/live_web.py
then open http://127.0.0.1:8000 . Ctrl+C stops it and lets the board run freely.
--host 0.0.0.0 opens the page to other machines (e.g. when it runs in a VM).
"""
import argparse
import io
import json
import os
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sdk_path import SDK_HELP, check_sdk, default_sdk  # noqa: E402
from nnpa_image import (CAMIF_IMG_SIZE_CFG_ADDR, INPUT_START_MADDR_ADDR,  # noqa: E402
                            MSG_IMAGE_READY_FOR_DL, MSG_NO_STREAMING, MSG_READ_REGISTER,
                            MSG_WAIT_IMAGE_READY, NNPA_MEM_BASE, descramble_nnpa_image)
from eg_uart import FrameAssembler, clean_line, parse_bg, parse_line, parse_stats  # noqa: E402
import spis_fast as FAST  # noqa: E402

SCALE = 4
LINE_X = 80          # EG_LINE_POS_PX
ROOT = Path(__file__).resolve().parents[1]
CLIPS = ROOT / "dataset" / "clips"
# Clips go to dataset/clips/<subset>/: one folder per recording configuration
# (model and frame rate), set with --clips-subset (default: the final one).
CLIP_SUBSET = "aidge_15fps"


def clip_root():
    return CLIPS / CLIP_SUBSET


def set_clip_subset(name):
    global CLIP_SUBSET
    CLIP_SUBSET = name or CLIP_SUBSET
SCU_CORE_MSG1_OFFSET = 4             # SCU_CORE_MSG_1 = SCU_CORE_MSG_0 + 4
EG_CMD_RESET_COUNTS = 0xEC0DE001     # must match main.c
EG_CMD_CALIB_BG = 0xEC0DE002         # must match main.c

def own(path: Path):
    """Give files created under sudo back to the invoking user."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid and gid:
        try:
            os.chown(path, int(uid), int(gid))
        except OSError:
            pass


def ensure_dir(d: Path):
    if not d.is_dir():
        d.mkdir(parents=True, exist_ok=True)
        for q in (d, *d.parents):
            if q == ROOT:
                break
            own(q)


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.frame = None            # latest np.uint8 (120,160)
        self.frame_seq = 0
        self.frame_t = 0.0
        self.fps = 0.0
        self.spis_status = "starting"
        self.uart_status = "starting"
        self.det = None              # latest board frame dict (F line + boxes)
        self.det_seq = -1            # frame_seq the detections belong to
        self.png = b""
        self.png_seq = -1
        self.session = None          # Path of the current session dir
        self.files = {}
        self.stream_on = True        # Live/Pause toggle on the page
        self.streaming = False       # handshake currently armed
        self.board_fps = 0.0
        self.last_f_t = 0.0
        self.cmd_reset = False       # send EG_CMD_RESET_COUNTS on the SPIS thread
        self.reset_seen_t = 0.0      # time the board confirmed (EG_COUNTS_RESET)
        self.fw_cfg = None           # board's EG_CFG boot line (tracker settings)
        self.fast = False            # firmware answers the non-blocking preview
        self.spis_tune = None        # chosen SPI transfer size
        self.frame_fno = None        # board 'F' number of the shown image (fast mode)
        self.recent_dets = {}        # board frame number -> det (fast mode pairing)
        self.fw_stats = None         # latest EG_FRAME health line
        self.cmd_fps = None          # camera fps to send (EG_CMD_SET_FPS)
        self.cmd_calib = False       # send EG_CMD_CALIB_BG
        self.calib_seen_t = 0.0      # board started learning (EG_BG_CALIB)
        self.bg = None               # latest EG_BG line (parse_bg)
        self.bg_event = None         # (time, event) of the latest learned / light event
        self.bg_by_frame = {}        # board frame -> EG_BG line (dropped boxes for the image)
        self.clip = None             # dict while a clip is recorded (dataset/clips/...)
        self.recent_clips = []       # clips recorded since the page started (newest first)

    # ---- session logging ---------------------------------------------------
    def log(self, name, obj):
        if self.session is None:
            return
        f = self.files.get(name)
        if f is None:
            p = self.session / name
            f = self.files[name] = open(p, "a", buffering=1)
            own(p)
        try:
            f.write(json.dumps(obj) + "\n")
        except ValueError:                   # closed by the other thread (clip stopped)
            pass

    def start_clip(self, place):
        place = "".join(c if c.isalnum() or c in "-_" else "_" for c in place.strip())[:40] or "clip"
        p = clip_root() / f"{place}_{time.strftime('%Y%m%d_%H%M%S')}"
        ensure_dir(p)
        self.close_session()
        self.session = p
        self.clip = {"place": place, "dir": p, "start": time.time(), "frames": 0}
        self.cmd_reset = True                # every clip starts from in 0 / out 0
        self.stream_on = True
        self.log("clip.jsonl", {"t": time.time(), "event": "start", "place": place,
                                "fw_cfg": self.fw_cfg, "line_x": LINE_X})
        return p

    def stop_clip(self):
        if self.clip is None:
            return None
        c = self.clip
        self.log("clip.jsonl", {"t": time.time(), "event": "stop", "frames": c["frames"]})
        self.clip = None
        self.close_session()
        self.session = None                  # stop logging UART lines into the clip
        self.recent_clips.insert(0, {"name": c["dir"].name, "frames": c["frames"],
                                     "seconds": round(time.time() - c["start"], 1),
                                     "time": time.strftime("%H:%M:%S")})
        return c

    def delete_clip(self, name):
        """Delete a clip folder of dataset/clips/<subset> (frames, logs, annotation)."""
        d = (clip_root() / name).resolve()
        if d.parent != clip_root().resolve() or not d.is_dir():
            return False
        if self.clip is not None and self.clip["dir"].resolve() == d:
            self.stop_clip()
        shutil.rmtree(d)
        self.recent_clips = [c for c in self.recent_clips if c["name"] != name]
        print(f"Clip deleted: {d}")
        return True

    def close_session(self):
        for f in self.files.values():
            f.close()
        self.files = {}


S = State()
STOP = threading.Event()
SPIS_OPEN = threading.Event()        # set once the SPI channel is open


# ---------------------------------------------------------------- SPIS thread
def spis_loop(args):
    try:
        spis_stream(args)
    except Exception as exc:  # noqa: BLE001  (show it on the page)
        S.spis_status = f"SPIS error: {type(exc).__name__}: {exc} (board visible? udev rules, docs/getting_started.md section 2)"
        print(S.spis_status)


def show_frame(img, now, last, fno=None):
    """Publish a downloaded frame; save it to the clip being recorded."""
    with S.lock:
        S.fps = 0.8 * S.fps + 0.2 / max(now - last, 1e-3) if S.frame_seq else 0.0
        S.frame, S.frame_t, S.frame_fno = img, now, fno
        S.frame_seq += 1
        seq = S.frame_seq
        S.spis_status = "streaming"
    if S.session is not None and S.clip:       # keep every frame
        d = S.session / "frames"
        ensure_dir(d)
        fp = d / f"{seq:06d}.png"
        Image.fromarray(img, mode="L").save(fp)
        own(fp)
        S.log("frames.jsonl", {"t": now, "seq": seq, "board_frame": fno, "file": fp.name,
                               "mean": round(float(img.mean()), 1)})
        if S.clip:
            S.clip["frames"] += 1


def send_commands(intf):
    """One pending command per call, written and confirmed with
    spis_fast.send_command (the board takes MSG_1 once per frame)."""
    if not (S.cmd_reset or S.cmd_fps or S.cmd_calib):
        return
    if S.cmd_reset:
        ok = FAST.send_command(intf, EG_CMD_RESET_COUNTS)
        S.cmd_reset = False
        S.log("phases.jsonl", {"t": time.time(), "event": "counts_reset_sent", "taken": ok})
    elif S.cmd_calib:
        ok = FAST.send_command(intf, EG_CMD_CALIB_BG)
        S.cmd_calib = False
        S.log("phases.jsonl", {"t": time.time(), "event": "calib_bg_sent", "taken": ok})
    elif S.cmd_fps:
        ok = FAST.send_command(intf, FAST.EG_CMD_SET_FPS | S.cmd_fps)
        S.log("phases.jsonl", {"t": time.time(), "event": "fps_sent", "fps": S.cmd_fps, "taken": ok})
        S.cmd_fps = None


def spis_fast_loop(intf, args):
    """Non-blocking preview. Returns False if the firmware doesn't support it."""
    pv = FAST.Preview(intf)
    S.spis_status = "checking for the fast-preview firmware"
    # Every EdgeGuard firmware answers the fast preview. Falling back to the
    # vendor handshake on a slow answer is dangerous: it writes
    # MSG_READ_REGISTER, which stops the board (it waits for the PC) and can
    # leave it stopped if that write is the last one to land. So keep asking,
    # unless --legacy-spis was given (vendor example firmware).
    t0 = time.time()
    while not pv.wait_frame(timeout=3.0):
        if STOP.is_set():
            return True
        FAST.resync(intf)
        pv.release()
        S.spis_status = (f"no answer from the board for {time.time() - t0:.0f} s: is it running? "
                         "(UART F lines below; if none: PWR_OFF twice, room empty)")
        print(S.spis_status)
    S.spis_status = "checking SPI transfer sizes"
    best, rows = FAST.autotune(intf, intf.mmap_read(FAST.SCU_CORE_MSG2), chunks=FAST.CHUNKS,
                               repeats=2, log=print)
    pv.freq, pv.chunk = best[0], best[1]
    S.spis_tune = (f"{best[1]} words/transfer: {best[2] * 1000:.0f} ms/frame "
                   f"(SDK {rows[0]['seconds'] * 1000:.0f} ms)")
    print("SPIS:", S.spis_tune)
    S.fast = True
    if args.fps:
        S.cmd_fps = args.fps
    last = last_req = time.time()
    while not STOP.is_set():
        send_commands(intf)
        if not S.stream_on:
            if pv.requested or S.streaming:
                pv.release()
                S.streaming = False
            S.spis_status = "paused (board at full speed)"
            time.sleep(0.1)
            last = time.time()
            continue
        S.streaming = True
        if not pv.requested:
            pv.request()
            last_req = time.time()
        if not pv.ready():
            if time.time() - last_req > 2:     # board rebooted: it cleared MSG_0
                stuck = time.time() - last
                if stuck > 5:
                    FAST.resync(intf)            # SPI reads out of step after a bad transfer
                    pv.release()
                pv.request()
                last_req = time.time()
                S.spis_status = ("no frame for 2 s: asking again" if stuck < 20 else
                                 f"no frame for {stuck:.0f} s: stop this page (Ctrl+C) and start it "
                                 "again; if that does not help, PWR_OFF twice (room empty)")
            time.sleep(0.002)
            continue
        raw, fno = pv.fetch()
        pv.request()                           # the board copies the next frame meanwhile
        last_req = time.time()
        now = time.time()
        show_frame(FAST.descramble(raw), now, last, fno)
        last = now
    return True


def spis_stream(args):
    intf = FAST.connect(args.sdk, freq=args.freq, p=args.p)
    SPIS_OPEN.set()
    msg = intf.SCU_CORE_MSG0_ADDR
    try:
        if not args.legacy_spis and spis_fast_loop(intf, args):
            return
        while not STOP.is_set():
            S.spis_status = "waiting for firmware (register access)"
            t0 = time.time()
            while intf.mmap_read(msg) != MSG_READ_REGISTER and not STOP.is_set():
                intf.mmap_write(msg, MSG_READ_REGISTER)
                if time.time() - t0 > 5:
                    S.spis_status = "no answer from firmware: is the board running?"
                    t0 = time.time()
            size = intf.mmap_read(CAMIF_IMG_SIZE_CFG_ADDR)
            w, h = size & 0xFFFF, (size >> 16) & 0xFFFF
            addr = NNPA_MEM_BASE + intf.mmap_read(INPUT_START_MADDR_ADDR) * 16
            if (w, h) != (160, 120):
                S.spis_status = f"unexpected image size {w}x{h}; retrying"
                time.sleep(1)
                continue
            n_words = (w * h + 3) // 4
            S.streaming = False
            last = time.time()
            while not STOP.is_set():
                send_commands(intf)
                if not S.stream_on:
                    if S.streaming:            # releases the firmware if it is waiting
                        intf.mmap_write(msg, MSG_NO_STREAMING)
                        S.streaming = False
                    S.spis_status = "paused (board at full speed)"
                    time.sleep(0.1)
                    last = time.time()
                    continue
                if not S.streaming:
                    intf.mmap_write(msg, MSG_WAIT_IMAGE_READY)
                    S.streaming = True
                    last = time.time()
                if intf.mmap_read(msg) != MSG_IMAGE_READY_FOR_DL:
                    if time.time() - last > 5:     # board rebooted / handshake lost
                        S.spis_status = "no frame for 5 s: re-syncing"
                        break
                    time.sleep(0.002)
                    continue
                raw = intf.mmap_readburst(addr, n_words, byte_array=True)
                intf.mmap_write(msg, MSG_WAIT_IMAGE_READY)
                now = time.time()
                show_frame(descramble_nnpa_image(raw, h, w), now, last)
                last = now
    finally:
        # Release the firmware: it waits in the handshake while MSG is WAIT/READY.
        # A write can be lost while the chip sleeps between frames: check it landed.
        for _ in range(50):
            intf.mmap_write(msg, MSG_NO_STREAMING)
            if intf.mmap_read(msg) == MSG_NO_STREAMING:
                break
            time.sleep(0.02)
        S.spis_status = "stopped"
        FAST.close(intf)


# ---------------------------------------------------------------- UART thread
def uart_loop(args):
    while True:
        try:
            if args.uart.startswith("ftdi://") and not args.no_spis_wait:
                SPIS_OPEN.wait(10)          # pyftdi: open the SPI channel first
            ser = FAST.open_uart(args.uart, timeout=0.5)
        except Exception as exc:  # noqa: BLE001
            S.uart_status = f"cannot open {args.uart}: {exc}"
            time.sleep(2)
            continue
        S.uart_status = "connected (waiting for F lines; run mode only)"
        asm = FrameAssembler()
        buf = b""
        while True:
            chunk = ser.read(4096)
            now = time.time()
            if not chunk:
                done = asm.flush() if asm.cur and now - asm.cur["t"] > 0.3 else None
                if done:
                    publish_det(done)
                continue
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for raw in lines:
                line = clean_line(raw)
                S.log("uart.jsonl", {"t": now, "line": line})
                if "COUNTS_RESET" in line:
                    S.reset_seen_t = now
                if "EG_BG_CALIB" in line:
                    S.calib_seen_t = now
                bgl = parse_bg(line)
                if bgl:
                    with S.lock:
                        S.bg = bgl
                        if bgl["event"]:
                            S.bg_event = (now, bgl["event"])
                        S.bg_by_frame[bgl["frame"]] = bgl
                        for k in [k for k in S.bg_by_frame if k < bgl["frame"] - 40]:
                            S.bg_by_frame.pop(k)
                    continue
                if line.startswith("EG_CFG"):
                    S.fw_cfg = line[len("EG_CFG"):].strip()
                stats = parse_stats(line)
                if stats:
                    S.fw_stats = stats
                p = parse_line(line)
                if p is None:
                    continue
                done = asm.feed(p[0], p[1], now)
                if done:
                    publish_det(done)
                if p[0] == "F":
                    S.uart_status = "run mode: detections live"


def publish_det(det):
    with S.lock:
        S.det = det
        S.det_seq = S.frame_seq          # legacy: the frame downloaded just before this F line
        S.recent_dets[det["frame"]] = det
        for k in [k for k in S.recent_dets if k < det["frame"] - 40]:
            S.recent_dets.pop(k)
        if S.last_f_t:
            dt = det["t"] - S.last_f_t
            if 0 < dt < 10:
                S.board_fps = 0.8 * S.board_fps + 0.2 / dt if S.board_fps else 1.0 / dt
        S.last_f_t = det["t"]
    S.log("dets.jsonl", dict(det, seq=S.det_seq))


# ---------------------------------------------------------------- rendering
try:
    FONT = ImageFont.truetype("DejaVuSans-Bold.ttf", 18)
    FONT_S = ImageFont.truetype("DejaVuSans.ttf", 14)
except OSError:
    FONT = FONT_S = ImageFont.load_default()


def render_png():
    with S.lock:
        img, seq, det, det_seq = S.frame, S.frame_seq, S.det, S.det_seq
        paused = not S.streaming
        own_det = S.recent_dets.get(S.frame_fno) if S.fast and S.frame_fno is not None else None
        own_bg = S.bg_by_frame.get(S.frame_fno) if S.fast and S.frame_fno is not None else None
        key = (seq, det["frame"] if det else None, paused, own_det is not None, own_bg is not None)
        if key == S.png_seq:
            return S.png
    if img is None:
        return b""
    big = Image.fromarray(img, mode="L").resize((160 * SCALE, 120 * SCALE), Image.NEAREST).convert("RGB")
    d = ImageDraw.Draw(big)
    d.line([(LINE_X * SCALE, 0), (LINE_X * SCALE, 120 * SCALE)], fill=(255, 40, 40), width=3)
    if paused:
        d.rectangle([0, 120 * SCALE - 30, 640, 120 * SCALE], fill=(0, 0, 0))
        d.text((8, 120 * SCALE - 26), "IMAGE PAUSED - orange boxes are LIVE, drawn on this OLD image",
               fill=(255, 170, 40), font=FONT)
    # Streaming: only boxes that belong to this frame (fast preview: matched by
    # the board frame number). Paused: the latest boxes, in orange.
    if S.fast and not paused:
        boxes = own_det["boxes"] if own_det else []
    else:
        boxes = det["boxes"] if det is not None and (paused or det_seq >= seq - 1) else []
    if own_bg and not paused:              # boxes the background gate dropped on this frame
        for x0, y0, x1, y1, fg, drop in own_bg["boxes"]:
            if not drop:
                continue
            r = [x0 * SCALE, y0 * SCALE, x1 * SCALE, y1 * SCALE]
            for k in range(r[0], r[2], 12):     # dashed outline
                d.line([(k, r[1]), (min(k + 6, r[2]), r[1])], fill=(255, 60, 60), width=2)
                d.line([(k, r[3]), (min(k + 6, r[2]), r[3])], fill=(255, 60, 60), width=2)
            for k in range(r[1], r[3], 12):
                d.line([(r[0], k), (r[0], min(k + 6, r[3]))], fill=(255, 60, 60), width=2)
                d.line([(r[2], k), (r[2], min(k + 6, r[3]))], fill=(255, 60, 60), width=2)
            d.text((r[0] + 4, r[3] - 16), "bg" if fg == 255 else f"bg {fg}%", fill=(255, 90, 90), font=FONT_S)
    if det is not None:
        for b in boxes:
            r = [b["x0"] * SCALE, b["y0"] * SCALE, b["x1"] * SCALE, b["y1"] * SCALE]
            col = (255, 150, 30) if paused else (40, 255, 80)   # orange: not this image's boxes
            d.rectangle(r, outline=col, width=3)
            d.text((r[0] + 4, r[1] + 2), f"{b['score']}%", fill=col, font=FONT_S)
        txt = f"in {det['in']}   out {det['out']}   visible {det['visible']}"
        d.rectangle([0, 0, 330, 28], fill=(0, 0, 0))
        d.text((8, 4), txt, fill=(255, 255, 255), font=FONT)
    out = io.BytesIO()
    big.save(out, format="PNG")
    with S.lock:
        S.png, S.png_seq = out.getvalue(), key
    return S.png


def state_json():
    with S.lock:
        img = S.frame
        st = {
            "seq": S.frame_seq,
            "time": time.strftime("%H:%M:%S", time.localtime(S.frame_t)) if S.frame_t else "-",
            "age": round(time.time() - S.frame_t, 1) if S.frame_t else None,
            "mean": round(float(img.mean()), 1) if img is not None else None,
            "fps": round(S.fps, 2),
            "board_fps": round(S.board_fps, 2),
            "stream_on": S.stream_on, "streaming": S.streaming,
            "reset_seen": (time.strftime("%H:%M:%S", time.localtime(S.reset_seen_t))
                           if S.reset_seen_t else None),
            "reset_pending": S.cmd_reset,
            "calib_pending": S.cmd_calib,
            "calib_seen": (time.strftime("%H:%M:%S", time.localtime(S.calib_seen_t))
                           if S.calib_seen_t else None),
            "bg": S.bg and {k: S.bg[k] for k in ("state", "changed", "g_ncc", "mean", "mean_bg",
                                                  "kept", "drop")},
            "bg_event": (S.bg_event and [time.strftime("%H:%M:%S", time.localtime(S.bg_event[0])),
                                         S.bg_event[1]]),
            "fw_cfg": S.fw_cfg,
            "fast": S.fast, "spis_tune": S.spis_tune, "fw_stats": S.fw_stats,
            "frame_fno": S.frame_fno,
            "spis": S.spis_status, "uart": S.uart_status,
            "board_frame": S.det["frame"] if S.det else None,
            "in": S.det["in"] if S.det else None, "out": S.det["out"] if S.det else None,
            "visible": S.det["visible"] if S.det else None,
            "dets": S.det["dets"] if S.det else None,
            "session": str(S.session.relative_to(ROOT)) if S.session else None,
            "recent_clips": S.recent_clips[:10],
            "clip": S.clip and {"dir": str(S.clip["dir"].relative_to(ROOT)), "name": S.clip["dir"].name,
                                "frames": S.clip["frames"],
                                "seconds": round(time.time() - S.clip["start"], 1)},
        }
    return json.dumps(st).encode()


PAGE = (Path(__file__).resolve().parent / "live_web.html")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):   # keep the console quiet
        pass

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/state.json":
            self.send(200, state_json(), "application/json")
        elif path == "/frame.png":
            png = render_png()
            self.send(200 if png else 503, png or b"no frame yet", "image/png" if png else "text/plain")
        else:
            self.send(404, b"not found", "text/plain")

    def do_POST(self):
        if self.path.startswith("/clip/start"):
            from urllib.parse import parse_qs, urlparse
            place = parse_qs(urlparse(self.path).query).get("place", ["clip"])[0]
            S.stop_clip()
            print(f"Clip recording to {S.start_clip(place)}")
            self.send(200, b"ok", "text/plain")
        elif self.path.startswith("/clip/delete"):
            from urllib.parse import parse_qs, urlparse
            name = parse_qs(urlparse(self.path).query).get("name", [""])[0]
            ok = bool(name) and S.delete_clip(name)
            self.send(200 if ok else 404, b"ok" if ok else b"no such clip", "text/plain")
        elif self.path == "/clip/stop":
            c = S.stop_clip()
            if c:
                print(f"Clip saved: {c['dir']} ({c['frames']} frames)")
            self.send(200, b"ok", "text/plain")
        elif self.path == "/reset_counts":
            S.cmd_reset = True
            self.send(200, b"ok", "text/plain")
        elif self.path == "/calib_bg":
            S.cmd_calib = True
            self.send(200, b"ok", "text/plain")
        elif self.path.startswith("/preview/"):
            S.stream_on = self.path.endswith("/on")
            self.send(200, b"ok", "text/plain")
        else:
            self.send(404, b"not found", "text/plain")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sdk", default=default_sdk(), help=SDK_HELP)
    ap.add_argument("-p", default=None, help="FTDI URL, e.g. ftdi://ftdi:4232hp/2 (default: found by the SDK)")
    ap.add_argument("--freq", type=float, default=10e6, help="SPI clock in Hz")
    ap.add_argument("--uart", default=FAST.UART_URL,
                    help="board UART: pyftdi URL (default, needed next to SPIS without sudo) or /dev/tty...")
    ap.add_argument("--no-spis-wait", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--no-uart", action="store_true", help="preview only (stream mode)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 = reachable from other machines")
    ap.add_argument("--legacy-spis", action="store_true",
                    help="use the vendor handshake (board waits for each download)")
    ap.add_argument("--fps", type=int, default=0, help="set the camera frame rate at start (EG_CMD_SET_FPS)")
    ap.add_argument("--clips-subset", default="aidge_15fps",
                    help="clips go to dataset/clips/<this>/ (model_fps, default %(default)s)")
    args = ap.parse_args()
    set_clip_subset("".join(c if c.isalnum() or c in "-_" else "_" for c in args.clips_subset))
    check_sdk(args.sdk)

    spis = threading.Thread(target=spis_loop, args=(args,), daemon=True)
    spis.start()
    if args.no_uart:
        S.uart_status = "disabled (--no-uart)"
    else:
        threading.Thread(target=uart_loop, args=(args,), daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"EdgeGuard live viewer on http://{args.host}:{args.port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STOP.set()
        spis.join(timeout=3)     # writes MSG_NO_STREAMING so the board runs freely
        S.close_session()
        print("stopped")


if __name__ == "__main__":
    main()
