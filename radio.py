#!/usr/bin/env python3
"""
SDR1 - pocket scanner for Pi Zero + RTL-SDR Blog V4

Press a button  -> tunes its first station, audio out the speaker
Press it again  -> next station on that button
Press after the last one -> stops (silence)
Volume buttons  -> change volume and show a level bar for a couple of seconds
OLED shows: frequency, station name, an icon, and live audio bars.

Pipeline:  rtl_fm  ->  this script (FFT for the bars)  ->  aplay
"""

import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFont

# ----------------------------------------------------------------------------
# CONFIG - tweak these
# ----------------------------------------------------------------------------
# One entry per button. pin = BCM GPIO number (not header pin).
# idle = icon on the home screen. Each station is (MHz, name, mode, icon).
# mode: "am" or "nfm". Pressing the button steps through the stations in order.
BUTTONS = [
    dict(pin=17, idle="tower", stations=[
        ("128.250", "SCOTT TOWER",    "am",  "tower"),
        ("133.150", "KC CENTER",      "am",  "radar"),
        ("125.200", "SCOTT APPROACH", "am",  "landing"),
    ]),
    dict(pin=27, idle="plane", stations=[
        ("132.125", "STL APPROACH",   "am",  "plane"),
        ("118.500", "STL TOWER",      "am",  "arch"),
        ("119.150", "STL DEPARTURE",  "am",  "takeoff"),
    ]),
    dict(pin=22, idle="atis", stations=[
        ("128.700", "SCOTT ATIS",     "am",  "atis"),
        ("125.025", "STL ATIS",       "am",  "speaker"),
        ("256.700", "SCOTT UHF ATIS", "am",  "antenna"),
    ]),
    dict(pin=23, idle="train", stations=[
        ("160.500", "TRRA DISPATCH",  "nfm", "headset"),
        ("160.770", "A&S ROAD",       "nfm", "train"),
        ("160.470", "UP DUPO YARD",   "nfm", "yard"),
    ]),
    dict(pin=24, idle="weather", stations=[
        ("162.550", "NOAA WEATHER",   "nfm", "weather"),
    ]),
]

RTL_FM = "rtl_fm"          # full path if it isn't on PATH, e.g. /usr/local/bin/rtl_fm
GAIN = None                # None = tuner auto-gain; or a number like 30 (dB)
SQUELCH = 0                # 0 = open (hiss between calls). Try ~50 and adjust to quiet the hiss.
AUDIO_DEVICE = None        # None = ALSA default; or e.g. "plughw:1,0" (see `aplay -l`)
SAMPLE_RATE = 24000        # audio rate out of rtl_fm
LOG_FILE = os.path.expanduser("~/SDR1/rtl_fm.log")

# Volume buttons (BCM GPIO numbers, not header pins)
VOL_UP_PIN = 6             # header pin 31
VOL_DOWN_PIN = 5           # header pin 29
VOL_STEP = 5               # percent per press
MIXER_CARD = None          # None = default ALSA card (matches aplay when AUDIO_DEVICE is None).
                           # If you set AUDIO_DEVICE = "plughw:1,0", set this to 1.
MIXER_CONTROL = "PCM"      # check yours with: amixer scontrols
VOL_SHOW_SECS = 2.0        # how long the volume bar stays on screen


OLED_ADDRESS = 0x3C
OLED_ROTATE = 0            # 2 = upside down
FPS = 15

# Bar scaling (dB). Raise FLOOR if idle noise makes the bars jump; lower CEIL if bars are too short.
DB_FLOOR = 30
DB_CEIL = 75

# ----------------------------------------------------------------------------
# DISPLAY LAYOUT
# ----------------------------------------------------------------------------
W, H = 128, 64
CHUNK = 1024                       # samples per FFT frame
CHUNK_BYTES = CHUNK * 2            # 16-bit mono
NBARS = 32                         # 32 bars x 4 px = 128 px
BAR_BASE = 63                      # bottom row of bars
BAR_MAX_H = 27                     # tallest bar in px

