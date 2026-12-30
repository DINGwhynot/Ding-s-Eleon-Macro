"""Eleons macro. F1 start, F2 stop, F4 exit.
Install:  pip install mss numpy opencv-python pillow requests
"""
import configparser, ctypes, json, random, re, sys, threading, time, tkinter as tk
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
import cv2, mss, numpy as np, requests
from PIL import Image, ImageDraw, ImageSequence, ImageTk

HERE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
INI, GIF, ICO = HERE / "eleons.ini", HERE / "elgif.gif", HERE / "ico.ico"
U = ctypes.windll.user32
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)    # real pixel coordinates
except Exception:
    pass

SCAN = {"w": 0x11, "a": 0x1E, "s": 0x1F, "d": 0x20}
MOVE = {"w": (1, -1), "s": (1, 1), "a": (0, -1), "d": (0, 1)}    # (axis, sign)
OPPOSITE = {"w": "s", "s": "w", "a": "d", "d": "a"}
BUTTONS = ("b1", "b2", "b3")    # Run (red), Yes (blue), Continue (yellow)
FIELDS = [("webhook", "Discord webhook URL", ""), ("discordid", "Discord user ID", ""),
          ("b1", "Run", ""), ("b2", "Yes", ""), ("b3", "Continue", ""),
          ("markcol", "! mark colour", "0xF58520"), ("stardelay", "Delay after star (ms)", "700"),
          ("golddelay", "Extra wait: legendary (ms)", "4000"),
          ("glide", "Mouse glide time (ms)", "400"),
          ("clickgap", "Wait after each click (ms)", "1500"),
          ("probe", "Grass look-ahead (px)", "90"), ("wander", "Max wander (ms)", "4000")]
PICKS = ("b1", "b2", "b3", "markcol")


# ---------- Windows helpers ----------
def roblox():
    return U.FindWindowW(None, "Roblox")

def focused():
    return U.GetForegroundWindow() == roblox() != 0

def client_rect():
    hwnd, r, p = roblox(), wintypes.RECT(), wintypes.POINT()
    if not hwnd:
        return None
    U.GetClientRect(hwnd, ctypes.byref(r))
    U.ClientToScreen(hwnd, ctypes.byref(p))
    if r.right <= 0 or r.bottom <= 0:
        return None
    return {"left": p.x, "top": p.y, "width": r.right, "height": r.bottom}

def key(k, down):
    U.keybd_event(0, SCAN[k], 8 if down else 10, 0)    # scan codes

def pressed(vk):
    return bool(U.GetAsyncKeyState(vk) & 0x8000)

def cursor():
    p = wintypes.POINT()
    U.GetCursorPos(ctypes.byref(p))
    return p.x, p.y

def click(x, y, glide=0.4):
    """Glides the cursor to the spot, settles, then clicks."""
    rect = client_rect()
    if not rect or not focused():
        return
    (sx, sy), tx, ty = cursor(), rect["left"] + x, rect["top"] + y
    start = time.time()
    while True:
        t = min(1.0, (time.time() - start) / max(glide, 0.01))
        ease = t * t * (3 - 2 * t)    # gentle start and stop
        U.SetCursorPos(round(sx + (tx - sx) * ease), round(sy + (ty - sy) * ease))
        U.mouse_event(1, 0, 0, 0, 0)    # lets Roblox see the movement
        if t >= 1:
            break
        time.sleep(0.01)
    U.mouse_event(1, 1, 0, 0, 0)    # nudge so Roblox registers the hover
    time.sleep(0.15)
    if focused():
        U.mouse_event(2, 0, 0, 0, 0)
        time.sleep(0.08)
        U.mouse_event(4, 0, 0, 0, 0)


# ---------- Detection (frames are BGR arrays) ----------
def channels(img):
    a = img.astype(np.int16)
    return a[..., 2], a[..., 1], a[..., 0]

def near(img, rgb, vary):
    ref = np.array([rgb & 255, rgb >> 8 & 255, rgb >> 16 & 255])
    lo, hi = np.clip(ref - vary, 0, 255), np.clip(ref + vary, 0, 255)
    return cv2.inRange(img, lo.astype(np.uint8), hi.astype(np.uint8))

def middle(img):
    h, w = img.shape[:2]
    return img[int(h * .25):int(h * .75):3, int(w * .35):int(w * .65):3]

def dark_screen(img):
    h, w = img.shape[:2]
    pts = [(.05, .15), (.5, .08), (.95, .15), (.05, .5), (.95, .5), (.05, .85), (.5, .92), (.95, .85)]
    return sum(img[int(h * y), int(w * x)].max() < 40 for x, y in pts) >= 7

