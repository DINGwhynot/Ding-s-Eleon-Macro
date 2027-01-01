"""Eleons macro. F1 start, F2 stop, F4 exit.
Install:  pip install mss numpy opencv-python pillow requests
"""
import base64, configparser, ctypes, json, random, re, sys, threading, time, tkinter as tk, tkinter.font, webbrowser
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
FIELDS = [("webhook", "Webhook URL", ""), ("discordid", "Discord user ID", ""),
          ("b1", "Run", ""), ("b2", "Yes", ""), ("b3", "Continue", ""),
          ("markcol", "! mark colour", "0xF58520"),
          ("glide", "Mouse glide time (ms)", "400"),
          ("probe", "Grass look-ahead (px)", "90"), ("wander", "Max wander (ms)", "4000")]
PICKS = ("b1", "b2", "b3", "markcol")
DISCORD = "discord.gg/hZwhMaaUm4"
# the tabs of the window, and which settings are on each
TABS = {"Main": (), "Calibration": PICKS, "Webhook": ("webhook", "discordid"), "Advanced": ("glide", "probe", "wander"),
        "Info": ()}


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

def click(x, y, glide=0.4, settle=0.15, press=0.08):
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
    time.sleep(settle)
    if focused():
        U.mouse_event(2, 0, 0, 0, 0)
        time.sleep(press)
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
    dark = 0
    for x, y in pts:    # small patches instead of single points, so a letter of the chat does no harm
        cx, cy, r = int(w * x), int(h * y), max(6, h // 60)
        dark += np.percentile(img[max(0, cy - r):cy + r:3, max(0, cx - r):cx + r:3].max(axis=2), 40) < 40
    return dark >= 7

def plain_background(img):
    """A star screen has smooth sides; dark night scenery is full of edges."""
    h, w = img.shape[:2]

    def edges(x0, x1, y0, y1):
        part = img[int(h * y0):int(h * y1), int(w * x0):int(w * x1)].astype(np.int16)
        base = part[:-3, :-3]
        change = (np.abs(base - part[:-3, 3:]) + np.abs(base - part[3:, :-3])).sum(axis=2) >= 30
        return change, base
    # a star screen also hides the team bar along the bottom; the normal game shows it
    bar = img[int(h * .88):int(h * .98), int(w * .25):int(w * .8)]
    if (bar.max(axis=2) > 170).mean() >= .004:
        return False
    left, seen = edges(0, .2, .1, .9)
    right, _ = edges(.8, 1, .1, .9)
    if (left.mean() + right.mean()) / 2 < .065:
        return True
    # the chat may be open on the left: then there is only black between the letters,
    # and the rest of the screen around the star is smooth
    top, _ = edges(.3, 1, .1, .2)
    low, _ = edges(.3, 1, .8, .9)
    gaps = seen[~cv2.dilate(left.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)]
    return bool(right.mean() < .03 and top.mean() < .03 and low.mean() < .03
                and len(gaps) > .15 * left.size and (gaps.max(axis=1) < 60).mean() > .9)

def button_at(img, name, x, y, s=None):
    """Is a button of the right colour family around this point? Works at any resolution."""
    s = s or max(1.0, img.shape[0] / 1080)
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
    # mythic and epic share the same purple: mythic is cyan on top, epic has light pink instead
    if magenta > 0 and cyan > .01:
        return "other"
    pink = ((r > 110) & (r >= b) & (r * 10 > g * 17) & (b * 10 > g * 15)).mean()
    if magenta > .05 and pink > .03 and cyan < .002:
        return "epic"
    if frac(0x0083E2, 24) > .08 and frac(0x2BD0FF, 24) > .03:
        return "blue"
    if frac(0x4E4E4E, 8) > .05 and frac(0xBCBCBC, 10) > .015:
        return "grey"
    return ""

# A small model that learned what grass looks like from labelled pictures of many areas, by day and night.
# Each of its 5 nets has 24 hidden units; the numbers are their weights.
GRASS_NET = np.frombuffer(base64.b64decode(
    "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"), "<f4")

def grass_features(img, skip=1):
    """What the ground around every third pixel looks like: how it is shaded, how busy and what colour.
    With skip=2 only every second one of those is returned, which is quicker."""
    h, w = img.shape[:2]
    big = cv2.copyMakeBorder(img, 4, 4, 4, 4, cv2.BORDER_REFLECT_101)
    level = big.max(axis=2).astype(np.int16)

    def at(dy, dx):
        return level[4 + dy:4 + dy + h:3, 4 + dx:4 + dx + w:3]
    b, g, r = [img[::3, ::3, i].astype(np.float32) for i in range(3)]
    petal = (r > g + 50) & (b > g + 50)
    clear = 1 - cv2.dilate(petal.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(np.float32)    # petals lie on top
    share = np.maximum(cv2.blur(clear, (21, 21)), .05)[::skip, ::skip]

    def mean(x):
        return cv2.blur(x.astype(np.float32) * clear, (21, 21))[::skip, ::skip] / share
    v = at(0, 0).astype(np.float32)
    whole = cv2.blur(v * clear, (21, 21)) / np.maximum(cv2.blur(clear, (21, 21)), .05) + 4
    light = whole[::skip, ::skip]
    step = np.maximum(np.abs(at(0, 1) - at(0, 0)), np.abs(at(1, 0) - at(0, 0))).astype(np.float32)
    wide = np.maximum(np.abs(at(0, 3) - at(0, 0)), np.abs(at(3, 0) - at(0, 0))) / whole
    ramp = np.zeros(v.shape, bool)    # smooth shading from light to dark, as on a blade
    for line in ([at(0, i) for i in range(-2, 3)], [at(i, 0) for i in range(-2, 3)]):
        total = line[4] - line[0]
        size = np.abs(total)
        ok = size >= np.maximum(4, line[2] // 20)
        most, way = np.maximum(2, size >> 1), np.where(total < 0, np.int16(-1), np.int16(1))
        for p, q in zip(line, line[1:]):
            rise = (q - p) * way
            ok &= (rise <= most) & (rise >= -1)
        ramp |= ok
    total = r + g + b + 6
    colours = [r / total, g / total, b / total]
    busy = (wide > .25).astype(np.float32)
    near = step / whole
    f = [mean(ramp), mean(near > .04), mean(near > .12), mean(near > .3), mean(step <= 1),
         mean(wide > .1), mean(busy), mean(wide > .5), mean(wide > .9), mean(cv2.blur(busy, (5, 5)) > .08),
         np.sqrt(np.maximum(mean(v * v) - (light - 4) ** 2, 0)) / light, np.log(light)]
    for c in colours:
        m = mean(c)
        f += [m, np.sqrt(np.maximum(mean(c * c) - m * m, 0))]
    f += [mean((r >= g - 2) & (b >= g + 4)), mean((r > g + 10) & (b < g)), 1 - share]
    # a wider look as well: in sparse grass there is a lot of bare ground between the blades
    wider = np.maximum(cv2.blur(clear, (47, 47)), .05)[::skip, ::skip]
    for x in (ramp, near > .12, busy, wide > .5, cv2.blur(busy, (5, 5)) > .08, cv2.blur(busy, (11, 11)) > .05):
        f.append(cv2.blur(x.astype(np.float32) * clear, (47, 47))[::skip, ::skip] / wider)
    return np.stack(f, -1).astype(np.float32)

def grass_chance(x):
    """How likely each row of features is grass, 0 to 1: the average of the nets."""
    n, units = x.shape[1], 24
    x = np.clip((x - GRASS_NET[:n]) / GRASS_NET[n:2 * n], -4, 4)
    size, total = n * units + 2 * units + 1, 0
    nets = GRASS_NET[2 * n:].reshape(-1, size)
    for p in nets:
        hidden = np.tanh(x @ p[:n * units].reshape(n, units) + p[n * units:n * units + units])
        total = total + 1 / (1 + np.exp(-(hidden @ p[n * units + units:-1] + p[-1])))
    return total / len(nets)

def blade_mask(img):
    """Which pixels are inside grass."""
    h, w = img.shape[:2]
    f = grass_features(img, 2)
    chance = grass_chance(f.reshape(-1, f.shape[2])).reshape(f.shape[:2]).astype(np.float32)
    return cv2.resize(chance, (w, h), interpolation=cv2.INTER_LINEAR)[:h - 3, :w - 3] > .5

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
            scores.append(min(9, round(11 * float(patch.mean()))) if patch.size else 0)
        out[d] = scores
    return out

def find_marks(img, rgb, around=None):
    """The ! is a tall narrow bar with a small dot just below it.
    around: where it was a moment ago; near there a faint or half hidden ! also counts."""
    h, w = img.shape[:2]
    x0, y0 = int(w * .15), int(h * .15)
    mask = near(img[y0:int(h * .82), x0:int(w * .85)], rgb, 42 if around else 28)
    n, labels, stats, mids = cv2.connectedComponentsWithStats(mask)
    if n > 300:
        return []
    partial, full = None, []

    def outlined(left, top, right, bottom):
        """A real ! has a black line all the way round; orange petals do not."""
        part = img[max(0, top + y0 - 6):bottom + y0 + 6, max(0, left + x0 - 6):right + x0 + 6]
        orange = (near(part, rgb, 45) > 0).astype(np.uint8)
        edge = (cv2.dilate(orange, np.ones((3, 3), np.uint8)) > 0) & (orange == 0)
        darkest = cv2.erode(part.max(axis=2), np.ones((5, 5), np.uint8))    # within two pixels
        return edge.any() and (darkest[edge] < 60).mean() > .8
    for i in range(1, n):
        x, y, bw, bh, _ = stats[i]
        if around and max(abs(mids[i][0] + x0 - around[0]), abs(mids[i][1] + y0 - around[1])) > 130:
            continue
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
                # petals come in clusters; a real ! stands alone
                room = max(14, round(bh * .8))
                ours = int(stats[i][4] + stats[j][4])
                patch = mask[max(0, y - room):dy + dh + room, max(0, x - room):x + bw + room]
                if np.count_nonzero(patch) > 1.35 * ours + 6 or stats[i][4] < .4 * bw * bh:
                    continue
                if not outlined(x, y, x + bw, dy + dh):
                    continue
                full.append((int(mids[j][0]) + x0, int(mids[j][1]) + y0))
                break
        room = max(14, round(bh * .8))
        alone = np.count_nonzero(mask[max(0, y - room):y + bh + room, max(0, x - room):x + bw + room]) <= 1.6 * stats[i][4] + 6
        if around and bh >= 10 and alone and outlined(x, y, x + bw, y + bh):    # the bar alone, its dot is hidden by grass
            partial = partial or (int(mids[i][0]) + x0, y + bh + y0)
    return full or ([partial] if partial else [])

def find_timers(img):
    """Countdown circles: a small white ring (48 px at 1080p) that empties from the top,
    with a clock or number inside."""
    h, w = img.shape[:2]
    k = h / 1080
    white = cv2.inRange(img, (165, 150, 150), (255, 255, 255))
    white[:int(h * .1)] = 0
    white[int(h * .82):] = 0
    white[:, :int(w * .08)] = 0
    white[:, int(w * .85):] = 0
    n, labels, stats, _ = cv2.connectedComponentsWithStats(white)
    out = []
    for i in range(1, min(n, 2000)):
        x, y, bw, bh, area = stats[i]
        if not (14 * k <= bh <= 52 * k and bw <= 52 * k and area >= 50 * k * k):
            continue
        ys, xs = np.nonzero(labels[y:y + bh, x:x + bw] == i)
        cy = y + 24 * k
        for cx in (x + 24 * k, x + bw):    # more than half left, or only the left side
            dist = np.hypot(xs + x - cx, ys + y - cy)
            # every pixel of the piece has to lie on the circle
            if ((dist > 17.5 * k) & (dist < 26 * k)).mean() < .96 or not 18 * k <= dist.mean() <= 24.5 * k:
                continue
            around = white[max(0, int(cy - 31 * k)):int(cy + 31 * k), max(0, int(cx - 31 * k)):int(cx + 31 * k)]
            ry, rx = np.nonzero(around)
            d = np.hypot(rx + max(0, int(cx - 31 * k)) - cx, ry + max(0, int(cy - 31 * k)) - cy)
            core = (d < 14 * k).sum() / (np.pi * (14 * k) ** 2)
            stray = ((d >= 27 * k) & (d < 31 * k)).sum()    # it stands alone
            if .07 < core < .85 and stray < 40 * k * k and not any(abs(cx - a) + abs(cy - b) < 30 * k for a, b in out):
                out.append((int(cx), int(cy)))
                break
    return out

# the red fox head above an enraged Eleon, as a small black and white picture
FOX = cv2.imdecode(np.frombuffer(base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAAAAABWESUoAAACW0lEQVQ4EXXBWUjTARzA8e/PKelcRWHOHsyK6GAZqQ+jgiRKzYld"
    "opT3AT100IMhlEfmUSD5EB0PgbcdFJolTrJFGFTsQY1kWCGV+ZBTKao1rZzr/28tzOzzEegx2Zmb3hyFwMTj+B/Mxa9zSwACE/7X"
    "0pjL1dTJAAS+aimudDObFJbjDETAHA859cyWXQedJgQuHIHJA238bc91f7h4FIHcGuDTpnfiwEvnXvZ0IZBXi8CqAV+gUP+sDq+c"
    "jfZKYGrdIAK8XgHORPNABF5960ztWnizEgSoyYUua/FU9BM8Nnf7lhtjoTYPBEhvghPpBrri8LgXi635LGQ0gwBBQ1oyy5bjKteZ"
    "ALOjWMPbkkacYeMgKO4mknnYyEzWS4207wIExTaLzzlbHTPlGI4T1wUIqv71Xzr2M9ONhPkDG78Dgir1Kv9Ku4ZCUGmHFztGdcF4"
    "jTqCdR9CnSgE1b4Wa55NW5aPR3WJ01BjTGpFIahadhhfgE9tFqqG3GlYa7UkoZBdr166Gbt1CMWCwSXA2KrPKC4nL0HWrJYTZ+zD"
    "I6Ztj1DVZwEN2ai2PjSHhOpPil+bCVg6gupUKVB6GlXIe8C8R9DfD4eiSlTxZsDUiaqwAvpj7AKRlkW48s+jSL4JpNxCcaxaw8cd"
    "vQiwu0XDdPPNB5OGpgigL8Pmvz0l3QdX0h0QIKFdUDimAzWoXF99dCjciR0gQE8kc+uNAoG9rfyHa6cFgb1O23hFPrNVFwUZtLcR"
    "fpGYK2HMNHTwvhuV8FtAQYEWL2dV1QQewh/zMqM3hAP9z7sbv+H1EweEwO2ZYKH1AAAAAElFTkSuQmCC"), np.uint8), 0)

def find_enraged(img):
    """Where enraged Eleons stand on screen, found by the red fox head above them."""
    k = max(1.0, img.shape[0] / 1080)
    b, g, r = cv2.split(img)
    red = ((cv2.min(cv2.subtract(r, g), cv2.subtract(r, b)) > 22) & (r > 80)).astype(np.uint8) * 255    # also faded, at night
    n, labels, stats, _ = cv2.connectedComponentsWithStats(red)
    w, h, size = stats[:, 2], stats[:, 3], stats[:, 4]
    right = (w >= 20 * k) & (w <= 48 * k) & (h >= 20 * k) & (h <= 50 * k) & (size > 150 * k * k)
    found = []
    for i in np.nonzero(right)[0]:
        x, y, bw, bh, _ = stats[i]
        if i and .65 < bw / bh < 1.35:
            part = (labels[y:y + bh, x:x + bw] == i).astype(np.uint8) * 255
            part = cv2.resize(part, (32, 32), interpolation=cv2.INTER_AREA)
            if cv2.matchTemplate(part, FOX, cv2.TM_CCOEFF_NORMED)[0, 0] > .55:
                found.append((int(x + bw // 2), int(y + bh // 2 + 80 * k)))    # it stands below its logo
    return found

def view(img):
    """Small grey picture of the ground, used to tell if we are really moving."""
    h, w = img.shape[:2]
    part = cv2.cvtColor(img[int(h * .2):int(h * .7), int(w * .2):int(w * .8)], cv2.COLOR_BGR2GRAY)
    return cv2.resize(part, None, fx=.25, fy=.25, interpolation=cv2.INTER_AREA).astype(np.float32)

def standing_still(a, b, d):
    """Compares two views while walking d: does the ground line up best unmoved, or shifted?"""
    if a.shape != b.shape:
        return False
    axis, sign = MOVE[d]
    if axis == 1:    # turn it so that walking is always sideways
        a, b = a.T, b.T
    if sign < 0:
        a, b = a[:, ::-1], b[:, ::-1]
    h, w = a.shape
    keep = np.ones(h, bool)
    keep[h // 2 - 20:h // 2 + 21] = False    # leave out the strip with our own character
    a, b = a[keep], b[keep]
    errors = [float(np.abs(a[:, k:] - b[:, :w - k]).mean()) for k in range(0, min(48, w // 2), 2)]
    usual = float(np.median(errors))
    return usual > 1.5 and min(errors[:2]) <= min(errors) * 1.02 and min(errors[:2]) < .75 * usual

def ground_move(a, b):
    """Pixels we moved (right, down) between two views, whatever the direction. None if it cannot be told."""
    if a.shape != b.shape:
        return None
    h, w = a.shape
    most = h // 4    # the furthest move that can be recognised
    use = []
    for v in (a, b):
        m = (v > 0).astype(np.float32)    # the macro window is blacked out
        m[int(h * .6) - 20:int(h * .6) + 21, w // 2 - 20:w // 2 + 21] = 0    # our own character stays put on screen
        use.append(m)
    ma, mb = use[0], use[1][most:h - most, most:w - most].copy()
    middle_grey = float(b.mean())
    a, b = a - middle_grey, b[most:h - most, most:w - most] - middle_grey

    def both(p, q):
        return cv2.matchTemplate(p, q, cv2.TM_CCORR)
    size = both(ma, mb)
    if size.min() < .2 * mb.size:
        return None
    errors = (both(ma * a * a, mb) - 2 * both(ma * a, mb * b) + both(ma, mb * b * b)) / size
    y, x = np.unravel_index(int(np.argmin(errors)), errors.shape)
    usual = float(np.median(errors))
    if usual < 2.5 or errors[y, x] > .7 * usual:
        return None

    def finer(before, at, after):    # a fraction of a step, or small errors would add up
        bend = before - 2 * at + after
        return float(np.clip((before - after) / (2 * bend), -.5, .5)) if bend > 0 else 0.0
    fx = finer(*errors[y, x - 1:x + 2]) if 0 < x < 2 * most else 0.0
    fy = finer(*errors[y - 1:y + 2, x]) if 0 < y < 2 * most else 0.0
    return (x - most + fx) * 4.0, (y - most + fy) * 4.0

class Map:
    """What we know about the ground around us. Places are pixels from where we started."""
    CELL = 64

    def __init__(self):
        self.x = self.y = 0.0
        self.home = (0.0, 0.0)
        self.speed = 260.0    # pixels a second, measured while walking
        self.grass, self.been, self.shut = {}, {}, {}
        self.snap, self.snap_at, self.snap_dir, self.looked = None, 0.0, "", 0.0
        self.goal, self.goal_until = None, 0.0
        self.enraged = []    # [x, y, last seen]

    def cell(self, x, y):
        return int(x // self.CELL), int(y // self.CELL)

    def pause(self):
        self.snap = None

    def here(self, now):
        """Where we are right now, guessing the bit since the last measurement."""
        x, y = self.x, self.y
        if self.snap is not None and self.snap_dir:
            for d in self.snap_dir:    # one key, or two when walking diagonally
                axis, sign = MOVE[d]
                step = sign * self.speed * min(.5, now - self.snap_at) * (.707 if len(self.snap_dir) > 1 else 1)
                x, y = (x + step, y) if axis == 0 else (x, y + step)
        return x, y

    def walk(self, img, held, now):
        """Measures how far the ground really moved."""
        if self.snap is not None and held == self.snap_dir and now - self.snap_at < .3:
            return
        seen = view(img)
        if self.snap is not None and now > self.snap_at:
            took = now - self.snap_at
            moved = ground_move(self.snap, seen)
            if moved is None:    # too dark or too plain to tell: go by the usual speed
                x, y = self.here(now)
                moved = x - self.x, y - self.y
            elif self.snap_dir and took > .25 and (far := float(np.hypot(*moved))) > 20:
                self.speed += .1 * (min(700.0, max(80.0, far / took)) - self.speed)
            self.x += moved[0]
            self.y += moved[1]
        self.snap, self.snap_at, self.snap_dir = seen, now, held
        cx, cy = self.cell(self.x, self.y)
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                self.been[cx + i, cy + j] = now

    def look(self, img, now):
        """Notes which parts of the screen are grass."""
        if now - self.looked < .25:
            return
        self.looked = now
        h, w = img.shape[:2]
        x0, x1, y0, y1 = int(w * .17), int(w * .83), int(h * .14), int(h * .76)    # clear of the menus
        mask = np.asarray(blade_mask(img[y0:y1, x0:x1]), np.uint8)
        total = cv2.integral(mask)
        px, py = self.here(now)
        ox, oy = px - w // 2, py - h // 2    # place of the screen's top left corner
        c = self.CELL
        for i in range(int((ox + x0) // c) + 1, int((ox + x0 + mask.shape[1]) // c)):
            for j in range(int((oy + y0) // c) + 1, int((oy + y0 + mask.shape[0]) // c)):
                a, b = int(i * c - ox - x0), int(j * c - oy - y0)
                if a < 0 or b < 0 or a + c >= total.shape[1] or b + c >= total.shape[0]:
                    continue
                if not img[b + y0:b + y0 + c:16, a + x0:a + x0 + c:16].any():
                    continue    # hidden behind the macro window: keep what we knew
                part = (total[b + c, a + c] - total[b, a + c] - total[b + c, a] + total[b, a]) / c / c
                near_us = abs(i * c + c / 2 - px) < 80 and abs(j * c + c / 2 - py) < 80
                if near_us and (i, j) in self.grass:
                    part = max(part, self.grass[i, j])    # our own character hides it
                self.grass[i, j] = float(part)

    def is_grass(self, cell):
        return self.grass.get(cell, 0) >= .5

    def solid(self, cell):
        """Well inside a patch, not a lonely tuft or the very edge."""
        i, j = cell
        return self.is_grass(cell) and sum(self.is_grass((i + a, j + b)) for a in (-1, 0, 1) for b in (-1, 0, 1)) >= 8

    def spot_enraged(self, places, now):
        """Remembers them for a few seconds, as the logo can be hidden for a moment."""
        for x, y in places:
            old = [e for e in self.enraged if abs(e[0] - x) + abs(e[1] - y) < 220]
            self.enraged = [e for e in self.enraged if e not in old] + [(x, y, now)]
        self.enraged = [e for e in self.enraged if now - e[2] < 5]

    def risky(self, x, y, room=190):
        return any(np.hypot(x - e[0], y - e[1]) < room for e in self.enraged)

    def towards_enraged(self, d, now):
        """Would this direction bring us too close to an enraged one?"""
        x, y = self.here(now)
        dx, dy = (MOVE[d][1], 0) if MOVE[d][0] == 0 else (0, MOVE[d][1])
        for ex, ey, _ in self.enraged:
            gap = np.hypot(ex - x, ey - y)
            if gap < 330 and min(np.hypot(ex - x - dx * q, ey - y - dy * q) for q in (40, 80, 120, 160)) < min(190, gap):
                return True
        return False

    def closed(self, cell, now):
        return self.shut.get(cell, 0) > now

    def bump(self, d, now):
        """Something solid is right next to us in this direction."""
        axis, sign = MOVE[d]
        for reach in (50, 90):
            x, y = (self.x + sign * reach, self.y) if axis == 0 else (self.x, self.y + sign * reach)
            self.shut[self.cell(x, y)] = now + 180
        self.goal = None

    def price(self, cell, now):
        """How bad it is to walk over this cell."""
        if self.enraged and self.risky((cell[0] + .5) * self.CELL, (cell[1] + .5) * self.CELL):
            return 12
        return 8 if self.closed(cell, now) else 0 if self.is_grass(cell) else 2.5

    def bad_cells(self, x, y, tx, ty, first, now):
        """Cells off the grass or blocked on the way, walking one axis first and then the other."""
        corner = (tx, y) if first == 0 else (x, ty)
        bad = 0.0
        for (ax, ay), (bx, by) in (((x, y), corner), (corner, (tx, ty))):
            n = int(max(abs(bx - ax), abs(by - ay)) // self.CELL)
            for k in range(1, n + 1):
                cell = self.cell(ax + (bx - ax) * k / n, ay + (by - ay) * k / n)
                bad += self.price(cell, now)
        return bad

    def steer(self, tx, ty, held, is_open, now):
        """The key that brings us to a place, "" when we are there, None when every way is blocked."""
        x, y = self.here(now)
        ways = []
        for axis, gap, minus, plus in ((0, tx - x, "a", "d"), (1, ty - y, "w", "s")):
            if abs(gap) > 26:
                d = plus if gap > 0 else minus
                if is_open(d):
                    cost = self.bad_cells(x, y, tx, ty, axis, now)
                    ways.append((cost - (1.5 if d == held else 0), d))
        if ways:
            return min(ways)[1]
        return "" if abs(tx - x) <= 26 and abs(ty - y) <= 26 else None

    def side(self, way, tx, ty, second, is_open, now):
        """A second key to hold along with way, to cut the corner. "" when straight is better."""
        x, y = self.here(now)
        axis, sign = MOVE[way]
        gaps = (tx - x, ty - y)
        other = gaps[1 - axis]
        enough = 26 if second else 60
        if gaps[axis] * sign < enough or abs(other) < enough:
            return ""
        d = (("a", "d") if axis else ("w", "s"))[int(other > 0)]
        if not is_open(d):
            return ""
        both = min(abs(gaps[0]), abs(gaps[1]))
        cx = x + (both if gaps[0] > 0 else -both)
        cy = y + (both if gaps[1] > 0 else -both)
        bad = 0.0
        for (ax, ay), (bx, by) in (((x, y), (cx, cy)), ((cx, cy), (tx, ty))):
            n = int(max(abs(bx - ax), abs(by - ay)) // (self.CELL * .7))
            for k in range(1, n + 1):
                cell = self.cell(ax + (bx - ax) * k / n, ay + (by - ay) * k / n)
                bad += self.price(cell, now)
        return d if .7 * bad <= self.bad_cells(x, y, tx, ty, axis, now) + 2.5 else ""

    def choose(self, held, leash, now):
        """The grass we have not walked for the longest time, preferring close by and straight on."""
        x, y = self.here(now)
        reach = leash / 1000 * self.speed
        best, top = None, 0.0
        for cell, part in self.grass.items():
            if part < .5 or self.closed(cell, now) or not self.solid(cell):
                continue
            cx, cy = (cell[0] + .5) * self.CELL, (cell[1] + .5) * self.CELL
            if abs(cx - self.home[0]) > reach or abs(cy - self.home[1]) > reach:
                continue
            dx, dy = cx - x, cy - y
            if abs(dx) + abs(dy) < 100 or self.risky(cx, cy, 260):
                continue
            age = min(120.0, now - self.been.get(cell, now - 120))
            if age < 6:
                continue
            seconds = (abs(dx) + abs(dy)) / self.speed
            if abs(dx) > 40 and abs(dy) > 40:
                seconds += .5    # a corner
            if held:
                axis, sign = MOVE[held]
                if (dx, dy)[axis] * sign < 40:
                    seconds += .8    # turning around
            value = age / (1.2 + seconds)
            if value > top:    # only now check the way there, it is the slow part
                off = min(self.bad_cells(x, y, cx, cy, axis, now) for axis in (0, 1))
                value /= 1 + 1.5 * off
            if value > top:
                best, top = (cx, cy), value
        return best

    def wander(self, held, leash, is_open, now):
        """The key for walking all over the patch, or "" when there is no known grass to go to."""
        for _ in range(3):
            if self.goal is None or now > self.goal_until or not self.is_grass(self.cell(*self.goal)):
                self.goal = self.choose(held, leash, now)
                if self.goal is None:
                    return ""
                x, y = self.here(now)
                self.goal_until = now + 1.5 + 1.6 * (abs(self.goal[0] - x) + abs(self.goal[1] - y)) / self.speed
            d = self.steer(*self.goal, held, is_open, now)
            if d:
                return d
            if d is None:
                self.shut[self.cell(*self.goal)] = now + 60
            self.goal = None
        return ""


class Stopped(Exception):
    pass


class Macro:
    def __init__(self):
        self.cfg, self.status, self.count = {}, "Idle", 0
        self.stop_flag, self.thread, self.held, self.since = threading.Event(), None, "", 0.0
        self.side = ""    # second key, while walking diagonally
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
    def hold(self, d, side=""):
        """Holds one direction key, or two at once to walk diagonally."""
        if not d or side in (d, OPPOSITE.get(d)):
            side = ""
        if d == self.held and side == self.side:
            return
        before, after = {self.held, self.side} - {""}, {d, side} - {""}
        if self.held:
            spent = (time.time() - self.since) * (.707 if self.side else 1)
            self.trail = (self.trail + [(q, spent) for q in (self.held, self.side) if q])[-60:]
        for q in before - after:
            key(q, False)
        for q in after - before:
            key(q, True)
        self.held, self.side, self.since = d, side, time.time()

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

    def sees_now(self, name):
        """The same check, but it only captures the bit of screen around the button, so it is quick."""
        rect, (x, y) = client_rect(), self.point(name)
        if not rect:
            raise Stopped("Roblox not found")
        s = max(1.0, rect["height"] / 1080)
        x0, y0 = max(0, int(x - 90 * s)), max(0, int(y - 60 * s))
        x1, y1 = min(rect["width"], int(x + 90 * s)), min(rect["height"], int(y + 60 * s))
        if x1 <= x0 or y1 <= y0:
            return False
        part = self.grab({"left": rect["left"] + x0, "top": rect["top"] + y0, "width": x1 - x0, "height": y1 - y0})
        return bool(button_at(part, name, x - x0, y - y0, s))

    def run_away(self, label, fast):
        """Presses Run, Yes and Continue, always going by which button is on the screen now.
        So when a click does nothing, or running away fails, it simply presses that button again."""
        glide = .03 if fast else self.number("glide", 400) / 1000
        beat = .15    # before each click in fast mode
        pressed, same, none_since, run_since, ending = "", 0, time.time(), None, 0.0
        while True:
            now = time.time()
            yes, run = self.sees_now("b2"), self.sees_now("b1")
            run_since = (run_since or now) if run else None
            name = ""
            # bright scenery can look like a button: when pressing one keeps doing nothing, try the next
            if pressed == "b3" and same >= 3 and now - ending > 10:
                return
            if pressed == "b3" and not (run and now - run_since > 1):
                name = "b3" if self.sees_now("b3") else ""
            elif pressed == "b2" and same >= 2 and self.sees_now("b3"):
                name = "b3"
            elif yes and pressed and not (run and same >= 2 and pressed == "b2"):
                name = "b2"    # the dimmed Run button behind the question does not count
            elif run and (pressed != "b2" or same >= 2 or now - run_since > 1):
                name = "b1"    # after Yes only when it stays: then running away did not work
            elif self.sees_now("b3") and (pressed in ("b2", "b3") or now - none_since > 3):
                name = "b3"
            if not name:
                waited = now - none_since
                if pressed == "b3" and waited > .3:
                    return
                if waited > 40:
                    self.stall("A button was not found")
                self.status = f"{label}: waiting for button" if waited > 1 else self.status
                self.sleep(.03)
                continue
            self.status = f"{label}: {dict(b1='Run', b2='Yes', b3='Continue')[name]}"
            if fast:
                self.sleep(beat)
                if not self.sees_now(name):    # it was only a flash
                    continue
            if name == "b3" != pressed:
                ending = now    # the first time we press Continue
            same = same + 1 if name == pressed else 1
            pressed, following = name, {"b1": "b2", "b2": "b3"}.get(name)
            settle, press = (.04, .03) if fast else (.1, .08)
            click(*self.point(name), glide, settle, press)
            if fast and name == "b2":    # Yes: five more clicks within a second
                start = time.time()
                for k in range(1, 6):
                    self.sleep(max(0, start + k * .2 - .08 - time.time()))    # a click itself takes .08
                    if self.sees_now("b3"):
                        break
                    click(*self.point(name), .01, settle, press)
            start, gone = time.time(), 0
            while time.time() - start < .8:    # only press it again if nothing happened
                self.sleep(.02)
                gone = 0 if self.sees_now(name) else gone + 1
                if gone >= 5 or (following and self.sees_now(following)):
                    break
            none_since = time.time()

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
        # which tick box lets each star be run from ("other" is the blue/purple gradient)
        toggles = {"blue": "doskip", "epic": "skipepic", "gold": "skipgold", "other": "skippurple"}

        def skipped(star):
            return star == "grey" or self.cfg.get(toggles[star]) == "1"

        # no fixed delay: keep reading the star until the Run button shows
        names = {"grey": "Grey star", "blue": "Blue star", "epic": "Epic star (purple)", "gold": "Legendary star (gold)",
                 "other": "Mythic star (blue/purple)"}
        ready, reads, since = all(self.point(b) for b in BUTTONS), [star], time.time()
        while True:
            rare = [r for r in reads if r in ("gold", "other")]
            pool = rare if len(rare) >= 2 else reads    # two rare sightings outweigh the rest
            star = max(set(pool), key=pool.count)
            self.status = names[star]    # shown as soon as the star is
            waited = time.time() - since
            if waited > (25 if ready and skipped(star) else .7):
                break
            self.sleep(.03)
            img = self.grab()
            if seen := star_type(img):
                reads.append(seen)
            elif ready and button_at(img, "b1", *self.point("b1")):
                break
        self.count += 1
        if skipped(star):
            if not ready:
                self.stall("Run, Yes and Continue are not all set")
            self.run_away(names[star], self.cfg.get("fastskip") == "1")
        else:
            found = {"blue": "Blue star found", "epic": "Epic star found", "gold": "Legendary star found", "other": "Mythic star found"}
            self.stall(found[star], True)
        for _ in range(400):
            self.sleep(.15)
            img = self.grab()
            # dark night scenery also has black edges, so check it really is the star screen
            if not (dark_screen(img) and plain_background(img)):
                break
        else:
            self.stall("The battle screen did not close", True)
        self.sleep(.7)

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
        turn_at = bad_until = 0.0
        last_dir, bad_dir, blocked, paused = "w", "", 0, False
        world = Map()    # the ground we know
        walls, dead, here, jams, rolling, still = {}, {}, (0, 0), 0, 0, 0    # directions that turned out to be blocked
        snap, snap_at, used = None, 0.0, set()    # used: keys pressed since the last look at the ground
        go_dir, go_until = "", 0.0    # a direction we committed to for a moment
        chase, ignored = None, []    # the ! we are after, and places that turned out to be nothing
        timer, pace, pace_until = None, "", 0.0    # the countdown we wait for

        def is_open(d):
            return max(walls.get(d, 0), dead.get((here, d), 0)) <= time.time() and not world.towards_enraged(d, time.time())

        began = 0.0
        while True:
            self.sleep(min(.05, max(.01, began + .05 - time.time())))    # at most 20 checks a second, leaves CPU for Roblox
            now = began = time.time()
            for d in (self.held, self.side):
                if d:
                    axis, sign = MOVE[d]
                    offset[axis] += sign * (now - last) * (707 if self.side else 1000)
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
                snap, still = None, 0
                world.pause()
                continue
            paused = False

            img = self.grab()    # one picture per loop, used for everything
            if dark_screen(img) and plain_background(img):
                before = self.count
                world.walk(img, "", now)
                world.pause()
                self.encounter()
                last, turn_at, chase, timer = time.time(), 0, None, None
                snap, still, go_until = None, 0, 0.0
                if self.count > before:    # a real star, not just the day changing
                    last_seen = time.time()
                    world.home = (world.x, world.y)    # roam around here
                continue
            if now - last_seen > 120:    # nothing for 2 minutes: we may be stuck on a screen
                self.hold("")
                self.status = "No encounter for 2 minutes, pressing skip buttons"
                for name in BUTTONS:    # Run, Yes, Continue
                    if self.point(name):
                        self.tap(name)
                        self.sleep(1.5)
                last = last_seen = time.time()
                snap, still = None, 0
                world.pause()
                continue
            probe = self.number("probe", 90)
            scores = grass_scores(img, probe)
            total = {d: sum(v) for d, v in scores.items()}    # out of 18
            world.walk(img, "".join(sorted(self.held + self.side)), now)
            world.look(img, now)
            h, w = img.shape[:2]
            px, py = world.here(now)
            world.spot_enraged([(px + x - w // 2, py + y - h // 2) for x, y in find_enraged(img)], now)

            # walking but the ground does not move: something is in the way
            if not self.held:
                snap, still, used = None, 0, set()
            else:
                used |= {self.held, self.side} - {""}
                if snap is None or now - snap_at >= .35:
                    seen = view(img)
                    if snap is not None:
                        still = still + 1 if all(standing_still(snap, seen, d) for d in MOVE) else 0
                        rolling = 0 if still else rolling + 1
                        if rolling >= 3:    # a full second of free walking: we got away
                            jams = 0
                        if not still:
                            used = {self.held, self.side} - {""}
                    snap, snap_at = seen, now
            if still >= 2 and any(OPPOSITE[d] in used for d in used):
                still, used = 0, {self.held, self.side} - {""}    # only going back and forth, nothing is in the way
            if still >= 2:
                stuck = self.held
                if chase:
                    chase["bumps"] += 1
                axis, sign = MOVE[stuck]
                offset[axis] -= sign * 700    # we never really walked this
                jams, rolling, still, snap = jams + 1, 0, 0, None
                for d in used:
                    world.bump(d, now)
                    walls[d] = now + 6 + 2 * jams
                    dead[here, d] = now + 180    # and remember this spot for longer
                used = set()
                if jams >= 14:
                    jams = 3
                free = [d for d in MOVE if is_open(d)] or [OPPOSITE[stuck]]
                go_dir = random.choice(free) if jams % 3 == 0 else max(free, key=lambda d: (total[d], random.random()))
                go_until = now + (.7 if jams < 3 else 1.6)
                turn_at, last_dir = 0, go_dir
                self.status = "Blocked, going around"
                self.hold(go_dir)
                continue
            if now < go_until and is_open(go_dir):
                self.hold(go_dir)
                continue

            # an enraged one is close: get away from it, over grass if there is any
            close = [e for e in world.enraged if np.hypot(e[0] - px, e[1] - py) < 210]
            if close:
                def escape(keys):
                    far = 100 if len(keys) == 1 else 71
                    x = px + far * sum(MOVE[d][1] for d in keys if MOVE[d][0] == 0)
                    y = py + far * sum(MOVE[d][1] for d in keys if MOVE[d][0] == 1)
                    room = min(np.hypot(e[0] - x, e[1] - y) for e in world.enraged)
                    grass = min(min(scores[d]) for d in keys)
                    wall = any(max(walls.get(d, 0), dead.get((here, d), 0)) > now for d in keys)
                    return room + 12 * min(grass, 7) - 400 * wall + 15 * (keys[0] == self.held)
                keys = max([(d,) for d in MOVE] + [(a, b) for a in "ad" for b in "ws"], key=escape)
                self.status = "Dodging an enraged"
                last_dir, turn_at, blocked, world.goal = keys[0], now + .6, 0, None
                self.hold(*keys)
                continue

            ok = [d for d, s in scores.items() if min(s) >= 7 and is_open(d)]

            colour = self.cfg.get("markcol", "")
            clear = img
            if world.enraged:    # leave out any ! right next to an enraged one
                clear = img.copy()
                for ex, ey, _ in world.enraged:
                    cv2.circle(clear, (int(ex - px + w // 2), int(ey - py + h // 2)), 170, (0, 0, 0), -1)
            rgb = int(colour, 0) if re.fullmatch(r"0x[0-9A-Fa-f]{6}", colour) else 0xF58520
            ignored = [q for q in ignored if q[2] > now]

            def on_grass(d):    # what we see beats what we remember
                return is_open(d) and (scores[d][0] >= 5 or not ok)

            def worth(x, y):
                """Not a place we gave up on, not by an enraged one, and in the grass as far as we know."""
                if world.risky(x, y) or any(abs(x - q[0]) + abs(y - q[1]) < 130 for q in ignored):
                    return False
                a, b = world.cell(x, y)
                around = [g for u in (-1, 0, 1) for v in (-1, 0, 1) if (g := world.grass.get((a + u, b + v))) is not None]
                return len(around) < 4 or sum(g >= .5 for g in around) >= 2

            def trip(m, others=()):
                """Walking distance to this !, less good when it leaves us far from the next one."""
                x, y = abs(m[0] - px), abs(m[1] - py)
                near_next = min((abs(m[0] - o[0]) + abs(m[1] - o[1]) for o in others if o != m), default=0)
                off = min(world.bad_cells(px, py, m[0], m[1], axis, now) for axis in (0, 1))
                return max(x, y) + .41 * min(x, y) + .3 * min(near_next, 800) + 12 * off

            def go(x, y):
                """Head for a place, over grass if possible. None when every way is blocked."""
                way = world.steer(x, y, self.held, on_grass, now)
                return world.steer(x, y, self.held, is_open, now) if way is None else way

            def new_chase(m):
                return {"x": m[0], "y": m[1], "seen": now, "times": 1, "since": now, "bumps": 0, "there": 0.0}

            # every ! in view; the one we are after also counts when it is faint or half hidden
            seen = [(px + x - w // 2, py + y - h // 2) for x, y in find_marks(clear, rgb)]
            if chase and not any(abs(x - chase["x"]) + abs(y - chase["y"]) < 200 for x, y in seen):
                spot = int(chase["x"] - px + w // 2), int(chase["y"] - py + h // 2)
                seen += [(px + x - w // 2, py + y - h // 2) for x, y in find_marks(clear, rgb, spot)]
            seen = [m for m in seen if worth(*m)]
            if chase:
                same = [m for m in seen if abs(m[0] - chase["x"]) + abs(m[1] - chase["y"]) < 200]
                if same:
                    chase["x"], chase["y"] = min(same, key=lambda m: abs(m[0] - chase["x"]) + abs(m[1] - chase["y"]))
                    chase["seen"], chase["times"] = now, chase["times"] + 1
                other = [m for m in seen if m not in same]
                if other and chase["times"] >= 3:    # a much closer one showed up: take that first
                    m = min(other, key=trip)
                    if trip(m) < .5 * trip((chase["x"], chase["y"])) - 40:
                        chase = new_chase(m)
            elif seen:
                chase = new_chase(min(seen, key=lambda m: trip(m, seen)))
            if chase:
                timer = None
                lost = now - chase["seen"]
                way = go(chase["x"], chase["y"])
                gap = abs(chase["x"] - px) + abs(chase["y"] - py)
                give_up = 0
                if way == "":
                    chase["there"] = chase["there"] or now
                    if now - chase["there"] > .7:    # we stand on it and nothing happens
                        give_up = 25
                elif way is None or world.risky(chase["x"], chase["y"]):
                    give_up = 8
                elif chase["times"] < 3 and lost > 1.4:    # a glimpse that never came back
                    give_up = 6
                elif lost > 2.5 and gap > 130:    # it is gone
                    give_up = 5
                elif lost > 5 or chase["bumps"] >= 3 or now - chase["since"] > 14 + 2 * gap / world.speed:
                    give_up = 20
                if give_up:
                    ignored.append((chase["x"], chase["y"], now + give_up))
                    chase = None
                else:
                    self.status = "Walking to !" if lost < .4 else "Walking to where the ! was"
                    self.hold(way, world.side(way, chase["x"], chase["y"], self.side, on_grass, now) if way else "")
                    continue

            # a countdown circle shows where the next ! comes: be close when it ends
            rings = [(px + x - w // 2, py + y - h // 2) for x, y in find_timers(img)]
            rings = [q for q in rings if worth(*q)]
            if timer:
                same = [q for q in rings if abs(q[0] - timer["x"]) + abs(q[1] - timer["y"]) < 150]
                if same:
                    timer["x"], timer["y"] = min(same, key=lambda q: abs(q[0] - timer["x"]) + abs(q[1] - timer["y"]))
                    timer["seen"], timer["times"] = now, timer["times"] + 1
            elif rings:
                x, y = min(rings, key=trip)
                timer = {"x": x, "y": y, "seen": now, "since": now, "times": 1}
            if timer and timer["times"] >= 2:
                gone, far_x, far_y = now - timer["seen"], abs(timer["x"] - px), abs(timer["y"] - py)
                near_it = max(far_x, far_y) < 130
                way = "" if near_it else go(timer["x"], timer["y"])
                # the circle vanishes just before the ! comes, so stay a little longer
                if gone > 1.8 or way is None or world.risky(timer["x"], timer["y"]) or now - timer["since"] > 14:
                    ignored.append((timer["x"], timer["y"], now + 8))
                    timer = None
                else:
                    side = ""
                    if way:
                        self.status = "Walking to a timer"
                        side = world.side(way, timer["x"], timer["y"], self.side, on_grass, now)
                    else:    # it only counts down while we move: walk up and down next to it
                        self.status = "Waiting by a timer"
                        if now >= pace_until or not on_grass(pace):
                            ways = [d for d in MOVE if on_grass(d)] or [d for d in MOVE if is_open(d)] or list(MOVE)
                            turned = OPPOSITE.get(pace)
                            pace = turned if turned in ways else max(ways, key=lambda d: total[d])
                            pace_until = now + .6
                        way = pace
                    last_dir, turn_at, blocked = way, now + .6, 0
                    self.hold(way, side)
                    continue
            elif timer and now - timer["seen"] > .5:
                timer = None

            # walk all over the patch, using the map
            way = world.wander(self.held, self.number("wander", 4000), on_grass, now)
            if way:
                self.status = "Walking in the grass"
                last_dir, turn_at, blocked = way, now + .6, 0
                self.hold(way, world.side(way, *world.goal, self.side, on_grass, now) if world.goal else "")
                continue

            # partly out of the grass: head for the side that has it
            free = [d for d in total if is_open(d)]
            inward = [d for d in free if total[d] >= 12 and total[OPPOSITE[d]] <= 6]
            if not ok and not inward and free and max(total[d] for d in free) >= 4:
                inward = free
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
            if not choices and not world.enraged and any(min(v) >= 7 for v in scores.values()):
                walls.clear()    # there is grass, we only believed every side was blocked
                dead.clear()
                self.hold("")
                continue
            if not choices:
                self.status = "Off the grass, retracing"
                bad_dir, bad_until = last_dir, now + 3
                before = list(offset)
                world.walk(img, "", now)
                self.retrace(offset, last_dir)
                world.pause()    # keep the map right while walking back
                world.x += (offset[0] - before[0]) / 1000 * world.speed
                world.y += (offset[1] - before[1]) / 1000 * world.speed
                blocked += 1
                if blocked > 3:    # walking back did not help: try a new way before giving up
                    go_dir = random.choice([d for d in MOVE if is_open(d)] or list(MOVE))
                    last_dir, go_until = go_dir, time.time() + 1.5
                if blocked > 25:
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
        for name in ("TkDefaultFont", "TkTextFont"):    # everything without a font of its own
            tkinter.font.nametofont(name).configure(family="Segoe UI", size=10)
        root.attributes("-topmost", True)
        if ICO.exists():
            root.iconbitmap(str(ICO))
        top = tk.Frame(root)
        top.grid(row=0, column=0, sticky="ew")
        self.status = tk.Label(top, font=("Segoe UI", 13, "bold"), height=2, wraplength=350)
        self.status.pack(fill="x")
        self.counter = tk.Label(top, font=("Segoe UI", 11, "bold"))
        self.counter.pack(fill="x")
        self.frames, self.frame = [], 0
        if GIF.exists():
            mask = Image.new("L", (76, 76), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, 75, 75), fill=255)
            for f in ImageSequence.Iterator(Image.open(GIF)):
                pic = f.convert("RGBA").resize((76, 76))
                pic.putalpha(mask)
                self.frames.append(ImageTk.PhotoImage(pic))

        # one page per tab, all in the same place, so the window keeps its size
        bar = tk.Frame(root)
        bar.grid(row=1, column=0, sticky="w", padx=6, pady=(4, 0))
        self.tabs, self.pages, self.tab = {}, {}, "Main"
        for name in TABS:
            tab = self.tabs[name] = tk.Label(bar, text=name, font=("Segoe UI", 10, "bold"), padx=6,
                                             highlightthickness=1, cursor="hand2")
            tab.pack(side="left", anchor="s")
            tab.bind("<Button-1>", lambda e, n=name: self.show_tab(n))
            page = self.pages[name] = tk.Frame(root, highlightthickness=1, padx=6, pady=8)
            page.grid(row=2, column=0, sticky="nsew", padx=6, pady=(0, 6))
            page.columnconfigure(1, weight=1)
        root.columnconfigure(0, weight=1)

        self.vars = {}
        settings = {name: (label, default) for name, label, default in FIELDS}
        for tab, names in TABS.items():
            page = self.pages[tab]
            for row, name in enumerate(names):
                label, default = settings[name]
                var = self.vars[name] = tk.StringVar(value=saved.get(name, default))
                tk.Label(page, text=label, anchor="w").grid(row=row, column=0, sticky="w", padx=(0, 8))
                button = None
                if name in PICKS:
                    value = tk.Label(page, anchor="w", width=14, padx=0)
                    show = lambda *_, v=var, w=value: w.configure(text=v.get() or "Not set")
                    var.trace_add("write", show)
                    show()
                    button = tk.Button(page, text="Set", width=5, command=lambda n=name: self.pick(n))
                else:
                    value = tk.Entry(page, textvariable=var, width=14, show="*" if name == "webhook" else "")
                    if name == "webhook":
                        button = tk.Button(page, text="Show", width=5)
                        button.configure(command=lambda e=value, b=button: self.toggle_hidden(e, b))
                value.grid(row=row, column=1, columnspan=1 if button else 2, sticky="ew", pady=2)
                if button:
                    button.grid(row=row, column=2, sticky="ew", padx=(4, 0), pady=2)
        self.skip = tk.StringVar(value=saved.get("doskip", "1"))
        self.dark = tk.StringVar(value=saved.get("dark", "0"))
        self.skip_epic = tk.StringVar(value=saved.get("skipepic", "0"))
        self.skip_gold = tk.StringVar(value=saved.get("skipgold", "0"))
        self.skip_purple = tk.StringVar(value=saved.get("skippurple", "0"))
        self.fast = tk.StringVar(value=saved.get("fastskip", "0"))
        self.debug = tk.StringVar(value="0")
        middle = tk.Frame(self.pages["Info"])
        middle.place(relx=.5, rely=.42, anchor="center")
        self.gif = tk.Label(middle, text="" if self.frames else "No GIF")
        self.gif.grid(row=0, column=0, rowspan=2, padx=(0, 12))
        tk.Label(middle, text="DINGwhynot", font=("Segoe UI", 15, "bold")).grid(row=0, column=1, sticky="sw")
        tk.Label(middle, text="Original creator", font=("Segoe UI", 11)).grid(row=1, column=1, sticky="nw")
        self.link = tk.Label(self.pages["Info"], text=DISCORD, font=("Segoe UI", 11, "underline"), cursor="hand2")
        self.link.place(relx=.5, rely=.97, anchor="s")
        self.link.bind("<Button-1>", lambda e: webbrowser.open("https://" + DISCORD))
        main = self.pages["Main"]
        for i, pair in enumerate(((("Start (F1)", self.start), ("Stop (F2)", self.macro.stop_flag.set)),
                                  (("Test webhook", self.test_webhook), ("Test movement", self.test_walk)))):
            for k, (text, cmd) in enumerate(pair):
                tk.Button(main, text=text, command=cmd).grid(row=i, column=k, sticky="ew", padx=2, pady=2)
        main.columnconfigure((0, 1), weight=1, uniform="half")
        for tab, first, boxes in (("Main", 2, (("Skip blue stars", self.skip, None),
                                               ("Skip epic stars (purple)", self.skip_epic, None),
                                               ("Skip legendary stars (gold)", self.skip_gold, None),
                                               ("Skip mythic stars (blue/purple)", self.skip_purple, None),
                                               ("Dark mode", self.dark, self.theme))),
                                  ("Advanced", 3, (("Fast skip (quick Run and Yes)", self.fast, None),
                                                   ("Debug boxes", self.debug, None)))):
            for i, (text, var, cmd) in enumerate(boxes):
                tk.Checkbutton(self.pages[tab], text=text, variable=var, onvalue="1", offvalue="0", command=cmd,
                               highlightthickness=0).grid(row=first + i, column=0, columnspan=3, sticky="w")

        self.theme()
        root.update_idletasks()
        root.geometry(f"+{root.winfo_screenwidth() - root.winfo_reqwidth() - 20}+0")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()
        self.animate()
        root.mainloop()

    def show_tab(self, name):
        """Brings a page to the front and marks its tab."""
        self.tab = name
        self.pages[name].tkraise()
        for n, tab in self.tabs.items():    # the open tab is taller and has the colour of its page
            tab.configure(pady=6 if n == name else 2, bg=self.colours[0 if n == name else 1])
        self.root.focus_set()    # so that typing does not go to a box on another page

    def toggle_hidden(self, entry, button):
        hidden = entry.cget("show") == ""    # currently visible, so hide it
        entry.configure(show="*" if hidden else "")
        button.configure(text="Show" if hidden else "Hide")

    def sync(self):
        self.macro.cfg = {k: v.get() for k, v in self.vars.items()}
        self.macro.cfg.update(doskip=self.skip.get(), dark=self.dark.get(),
                              skipgold=self.skip_gold.get(), skippurple=self.skip_purple.get(),
                              fastskip=self.fast.get(), skipepic=self.skip_epic.get())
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
        self.colours = bg, box
        for w in (*self.tabs.values(), *self.pages.values()):
            w.configure(highlightbackground=fg, highlightcolor=fg)
        self.link.configure(fg="#7ab4ff" if dark else "#0a58ca")
        self.show_tab(self.tab)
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
        """Boxes on the game: yellow star, magenta ! search, green/red grass checks, orange enraged, white timers."""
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
        # right below the macro window, which stays readable (no move, no resize, no focus)
        U.SetWindowPos(U.GetParent(self.debug_win.winfo_id()), U.GetParent(self.root.winfo_id()), 0, 0, 0, 0, 0x13)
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
        for x, y in find_enraged(img):
            canvas.create_oval(x - 60, y - 60, x + 60, y + 60, outline="orange", width=3)
            canvas.create_text(x, y, text="ENRAGED", fill="orange")
        for x, y in find_timers(img):
            canvas.create_oval(x - 34, y - 34, x + 34, y + 34, outline="white", width=3)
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