FONT_DIR = "/usr/share/fonts/truetype/dejavu/"


def load_font(name, size):
    try:
        return ImageFont.truetype(FONT_DIR + name, size)
    except OSError:
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()


FONT_BIG = load_font("DejaVuSansMono-Bold.ttf", 16)
FONT_MED = load_font("DejaVuSans.ttf", 11)
FONT_SMALL = load_font("DejaVuSans.ttf", 9)
FONT_NAME_10 = load_font("DejaVuSans.ttf", 10)


# ----------------------------------------------------------------------------
# ICONS (24x24, drawn at offset ox, oy)
# ----------------------------------------------------------------------------
def _sym(points):
    """Mirror a right-half outline (x from 12 up) into a full symmetric polygon."""
    return points + [(24 - x, y) for x, y in reversed(points)]


def icon_plane(d, ox, oy):
    right = [(12, 0), (14, 3), (14, 9), (23, 15), (23, 17), (14, 14),
             (14, 19), (18, 22), (18, 23), (12, 21)]
    d.polygon([(ox + x, oy + y) for x, y in _sym(right)], fill=1)


def icon_tower(d, ox, oy):
    d.line((ox + 12, oy, ox + 12, oy + 4), fill=1)
    d.polygon([(ox + 2, oy + 5), (ox + 22, oy + 5), (ox + 18, oy + 11), (ox + 6, oy + 11)], fill=1)
    d.rectangle((ox + 5, oy + 6, ox + 19, oy + 8), fill=0)          # cab windows
    d.rectangle((ox + 10, oy + 11, ox + 14, oy + 22), fill=1)       # shaft
    d.rectangle((ox + 6, oy + 22, ox + 18, oy + 23), fill=1)        # base


def icon_atis(d, ox, oy):
    d.rounded_rectangle((ox + 1, oy + 2, ox + 22, oy + 16), radius=3, outline=1)
    d.polygon([(ox + 5, oy + 16), (ox + 5, oy + 21), (ox + 10, oy + 16)], fill=1)
    d.line((ox + 5, oy + 6, ox + 18, oy + 6), fill=1)
    d.line((ox + 5, oy + 9, ox + 18, oy + 9), fill=1)
    d.line((ox + 5, oy + 12, ox + 13, oy + 12), fill=1)


def icon_train(d, ox, oy):
    d.rounded_rectangle((ox + 4, oy + 1, ox + 19, oy + 19), radius=3, outline=1)
    d.rectangle((ox + 7, oy + 4, ox + 16, oy + 10), outline=1)
    d.ellipse((ox + 7, oy + 13, ox + 9, oy + 15), fill=1)
    d.ellipse((ox + 14, oy + 13, ox + 16, oy + 15), fill=1)
    d.line((ox + 8, oy + 20, ox + 5, oy + 23), fill=1)              # rails
    d.line((ox + 15, oy + 20, ox + 18, oy + 23), fill=1)
    d.line((ox + 2, oy + 23, ox + 21, oy + 23), fill=1)


def icon_weather(d, ox, oy):
    d.ellipse((ox + 1, oy + 9, ox + 11, oy + 19), fill=1)
    d.ellipse((ox + 6, oy + 3, ox + 18, oy + 15), fill=1)
    d.ellipse((ox + 13, oy + 8, ox + 23, oy + 18), fill=1)
    d.rectangle((ox + 6, oy + 14, ox + 18, oy + 19), fill=1)
    bolt = [(14, 8), (9, 15), (12, 15), (10, 23), (17, 13), (13, 13)]
    d.polygon([(ox + x, oy + y) for x, y in bolt], fill=0, outline=1)