def plain_background(img):
    """A star screen has smooth sides; dark night scenery is full of edges."""
    h, w = img.shape[:2]
    rows = img[int(h * .1):int(h * .9)]
    sides = np.hstack([rows[:, :int(w * .2)], rows[:, int(w * .8):]]).astype(np.int16)
    base = sides[:-3, :-3]
    change = (np.abs(base - sides[:-3, 3:]) + np.abs(base - sides[3:, :-3])).sum(axis=2)
    # a star screen also hides the team bar along the bottom; the normal game shows it
    bar = img[int(h * .88):int(h * .98), int(w * .25):int(w * .8)]
    return (change >= 30).mean() < .065 and (bar.max(axis=2) > 170).mean() < .004

def button_at(img, name, x, y):
    """Is a button of the right colour family around this point? Works at any resolution."""
    s = max(1.0, img.shape[0] / 1080)
    box = img[max(0, int(y - 60 * s)):int(y + 60 * s), max(0, int(x - 90 * s)):int(x + 90 * s)]
    if not box.size:
        return False
    r, g, b = channels(box)
    if name == "b1":
        hit = (r >= 120) & (r * 5 > g * 7) & (r * 5 > b * 6)    # night light washes the red out
    elif name == "b2":
        hit = (b >= 200) & (b > r + 80) & (g >= 130)
    else:
        hit = (r >= 220) & (g >= 200) & (b <= 140)
    return hit.mean() > .11

def has_content(img):
    return (middle(img).max(axis=2) >= 40).mean() > .04

def star_type(img):
    if not (dark_screen(img) and plain_background(img)):
        return ""
    m = middle(img)
    r, g, b = channels(m)
    purple = (b > 90) & (r > g + 20) & (b > g + 45)
    magenta = (((r > 110) & (b > 90) & (r > g + 35) & (b > g + 25)) | purple).mean()
    cyan = ((g > 120) & (b > 110) & (g > r + 40) & (b > r + 40)).mean()
    gold = ((r >= 170) & (g >= 130) & (b <= 120) & (r > g + 20) & (g > b + 50)).mean()    # orange-gold
    frac = lambda rgb, v: near(m, rgb, v).mean() / 255
    if gold > .015:
        return "gold"
    if magenta > .008 or (magenta > 0 and cyan > .015):
        return "other"
    if frac(0x0083E2, 12) > .08 and frac(0x2BD0FF, 12) > .03:
        return "blue"
    if frac(0x4E4E4E, 8) > .05 and frac(0xBCBCBC, 10) > .015:
        return "grey"
    return ""

def blade_mask(img):
    """Grass is busy with blade edges; floor is smooth."""
    a = img.astype(np.int16)
    base = a[:-3, :-3]
    change = (np.abs(base - a[:-3, 3:]) + np.abs(base - a[3:, :-3])).sum(axis=2)
    r, g, b = channels(base)
    top = np.maximum(g, b)
    saturation = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[:-3, :-3, 1]
    colour = (g > r + 14) | ((b > r + 20) & (b <= 170))    # bright lavender is paving, not blades
    strong = (change >= 30) & (top >= 25) & ((b >= 20) | (g >= 100))    # clear edges
    faint = (change >= 16) & (top >= 15) & (top <= 130) & (saturation >= 140) & (b >= 20)
    hard = (change >= 50) & (top >= 25)    # yellow-green leaves with almost no blue
    # soft edges need some blue (streaky forest floor is almost pure green); hard ones do not
    # dark greyish leaves: barely any colour, so go by their edges and blue content
    grey = ((change >= 30) & (top >= 20) & (np.maximum(top, r) <= 130)
            & (b >= 20) & (r <= g + 10))
    # leaves over bare brown soil: count the edge from either side of it
    rf, gf, bf = channels(img)
    leaf = (gf > rf + 14) & (gf <= 150)
    soil = (rf > gf + 10) & (rf <= 170) & (bf <= 60)
    either = lambda m: m[:-3, :-3] | m[:-3, 3:] | m[3:, :-3]
    on_soil = (change >= 30) & either(leaf) & either(soil)
    mask = (colour & (strong | faint | hard)) | grey | on_soil
    deep = (change >= 12) & (top <= 35) & (g > r + 6)    # leaves in very deep shade
    mask = mask | deep
    # painted floor: olive, with nearly as much red as green (leaves have much less)
    olive = (r > g * 0.6) & (g < 150) & (b < 80) & (g > r)
    mask = mask & ~olive
    # fallen leaves on bright, open floor: there, only pale blades count as grass
    rf, gf, bf = channels(img)
    floor = (change < 16) & (gf[:-3, :-3] >= 105) & (bf[:-3, :-3] >= 40)
    open_floor = cv2.boxFilter(floor.astype(np.float32), -1, (97, 97)) > 0.1
    pale = (gf >= 165) & (bf >= 95)
    return mask & (~open_floor | either(pale))

def grass_scores(img, probe):
    """Score out of 9 per direction, near and far, computed in one pass."""
    h, w = img.shape[:2]
    reach = int(probe * 1.5) + 28
    x0, y0 = max(0, w // 2 - reach), max(0, h // 2 - reach)
    mask = blade_mask(img[y0:h // 2 + reach, x0:w // 2 + reach])
    out = {}
    for d, (axis, sign) in MOVE.items():
        scores = []
        for dist in (probe, round(probe * 1.5)):
            c = [w // 2, h // 2]
            c[axis] += sign * dist
            patch = mask[max(0, c[1] - 24 - y0):max(0, c[1] + 25 - y0),
                         max(0, c[0] - 24 - x0):max(0, c[0] + 25 - x0)]
            scores.append(min(9, round(30 * float(patch.mean()))) if patch.size else 0)
        out[d] = scores
    return out

def find_mark(img, rgb):
    """The ! is a tall narrow bar with a small dot just below it."""
    h, w = img.shape[:2]
    x0, y0 = int(w * .15), int(h * .15)
    mask = near(img[y0:int(h * .82), x0:int(w * .85)], rgb, 28)
    n, labels, stats, mids = cv2.connectedComponentsWithStats(mask)
    if n > 300:
        return None
    for i in range(1, n):
        x, y, bw, bh, _ = stats[i]
        if not (6 <= bh <= 85 and 2 <= bw <= max(6, round(bh * .65))):
            continue
        part = labels[y:y + bh, x:x + bw] == i
        if part[bh // 5].sum() + 1 < part[bh - 1 - bh // 5].sum():
            continue
        for j in range(1, n):
            _, dy, dw, dh, _ = stats[j]
            gap = dy - (y + bh)
            if (1 <= gap <= max(6, min(24, round(bh * .75))) and 2 <= dh <= max(14, round(bh * .55))
                    and 2 <= dw <= bw + 4 and abs(mids[j][0] - mids[i][0]) <= 4):
                return int(mids[j][0]) + x0, int(mids[j][1]) + y0
    return None


class Stopped(Exception):
    pass


class Macro:
    def __init__(self):
        self.cfg, self.status, self.count = {}, "Idle", 0
        self.stop_flag, self.thread, self.held, self.since = threading.Event(), None, "", 0.0
        self.trail, self.started, self.local = [], 0.0, threading.local()
        self.own_window = None    # screen area of the macro window

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def number(self, name, default):
        v = self.cfg.get(name, "").strip()
        return int(v) if v.isdigit() else default

    def point(self, name):
        m = re.match(r"\s*(\d+)\s*,\s*(\d+)\s*$", self.cfg.get(name, ""))
        return (int(m[1]), int(m[2])) if m else None

    def grab(self, rect=None):
        if not hasattr(self.local, "sct"):
            self.local.sct = mss.MSS()    # one per thread
        rect = rect or client_rect()
        if not rect:
            raise Stopped("Roblox not found")
        img = np.asarray(self.local.sct.grab(rect))[..., :3].copy()
        if self.own_window:    # black out the macro's window so it is not read as scenery
            left, top, right, bottom = self.own_window
            x1, y1 = max(0, left - rect["left"]), max(0, top - rect["top"])
            x2, y2 = max(0, right - rect["left"]), max(0, bottom - rect["top"])
            img[y1:y2, x1:x2] = 0
        return img

    def sleep(self, seconds):
        if self.stop_flag.wait(seconds):
            raise Stopped("Stopped")

    def tap(self, name):
        click(*self.point(name), self.number("glide", 400) / 1000)

    # ----- movement -----
    def hold(self, d):
        if d == self.held:
            return
        if self.held:
            key(self.held, False)
            self.trail = (self.trail + [(self.held, time.time() - self.since)])[-60:]
        if d:
            key(d, True)
        self.held, self.since = d, time.time()

    def retrace(self, offset, last_dir):
        self.hold("")
        history, self.trail = self.trail or [(last_dir, .6)], []
        left = 4.0    # seconds to walk back at most
        while history and left > 0:
            d, seconds = history.pop()
            back, seconds = OPPOSITE[d], min(seconds, left)
            start, done = time.time(), False
            key(back, True)
            try:
                while time.time() - start < seconds and not done:
                    self.sleep(.04)
                    img = self.grab()
                    scores = grass_scores(img, self.number("probe", 90))
                    # stop only once there is solid grass to walk on, near and far
                    done = dark_screen(img) or any(min(s) >= 7 for s in scores.values())
            finally:
                key(back, False)
            spent = time.time() - start
            axis, sign = MOVE[back]
            offset[axis] += sign * spent * 1000
            left -= spent
            if done or spent < seconds:    # keep the unwalked part of this move
                if seconds - spent > .1:
                    history.append((d, seconds - spent))
                break
        self.trail = history    # if still lost, the next retrace carries on further back

    # ----- Discord -----
    def webhook(self, title, ping=False, colour=5814783, wait=False):
        url = self.cfg.get("webhook", "").strip()
        if "discord" not in url:
            return
        uid = re.sub(r"\D", "", self.cfg.get("discordid", ""))
        files = {}
        if ping and (rect := client_rect()):    # full monitor, kept in memory only
            with mss.MSS() as sct:
                cx, cy = rect["left"] + rect["width"] // 2, rect["top"] + rect["height"] // 2
                monitor = next((m for m in sct.monitors[1:] if 0 <= cx - m["left"] < m["width"]
                                and 0 <= cy - m["top"] < m["height"]), sct.monitors[1])
                shot = np.asarray(sct.grab(monitor))[..., :3]
            files["files[0]"] = ("screen.jpg", cv2.imencode(".jpg", shot)[1].tobytes())
        secs = int(time.time() - self.started) if self.started else 0
        embed = {"title": f"**STATUS: {title.upper()}**", "color": colour,
                 "description": f"**Runtime:** {secs // 3600:02}h {secs // 60 % 60:02}m {secs % 60:02}s\n"
                                f"**Encounters:** {self.count}",
                 "footer": {"text": "Eleons Macro"},
                 "timestamp": datetime.now(timezone.utc).isoformat()}
        if "files[0]" in files:
            embed["image"] = {"url": "attachment://screen.jpg"}
        if GIF.exists():
            files["files[1]"] = ("elgif.gif", GIF.read_bytes())
            embed["thumbnail"] = {"url": "attachment://elgif.gif"}
            embed["footer"]["icon_url"] = "attachment://elgif.gif"
        body = {"embeds": [embed]}
        if ping and uid:
            body.update(content=f"<@{uid}>", allowed_mentions={"users": [uid]})

        def send():
            try:
                if files:
                    res = requests.post(url, data={"payload_json": json.dumps(body)}, files=files, timeout=10)
                else:
                    res = requests.post(url, json=body, timeout=10)
                if not res.ok:
                    self.status = f"Discord error {res.status_code}"
                elif title == "Test ready":
                    self.status = "Test embed sent"
            except requests.RequestException:
                self.status = "Webhook failed, check the URL"
        if wait:
            send()
        else:
            threading.Thread(target=send, daemon=True).start()    # never blocks the macro

    # ----- encounters -----
    def stall(self, reason, ping=False):
        self.hold("")
        self.webhook(reason, ping, 15548997 if ping else 15105570)
        self.status = f"Stalling: {reason}. F2 to stop."
        while True:
            if rect := client_rect():
                click(rect["width"] // 2, rect["height"] // 2)
            self.sleep(10)

    def sees_button(self, name, tries=30):
        p = self.point(name)
        for _ in range(tries):
            if button_at(self.grab(), name, *p):
                return True
            self.sleep(.1)
        return False

    def press_button(self, name, previous):
        for attempt in range(6):
            if self.sees_button(name):
                break
            if attempt == 5:
                self.stall("A button was not found after 6 tries")
            self.status = "Button not seen, trying again in 5 seconds"
            self.sleep(5)
            if previous and not self.sees_button(name, 1) and self.sees_button(previous, 1):
                self.tap(previous)
        self.sleep(.4)    # let the button finish appearing
        self.tap(name)
        self.sleep(self.number("clickgap", 1500) / 1000)
        following = {"b1": "b2", "b2": "b3"}.get(name)
        if following and self.sees_button(following, 1):
            return    # the next button is up, so this click worked
        if self.sees_button(name, 3):    # still there after the wait: it did not register
            self.tap(name)
            self.sleep(self.number("clickgap", 1500) / 1000)

    def encounter(self):
        self.hold("")
        self.status = "Encounter, identifying..."
        began, light, star = time.time(), 0, ""
        while not star:
            self.sleep(.05)
            img = self.grab()
            star = star_type(img)
            waited = time.time() - began
            dark = dark_screen(img) and plain_background(img)
            light = 0 if dark else light + (waited > .5)
            if not star and (light >= 8 or (waited > 1.5 and not has_content(img))):
                return    # only the day changing
        # keep reading during the delay, so a star that only shows briefly is not lost
        reads, until = [star], time.time() + self.number("stardelay", 700) / 1000
        while time.time() < until:
            self.sleep(.05)
            if seen := star_type(self.grab()):
                reads.append(seen)
        rare = [r for r in reads if r in ("gold", "other")]
        pool = rare if len(rare) >= 2 else reads    # two rare sightings outweigh the rest
        star = max(set(pool), key=pool.count)
        self.count += 1
        # which tick box lets each star be run from ("other" is the blue/purple gradient)
        toggle = {"blue": "doskip", "gold": "skipgold", "other": "skippurple"}.get(star)
        if star == "grey" or (toggle and self.cfg.get(toggle) == "1"):
            if not all(self.point(b) for b in BUTTONS):
                self.stall("Run, Yes and Continue are not all set")
            label = {"gold": "Legendary", "other": "Mythic"}.get(star, star.title())
            self.status = f"{label} star: Run, Yes, Continue"
            if star == "gold":    # the legendary intro takes longer
                self.sleep(self.number("golddelay", 4000) / 1000)
            for name, previous in (("b1", None), ("b2", "b1"), ("b3", "b2")):
                self.press_button(name, previous)
        else:
            found = {"blue": "Blue star found", "gold": "Legendary star found", "other": "Mythic star found"}
            self.stall(found[star], True)
        for _ in range(120):
            self.sleep(.5)
            img = self.grab()
            # dark night scenery also has black edges, so check it really is the star screen
            if not (dark_screen(img) and plain_background(img)):
                break
        else:
            self.stall("The battle screen did not close", True)
        self.sleep(2)

    # ----- main loop -----
    def start(self):
        if not self.running:
            self.stop_flag.clear()
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def zoom(self):
        """Zoom all the way in, tilt the camera down, then zoom all the way out."""
        rect = client_rect()
        if not rect or not focused():
            return
        self.status = "Resetting camera"
        cx, cy = rect["left"] + rect["width"] // 2, rect["top"] + rect["height"] // 2

        def scroll(direction):    # 120 = in, -120 = out
            for _ in range(40):
                U.mouse_event(0x0800, 0, 0, direction, 0)
                self.sleep(0.03)
            self.sleep(0.4)

        U.SetCursorPos(cx, cy)
        scroll(120)

        U.mouse_event(0x0008, 0, 0, 0, 0)    # right button down
        try:
            self.sleep(0.1)
            for _ in range(50):
                U.mouse_event(0x0001, 0, 20, 0, 0)    # drag down a little
                self.sleep(0.01)
            self.sleep(0.1)
        finally:
            U.mouse_event(0x0010, 0, 0, 0, 0)    # always release, even if stopped

        U.SetCursorPos(cx, cy)
        scroll(-120)

    def run(self):
        try:
            if not roblox():
                raise Stopped("Roblox not found")
            U.SetForegroundWindow(roblox())
            self.sleep(.5)
            self.zoom()
            self.started = self.started or time.time()
            self.trail = []
            self.webhook("Session Start")
            self.walk()
        except Stopped as e:
            self.status = str(e)
        except Exception as e:
            self.status = f"Error: {e}"
        finally:
            self.hold("")
            for k in SCAN:
                key(k, False)

    def walk(self):
        offset, visits, cell = [0.0, 0.0], {}, None
        last = last_seen = time.time()    # last_seen: last encounter
        turn_at = ignore_until = chase_start = bad_until = 0.0
        last_dir, bad_dir, blocked, paused = "w", "", 0, False
        while True:
            self.sleep(.04)    # about 20 checks a second, leaves CPU for Roblox
            now = time.time()
            if self.held:
                axis, sign = MOVE[self.held]
                offset[axis] += sign * (now - last) * 1000
            last = now
            here = (round(offset[0] / 600), round(offset[1] / 600))
            if here != cell:
                cell, visits[here] = here, visits.get(here, 0) + 1
            if not focused():
                self.hold("")
                self.status = "Paused: click back into Roblox"
                if not paused:
                    self.webhook("Paused (Roblox inactive)", colour=16753920)
                paused = True
                self.sleep(.5)
                last_seen = time.time()    # paused time does not count
                continue
            paused = False

            img = self.grab()    # one picture per loop, used for everything
            if dark_screen(img) and plain_background(img):
                before = self.count
                self.encounter()
                last, turn_at, chase_start = time.time(), 0, 0
                if self.count > before:    # a real star, not just the day changing
                    last_seen = time.time()
                continue
            if now - last_seen > 120:    # nothing for 2 minutes: we may be stuck on a screen
                self.hold("")
                self.status = "No encounter for 2 minutes, pressing skip buttons"
                for name in BUTTONS:    # Run, Yes, Continue
                    if self.point(name):
                        self.tap(name)
                        self.sleep(self.number("clickgap", 1500) / 1000)
                last = last_seen = time.time()
                continue
            probe = self.number("probe", 90)
            scores = grass_scores(img, probe)
            ok = [d for d, s in scores.items() if min(s) >= 7]

            colour = self.cfg.get("markcol", "")
            mark = find_mark(img, int(colour, 0) if re.fullmatch(r"0x[0-9A-Fa-f]{6}", colour) else 0xF58520)
            if mark and now > ignore_until:
                h, w = img.shape[:2]
                dx, dy = mark[0] - w // 2, mark[1] - h // 2
                sides = [("d" if dx > 0 else "a", abs(dx)), ("s" if dy > 0 else "w", abs(dy))]
                sides.sort(key=lambda s: (s[0] == self.held and s[1] > 25, s[1]), reverse=True)
                target = next((d for d, _ in sides if d in ok), "")
                if target:
                    self.status = "Walking to !"
                    self.hold(target)
                    chase_start = chase_start or now
                    if now - chase_start > 10:
                        ignore_until, chase_start, turn_at = now + 5, 0, 0
                    continue
            chase_start = 0

            # partly out of the grass: head for the side that has it
            total = {d: sum(v) for d, v in scores.items()}    # out of 18
            inward = [d for d in total if total[d] >= 12 and total[OPPOSITE[d]] <= 6]
            if not ok and max(total.values()) >= 4:
                inward = list(total)
            if inward:
                self.status = "Moving into the grass"
                last_dir = max(inward, key=lambda d: (total[d], d == self.held))
                self.hold(last_dir)
                turn_at, blocked = now + 0.6, 0
                continue

            self.status = "Wandering in grass"
            leash = self.number("wander", 4000)
            if self.held:
                axis, sign = MOVE[self.held]
                if self.held in ok and now < turn_at and offset[axis] * sign <= leash:
                    continue
            choices = [d for d in ok if offset[MOVE[d][0]] * MOVE[d][1] < leash
                       and not (d == bad_dir and now < bad_until)] or ok
            if not choices:
                self.status = "Off the grass, retracing"
                bad_dir, bad_until = last_dir, now + 3
                self.retrace(offset, last_dir)
                blocked += 1
                if blocked > 10:
                    self.stall("Cannot find grass around the character", True)
                last = time.time()
                continue

            def cost(d):
                ahead = list(offset)
                ahead[MOVE[d][0]] += MOVE[d][1] * 900
                spot = (round(ahead[0] / 600), round(ahead[1] / 600))
                return visits.get(spot, 0) + 2 * (d == OPPOSITE[last_dir]) + random.random() * .9

            last_dir = min(choices, key=cost)
            self.hold(last_dir)
            turn_at, blocked = now + random.uniform(1, 2.2), 0


class App:
    def __init__(self):
        self.macro, self.keys, self.picking, self.debug_win = Macro(), {}, None, None
        ini = configparser.ConfigParser(interpolation=None)
        if INI.exists():
            raw = INI.read_bytes()    # AutoHotkey may have written UTF-16
            ini.read_string(raw.decode("utf-16" if raw[:2] == b"\xff\xfe" else "utf-8-sig", "replace"))
        saved = dict(ini["s"]) if ini.has_section("s") else {}

        root = self.root = tk.Tk()
        root.title("Eleons Macro")
        root.attributes("-topmost", True)
        if ICO.exists():
            root.iconbitmap(str(ICO))
        top = tk.Frame(root)
        top.grid(row=0, column=0, columnspan=3, sticky="ew")
        self.status = tk.Label(top, font=("Segoe UI", 13, "bold"), width=25, height=2, wraplength=270)
        self.status.grid(row=0, column=0)
        self.counter = tk.Label(top, font=("Segoe UI", 10, "bold"))
        self.counter.grid(row=1, column=0)
        self.frames, self.frame = [], 0
        if GIF.exists():
            mask = Image.new("L", (76, 76), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, 75, 75), fill=255)
            for f in ImageSequence.Iterator(Image.open(GIF)):
                pic = f.convert("RGBA").resize((76, 76))
                pic.putalpha(mask)
                self.frames.append(ImageTk.PhotoImage(pic))
        self.gif = tk.Label(top, text="" if self.frames else "No GIF")
        self.gif.grid(row=0, column=1, rowspan=2)
        tk.Label(top, text="@dingwhynot", font=("Segoe UI", 8, "bold")).grid(row=2, column=1)

        self.vars = {}
        for row, (name, label, default) in enumerate(FIELDS, 1):
            var = self.vars[name] = tk.StringVar(value=saved.get(name, default))
            tk.Label(root, text=label, anchor="w").grid(row=row, column=0, sticky="w", padx=6)
            # every value shares the webhook box's left edge and width; buttons share a column
            if name in PICKS:
                value = tk.Label(root, textvariable=var, anchor="w", width=20, padx=0)
                button = tk.Button(root, text="Set", width=5, command=lambda n=name: self.pick(n))
            else:
                value = tk.Entry(root, textvariable=var, width=20, show="*" if name == "webhook" else "")
                button = None
                if name == "webhook":
                    button = tk.Button(root, text="Show", width=5)
                    button.configure(command=lambda e=value, b=button: self.toggle_hidden(e, b))
            value.grid(row=row, column=1, sticky="ew", pady=1)
            if button:
                button.grid(row=row, column=2, sticky="ew", padx=(4, 6), pady=1)
        n = len(FIELDS)
        self.skip = tk.StringVar(value=saved.get("doskip", "1"))
        self.dark = tk.StringVar(value=saved.get("dark", "0"))
        self.skip_gold = tk.StringVar(value=saved.get("skipgold", "0"))
        self.skip_purple = tk.StringVar(value=saved.get("skippurple", "0"))
        self.debug = tk.StringVar(value="0")
        for i, (text, var, cmd) in enumerate([("Skip blue stars", self.skip, None),
                                              ("Skip legendary stars (gold)", self.skip_gold, None),
                                              ("Skip mythic stars (blue/purple)", self.skip_purple, None),
                                              ("Debug boxes", self.debug, None),
                                              ("Dark mode", self.dark, self.theme)]):
            tk.Checkbutton(root, text=text, variable=var, onvalue="1", offvalue="0",
                           command=cmd).grid(row=n + 1 + i, column=0, columnspan=3, sticky="w", padx=6)
        bar = tk.Frame(root)
        bar.grid(row=n + 6, column=0, columnspan=3, pady=6)
        for text, cmd in [("Start (F1)", self.start), ("Stop (F2)", self.macro.stop_flag.set),
                          ("Test webhook", self.test_webhook), ("Test movement", self.test_walk)]:
            tk.Button(bar, text=text, command=cmd).pack(side="left", padx=3)

        self.theme()
        root.update_idletasks()
        root.geometry(f"+{root.winfo_screenwidth() - root.winfo_reqwidth() - 20}+0")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()
        self.animate()
        root.mainloop()

    def toggle_hidden(self, entry, button):
        hidden = entry.cget("show") == ""    # currently visible, so hide it
        entry.configure(show="*" if hidden else "")
        button.configure(text="Show" if hidden else "Hide")

    def sync(self):
        self.macro.cfg = {k: v.get() for k, v in self.vars.items()}
        self.macro.cfg.update(doskip=self.skip.get(), dark=self.dark.get(),
                              skipgold=self.skip_gold.get(), skippurple=self.skip_purple.get())
        r = wintypes.RECT()
        hwnd = U.GetParent(self.root.winfo_id())
        shown = not U.IsIconic(hwnd) and U.GetWindowRect(hwnd, ctypes.byref(r))
        self.macro.own_window = (r.left, r.top, r.right, r.bottom) if shown else None

    def save(self):
        self.sync()
        ini = configparser.ConfigParser(interpolation=None)
        ini["s"] = self.macro.cfg
        with INI.open("w", encoding="utf-16") as f:
            ini.write(f)

    def theme(self):
        dark = self.dark.get() == "1"
        bg, fg, box = ("#1e1f22", "#e8e8e8", "#313338") if dark else ("#f0f0f0", "#000000", "#ffffff")

        def paint(w):
            kind = w.winfo_class()
            options = {"bg": box if kind in ("Entry", "Button") else bg}
            if kind not in ("Frame", "Tk"):
                options["fg"] = fg
            if kind == "Entry":
                options["insertbackground"] = fg
            if kind == "Checkbutton":
                options.update(selectcolor=box, activebackground=bg, activeforeground=fg)
            w.configure(**options)
            for child in w.winfo_children():
                paint(child)
        paint(self.root)
        self.root.update_idletasks()
        value = ctypes.c_int(dark)    # dark title bar
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            U.GetParent(self.root.winfo_id()), 20, ctypes.byref(value), 4)

    def start(self):
        self.save()
        self.macro.start()

    def test_webhook(self):
        self.save()
        self.macro.status = "Sending test..."
        if "discord" not in self.macro.cfg["webhook"]:
            self.macro.status = "Enter your webhook URL first"
        self.macro.webhook("Test ready", True)

    def test_walk(self):
        if self.macro.running or not roblox():
            self.macro.status = "Stop first" if self.macro.running else "Roblox not found"
            return
        self.save()
        self.macro.stop_flag.clear()

        def run():
            m = self.macro
            try:
                U.SetForegroundWindow(roblox())
                m.sleep(.5)
                for d in "wasd":
                    m.status = f"Pressing {d.upper()}"
                    m.hold(d)
                    m.sleep(.7)
                    m.hold("")
                    m.sleep(.3)
                scores = grass_scores(m.grab(), m.number("probe", 90))
                m.status = "Grass: " + "  ".join(f"{d.upper()} {min(s)}/9" for d, s in scores.items())
            except Stopped as e:
                m.status = str(e)
            finally:
                m.hold("")
        self.macro.thread = threading.Thread(target=run, daemon=True)
        self.macro.thread.start()

    def pick(self, name):
        if self.macro.running:
            self.macro.status = "Stop the macro first (F2)"
        elif roblox():
            U.SetForegroundWindow(roblox())
            self.picking = [name, False]    # field, mouse has been released
            self.macro.status = "Click the spot in Roblox (Esc cancels)"
        else:
            self.macro.status = "Roblox not found"

    def check_pick(self):
        name, ready = self.picking
        if pressed(0x1B):
            self.picking, self.macro.status = None, "Cancelled"
        elif not pressed(1):
            self.picking[1] = True
        elif ready and focused():
            rect, (x, y) = client_rect(), cursor()
            x, y = x - rect["left"], y - rect["top"]
            if 0 <= x < rect["width"] and 0 <= y < rect["height"]:
                if name == "markcol":
                    b, g, r = self.macro.grab()[y, x]
                    self.vars[name].set(f"0x{r:02X}{g:02X}{b:02X}")
                else:
                    self.vars[name].set(f"{x},{y}")
                self.picking, self.macro.status = None, "Saved"
                self.save()

    def make_overlay(self):
        """A see-through, click-through window that sits on top of Roblox."""
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True, "-transparentcolor", "#010101")
        win.canvas = tk.Canvas(win, bg="#010101", highlightthickness=0)
        win.canvas.pack(fill="both", expand=True)
        win.update_idletasks()
        hwnd = U.GetParent(win.winfo_id())
        # layered, click-through, never takes focus, hidden from the taskbar
        U.SetWindowLongW(hwnd, -20, U.GetWindowLongW(hwnd, -20) | 0x80000 | 0x20 | 0x08000000 | 0x80)
        U.SetWindowDisplayAffinity(hwnd, 0x11)    # invisible to the macro's own captures
        return win

    def show_debug(self):
        """Boxes on the game: yellow star, magenta ! search, green/red grass checks."""
        rect = client_rect()
        ours = U.GetForegroundWindow() == U.GetParent(self.root.winfo_id())
        if self.debug.get() != "1" or not rect or not (focused() or ours):
            if self.debug_win:
                self.debug_win.destroy()
                self.debug_win = None
            return
        if not self.debug_win:
            self.debug_win = self.make_overlay()
        w, h = rect["width"], rect["height"]
        self.debug_win.geometry(f"{w}x{h}+{rect['left']}+{rect['top']}")
        canvas = self.debug_win.canvas
        canvas.delete("all")

        def box(x1, y1, x2, y2, colour):
            canvas.create_rectangle(x1, y1, x2, y2, outline=colour, width=2)

        box(w * .35, h * .25, w * .65, h * .75, "yellow")
        box(w * .15, h * .15, w * .85, h * .82, "magenta")
        img = self.macro.grab(rect)
        probe = self.macro.number("probe", 90)
        scores = grass_scores(img, probe)
        for d, (axis, sign) in MOVE.items():
            for dist, score in zip((probe, round(probe * 1.5)), scores[d]):
                c = [w // 2, h // 2]
                c[axis] += sign * dist
                colour = "lime" if score >= 7 else "red"
                box(c[0] - 24, c[1] - 24, c[0] + 24, c[1] + 24, colour)
                canvas.create_text(c[0], c[1], text=str(score), fill=colour)
        for name in BUTTONS:
            if p := self.macro.point(name):
                box(p[0] - 10, p[1] - 10, p[0] + 10, p[1] + 10, "cyan")

    def poll(self, ticks=0):
        self.sync()
        for vk, action in ((0x70, self.start), (0x71, self.macro.stop_flag.set), (0x73, self.close)):
            down = pressed(vk)
            if down and not self.keys.get(vk):
                action()
                if vk == 0x73:
                    return
            self.keys[vk] = down
        if self.picking:
            self.check_pick()
        self.status.configure(text=self.macro.status)
        self.counter.configure(text=f"Encounters: {self.macro.count}")
        if ticks % 6 == 0:
            self.show_debug()
        self.root.after(50, self.poll, ticks + 1)

    def animate(self):
        if self.frames:
            self.frame = (self.frame + 1) % len(self.frames)
            self.gif.configure(image=self.frames[self.frame])
            self.root.after(80, self.animate)

    def close(self):
        self.macro.stop_flag.set()
        if self.macro.thread:
            self.macro.thread.join(timeout=2)
        self.save()
        if self.macro.started:
            self.macro.webhook("Session End", wait=True)
        self.root.destroy()


if __name__ == "__main__":
    App()