def icon_radar(d, ox, oy):
    d.ellipse((ox + 1, oy + 1, ox + 23, oy + 23), outline=1)
    d.ellipse((ox + 7, oy + 7, ox + 17, oy + 17), outline=1)
    d.line((ox + 12, oy + 12, ox + 20, oy + 4), fill=1, width=2)    # sweep
    d.rectangle((ox + 5, oy + 14, ox + 6, oy + 15), fill=1)         # blip


def icon_landing(d, ox, oy):
    right = [(12, 0), (14, 3), (14, 9), (23, 15), (23, 17), (14, 14),
             (14, 19), (18, 22), (18, 23), (12, 21)]
    # same airplane, smaller and nose down, above a runway
    d.polygon([(ox + 3 + x * 3 // 4, oy + 17 - y * 3 // 4) for x, y in _sym(right)], fill=1)
    d.line((ox, oy + 21, ox + 23, oy + 21), fill=1)
    for x in (1, 7, 13, 19):
        d.line((ox + x, oy + 23, ox + x + 3, oy + 23), fill=1)


def icon_arch(d, ox, oy):
    d.arc((ox + 3, oy + 1, ox + 21, oy + 43), 180, 360, fill=1, width=3)
    d.line((ox, oy + 23, ox + 23, oy + 23), fill=1)


def icon_takeoff(d, ox, oy):
    d.polygon([(ox + x, oy + y) for x, y in
               [(1, 11), (4, 10), (7, 13), (12, 11), (6, 3), (9, 2), (17, 9),
                (21, 7), (23, 9), (22, 11), (6, 18)]], fill=1)
    d.line((ox, oy + 22, ox + 23, oy + 22), fill=1)


def icon_speaker(d, ox, oy):
    d.rectangle((ox + 1, oy + 8, ox + 5, oy + 16), fill=1)
    d.polygon([(ox + 5, oy + 8), (ox + 12, oy + 2), (ox + 12, oy + 22), (ox + 5, oy + 16)], fill=1)
    d.arc((ox + 8, oy + 7, ox + 18, oy + 17), 300, 60, fill=1)
    d.arc((ox + 6, oy + 3, ox + 22, oy + 21), 305, 55, fill=1)


def icon_antenna(d, ox, oy):
    d.line((ox + 12, oy + 8, ox + 6, oy + 23), fill=1)
    d.line((ox + 12, oy + 8, ox + 18, oy + 23), fill=1)
    d.line((ox + 9, oy + 16, ox + 15, oy + 16), fill=1)
    d.ellipse((ox + 10, oy + 5, ox + 14, oy + 9), fill=1)
    for r in (6, 10):
        box = (ox + 12 - r, oy + 7 - r, ox + 12 + r, oy + 7 + r)
        d.arc(box, 145, 215, fill=1)
        d.arc(box, 325, 35, fill=1)


def icon_headset(d, ox, oy):
    d.arc((ox + 3, oy + 1, ox + 21, oy + 21), 180, 360, fill=1, width=2)
    d.rectangle((ox + 2, oy + 10, ox + 6, oy + 18), fill=1)
    d.rectangle((ox + 18, oy + 10, ox + 22, oy + 18), fill=1)
    d.line((ox + 20, oy + 19, ox + 17, oy + 21), fill=1)            # mic boom
    d.rectangle((ox + 11, oy + 20, ox + 16, oy + 22), fill=1)


def icon_yard(d, ox, oy):
    d.rectangle((ox + 1, oy + 4, ox + 22, oy + 16), outline=1)      # boxcar
    d.rectangle((ox + 8, oy + 7, ox + 15, oy + 16), outline=1)      # door
    for x in (3, 8, 13, 18):
        d.ellipse((ox + x, oy + 17, ox + x + 3, oy + 20), fill=1)
    d.line((ox, oy + 22, ox + 23, oy + 22), fill=1)


ICONS = dict(plane=icon_plane, tower=icon_tower, atis=icon_atis,
             train=icon_train, weather=icon_weather, radar=icon_radar,
             landing=icon_landing, arch=icon_arch, takeoff=icon_takeoff,
             speaker=icon_speaker, antenna=icon_antenna,
             headset=icon_headset, yard=icon_yard)


# ----------------------------------------------------------------------------
# SCREENS
# ----------------------------------------------------------------------------
def new_canvas():
    img = Image.new("1", (W, H), 0)
    return img, ImageDraw.Draw(img)


def fit_font(d, text, max_w):
    """Largest font that keeps a long station name on the screen."""
    for font in (FONT_MED, FONT_NAME_10, FONT_SMALL):
        if d.textlength(text, font=font) <= max_w:
            return font
    return FONT_SMALL


def draw_header(d, st, pos, count):
    mhz, name, _mode, icon = st
    ICONS[icon](d, 2, 3)
    d.text((32, -1), mhz, font=FONT_BIG, fill=1)
    x = 32 + d.textlength(mhz, font=FONT_BIG) + 2
    d.text((x, 6), "MHz", font=FONT_SMALL, fill=1)
    d.text((31, 17), name, font=fit_font(d, name, W - 31), fill=1)
    if count > 1:                       # dots on the right: which station of how many
        for i in range(count):
            y = 2 + i * 5
            if i == pos:
                d.rectangle((125, y, 127, y + 2), fill=1)
            else:
                d.point((126, y + 1), fill=1)
    d.line((0, 31, W - 1, 31), fill=1)


def draw_bars(d, levels, peaks):
    for i in range(NBARS):
        x = i * 4
        h = int(round(levels[i] * BAR_MAX_H))
        if h < 1:
            h = 1
        d.rectangle((x, BAR_BASE - h + 1, x + 2, BAR_BASE), fill=1)
        ph = int(round(peaks[i] * BAR_MAX_H))
        if ph > h + 1:
            d.line((x, BAR_BASE - ph, x + 2, BAR_BASE - ph), fill=1)


def render_station(btn, pos, levels, peaks, tuning=False):
    img, d = new_canvas()
    stations = BUTTONS[btn]["stations"]
    draw_header(d, stations[pos], pos, len(stations))
    if tuning:
        d.text((34, 42), "Tuning...", font=FONT_MED, fill=1)
    else:
        draw_bars(d, levels, peaks)
    return img


def render_idle():
    img, d = new_canvas()
    d.text((20, -1), "SDR1 RADIO", font=FONT_BIG, fill=1)
    d.text((26, 18), "Press a button", font=FONT_MED, fill=1)
    n = len(BUTTONS)
    gap = (W - n * 24) // (n + 1)
    for i, b in enumerate(BUTTONS):
        ICONS[b["idle"]](d, gap + i * (24 + gap), 38)
    return img


def draw_volume(img, percent):
    """Cover the bottom half with a volume bar; the header stays visible."""
    d = ImageDraw.Draw(img)
    d.rectangle((0, 32, W - 1, H - 1), fill=0)
    label = "VOLUME ?" if percent is None else f"VOLUME {percent}%"
    d.text(((W - d.textlength(label, font=FONT_MED)) / 2, 34), label, font=FONT_MED, fill=1)
    d.rectangle((8, 50, 119, 61), outline=1)
    if percent:
        d.rectangle((10, 52, 10 + round(percent * 107 / 100), 59), fill=1)


def render_message(line1, line2=""):
    img, d = new_canvas()
    d.text((4, 10), line1, font=FONT_MED, fill=1)
    d.text((4, 28), line2, font=FONT_SMALL, fill=1)
    return img


# ----------------------------------------------------------------------------
# AUDIO ANALYSIS
# ----------------------------------------------------------------------------
_window = np.hanning(CHUNK).astype(np.float32)
_bin_hz = SAMPLE_RATE / CHUNK
_edges = np.geomspace(100 / _bin_hz, 4000 / _bin_hz, NBARS + 1)   # 100 Hz - 4 kHz, log spaced
_bands = [(int(_edges[i]), max(int(_edges[i + 1]), int(_edges[i]) + 1)) for i in range(NBARS)]


def chunk_to_levels(raw):
    s = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    spec = np.abs(np.fft.rfft(s * _window)) / (CHUNK / 4)
    out = np.empty(NBARS, dtype=np.float32)
    for i, (lo, hi) in enumerate(_bands):
        out[i] = spec[lo:hi].max()
    db = 20.0 * np.log10(out + 1.0)
    return np.clip((db - DB_FLOOR) / (DB_CEIL - DB_FLOOR), 0.0, 1.0)


# ----------------------------------------------------------------------------
# RADIO (rtl_fm -> python -> aplay)
# ----------------------------------------------------------------------------
class Radio:
    def __init__(self):
        self.rtl = None
        self.aplay = None
        self.thread = None
        self.stop_evt = threading.Event()
        self.last_chunk = None
        self.running = False

    def start(self, st):
        self.stop()
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        log = open(LOG_FILE, "ab")

        mhz, _name, mode, _icon = st
        rtl_mode = "fm" if mode == "nfm" else mode     # rtl_fm calls narrow FM "fm"
        rtl_cmd = [RTL_FM, "-f", mhz + "M", "-M", rtl_mode,
                   "-s", str(SAMPLE_RATE), "-r", str(SAMPLE_RATE), "-l", str(SQUELCH)]
        if rtl_mode == "fm":
            rtl_cmd += ["-E", "deemp"]
        if GAIN is not None:
            rtl_cmd += ["-g", str(GAIN)]
        rtl_cmd.append("-")

        aplay_cmd = ["aplay", "-q", "-t", "raw", "-f", "S16_LE",
                     "-r", str(SAMPLE_RATE), "-c", "1", "-B", "300000"]
        if AUDIO_DEVICE:
            aplay_cmd += ["-D", AUDIO_DEVICE]

        self.last_chunk = None
        self.stop_evt.clear()
        self.aplay = subprocess.Popen(aplay_cmd, stdin=subprocess.PIPE, stderr=log)
        self.rtl = subprocess.Popen(rtl_cmd, stdout=subprocess.PIPE, stderr=log)
        log.close()                  # the child processes keep their own handle
        self.running = True
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self):
        try:
            while not self.stop_evt.is_set():
                data = self.rtl.stdout.read(CHUNK_BYTES)
                if len(data) < CHUNK_BYTES:
                    break
                self.last_chunk = data
                self.aplay.stdin.write(data)
                self.aplay.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            pass
        finally:
            self.running = False

    def stop(self):
        self.stop_evt.set()
        for p in (self.rtl, self.aplay):
            if p is None:
                continue
            try:
                p.terminate()
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            except OSError:
                pass
        if self.thread is not None:
            self.thread.join(timeout=2)
        self.rtl = self.aplay = self.thread = None
        self.last_chunk = None
        self.running = False

# ----------------------------------------------------------------------------
# VOLUME (ALSA mixer on the USB audio adapter)
# ----------------------------------------------------------------------------
def change_volume(sign):
    """sign is "+" or "-". Returns the new volume percent, or None if unknown.
    Never raises, so a mixer problem can't crash the radio."""
    cmd = ["amixer"]
    if MIXER_CARD is not None:
        cmd += ["-c", str(MIXER_CARD)]
    cmd += ["sset", MIXER_CONTROL, f"{VOL_STEP}%{sign}"]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=2)
        if r.returncode != 0:
            print("Volume change failed:", r.stderr.decode(errors="ignore").strip(),
                  file=sys.stderr)
            return None
        found = re.search(r"\[(\d+)%\]", r.stdout.decode(errors="ignore"))
        return int(found.group(1)) if found else None
    except (OSError, subprocess.SubprocessError) as e:
        print("Volume change failed:", e, file=sys.stderr)
        return None


def next_selection(current, btn):
    """current is (button, station) or None. Returns the new one, None = silence."""
    if current is None or current[0] != btn:
        return (btn, 0)
    pos = current[1] + 1
    return (btn, pos) if pos < len(BUTTONS[btn]["stations"]) else None


# ----------------------------------------------------------------------------
# MAIN
# ----------------------------------------------------------------------------
def main():
    # Hardware imports live here so the drawing code can be tested on any computer.
    from gpiozero import Button
    from luma.core.interface.serial import i2c
    from luma.oled.device import ssd1306

    device = ssd1306(i2c(port=1, address=OLED_ADDRESS), width=W, height=H, rotate=OLED_ROTATE)
    radio = Radio()
    presses = queue.Queue()

    buttons = []
    for idx, cfg in enumerate(BUTTONS):
        b = Button(cfg["pin"], pull_up=True, bounce_time=0.05)
        b.when_pressed = lambda i=idx: presses.put(i)
        buttons.append(b)

    
    # ---- NEW: volume buttons ----
    vol_up = Button(VOL_UP_PIN, pull_up=True, bounce_time=0.05,
                    hold_time=0.3, hold_repeat=True)
    vol_down = Button(VOL_DOWN_PIN, pull_up=True, bounce_time=0.05,
                      hold_time=0.3, hold_repeat=True)
    vol = {"percent": None, "until": 0.0}     # shared with the main loop

    def on_volume(sign):
        vol["percent"] = change_volume(sign)
        vol["until"] = time.monotonic() + VOL_SHOW_SECS

    vol_up.when_pressed = lambda: on_volume("+")
    vol_up.when_held = lambda: on_volume("+")
    vol_down.when_pressed = lambda: on_volume("-")
    vol_down.when_held = lambda: on_volume("-")
    buttons += [vol_up, vol_down]      # keep references so they aren't garbage collected
    # ---- end volume buttons ----

    
    
    def shutdown(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)

    def show(img):
        if time.monotonic() < vol["until"]:
            draw_volume(img, vol["percent"])
        device.display(img)

    current = None          # (button, station) playing, or None
    levels = np.zeros(NBARS, dtype=np.float32)
    peaks = np.zeros(NBARS, dtype=np.float32)
    error_until = 0.0
    error_text = ("", "")
    frame = 1.0 / FPS

    device.display(render_idle())
    try:
        while True:
            t0 = time.time()

            # --- handle button presses (count every one, then tune once) ---
            target = current
            while True:
                try:
                    target = next_selection(target, presses.get_nowait())
                except queue.Empty:
                    break
            if target != current:
                levels[:] = 0
                peaks[:] = 0
                error_until = 0.0
                current = target
                if current is None:
                    radio.stop()
                else:
                    btn, pos = current
                    # show the new name right away, before the radio restarts
                    show(render_station(btn, pos, levels, peaks, tuning=True))
                    try:
                        radio.start(BUTTONS[btn]["stations"][pos])
                    except OSError as e:
                        radio.stop()
                        current = None
                        error_until = time.time() + 4
                        error_text = ("Start failed", str(e)[:24])

            # --- draw ---
            if current is not None and not radio.running:
                # rtl_fm died on us
                radio.stop()
                current = None
                error_until = time.time() + 5
                error_text = ("SDR error", "see rtl_fm.log")

            if current is None:
                if time.time() < error_until:
                    show(render_message(*error_text))
                else:
                    show(render_idle())
            else:
                chunk = radio.last_chunk
                if chunk is not None:
                    new = chunk_to_levels(chunk)
                    levels = np.where(new > levels, new, levels * 0.75 + new * 0.25)
                    peaks = np.maximum(peaks - 0.04, levels)
                show(render_station(*current, levels, peaks, tuning=chunk is None))

            time.sleep(max(0.0, frame - (time.time() - t0)))
    except KeyboardInterrupt:
        pass
    finally:
        radio.stop()
        device.clear()


if __name__ == "__main__":
    sys.exit(main())
