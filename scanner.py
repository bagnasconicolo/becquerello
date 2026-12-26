#!/usr/bin/env python3
"""Becquerello, collimated gamma scanner: Ender 3 Pro + RadiaCode 110, with a web page for remote control.

  python3 scanner.py --setup     in front of the printer (enables the Z axis)
  python3 scanner.py             normal or remote use (Z axis locked)
  python3 scanner.py --demo      try it without hardware

Without --setup the printer moves only in X and Y. Nothing is ever heated.
"""
import argparse, base64, csv, io, json, math, os, random, secrets, threading, time, urllib.request, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "scans")
CONFIG = os.path.join(HERE, "config.json")
PAGE = os.path.join(HERE, "page.html")
XMAX = YMAX = 220.0
FEED = 2400  # mm/min


def write_json(p, d):
    with open(p + ".tmp", "w") as f:
        json.dump(d, f, indent=1)
    os.replace(p + ".tmp", p)


def load_config():
    c = {"cx": None, "cy": None, "sx": 1.0, "sy": 1.0, "key": secrets.token_urlsafe(9)}
    if os.path.exists(CONFIG):
        with open(CONFIG) as f:
            c.update(json.load(f))
    write_json(CONFIG, c)
    return c


class PositionLost(Exception):
    pass


class Printer:
    def __init__(self, port):
        import serial
        from serial.tools import list_ports
        if not port:
            c = [p.device for p in list_ports.comports()
                 if any(k in p.device for k in ("ttyUSB", "ttyACM", "usbserial", "usbmodem", "wchusb"))
                 or p.device.upper().startswith("COM")]
            if len(c) != 1:
                raise RuntimeError(f"Cannot tell which port is the printer {c}: specify it with --port")
            port = c[0]
        self.s = serial.Serial(port, 115200, timeout=1)
        time.sleep(4)  # the board restarts when the port opens
        self.s.reset_input_buffer()
        for c in ("M104 S0", "M140 S0", "M107", "G21", "G90", "M84 S0", "M204 P300 T300"):
            self.cmd(c)

    def cmd(self, c, timeout=60):
        self.s.write((c + "\n").encode())
        deadline = time.monotonic() + timeout
        out = []
        while time.monotonic() < deadline:
            r = self.s.readline().decode("ascii", "replace").strip()
            if not r:
                continue
            if r.startswith("ok"):
                return out + [r]
            if r == "start":
                raise PositionLost("the printer has restarted")
            if r.startswith("Error") or "Printer halted" in r:
                raise PositionLost(r)
            if "busy" in r:
                deadline = time.monotonic() + timeout
            out.append(r)
        raise PositionLost(f"no reply to {c}")

    def home(self):
        self.cmd("G92 Z100")          # nominal height: keeps the Z axis still
        self.cmd("G28 R0 X Y", 120)
        self.cmd("G90")

    def go(self, x, y):
        self.cmd(f"G0 X{x:.2f} Y{y:.2f} F{FEED}")
        self.cmd("M400", 90)

    def z(self, d):
        self.cmd("G91")
        try:
            self.cmd(f"G0 Z{d:.2f} F180")
            self.cmd("M400", 90)
        finally:
            self.cmd("G90")

    def close(self):
        self.s.close()


class Probe:
    def __init__(self, mac=None, quiet=False):
        self.mac, self.d, self.quiet = mac, None, quiet

    def read(self):
        try:
            if self.d is None:
                from radiacode import RadiaCode
                self.d = RadiaCode(bluetooth_mac=self.mac) if self.mac else RadiaCode()
                if self.quiet:
                    self.d.set_sound_on(False)
                    self.d.set_vibro_on(False)
            s = self.d.spectrum()
            return time.monotonic(), list(s.counts), (s.a0, s.a1, s.a2)
        except Exception:
            try:
                self.d and self.d.close()
            except Exception:
                pass
            self.d = None
            raise


class FakePrinter:
    def __init__(self):
        self.x = self.y = 0

    def home(self):
        time.sleep(.3)
        self.x = self.y = 0

    def go(self, x, y):
        time.sleep(.01)
        self.x, self.y = x, y

    def z(self, d):
        pass

    def close(self):
        pass


class FakeProbe:
    SOURCES = [(75, 75, 200, 59.5), (-45, 45, 9, 239), (-55, -50, 6, 93), (47, 5, 4, 239)]

    def __init__(self, st):
        self.st, self.c, self.t = st, [0] * 1024, time.monotonic()

    def read(self):
        n = time.monotonic()
        dt = (n - self.t) * 50
        self.t = n
        x, y = self.st.x - 110, self.st.y - 110
        for sx, sy, r, e in self.SOURCES + [(x, y, 13, None)]:
            m = r * dt * math.exp(-((x - sx) ** 2 + (y - sy) ** 2) / 2 / 25)
            for _ in range(max(0, int(random.gauss(m, math.sqrt(m) + 1e-9) + .5))):
                en = random.gauss(e, 1.05 * math.sqrt(e)) if e else 20 + random.expovariate(1 / 180)
                k = int((en - 9) / 2.4)
                if 0 <= k < 1024:
                    self.c[k] += 1
        return n, list(self.c), (9.0, 2.4, 0.0)


class Scan:
    """One folder: meta.json + points.csv (a full spectrum for every stop)."""

    def __init__(self, sid):
        self.id, self.dir = sid, os.path.join(DATA, sid)
        self.lock = threading.Lock()
        with open(os.path.join(self.dir, "meta.json")) as f:
            self.meta = json.load(f)
        m = self.meta
        self.xs = grid(m["x0"], m["x1"], m["step"])
        self.ys = grid(m["y0"], m["y1"], m["step"])
        self.acc, self.done = {}, 0
        p = os.path.join(self.dir, "points.csv")
        if os.path.exists(p):
            with open(p, newline="") as f:
                for r in csv.reader(f):
                    try:
                        if r[0] == "n" or len(r) != 8:
                            continue
                        sp = [tuple(map(int, q.split(":"))) for q in r[7].split()]
                        self._add(int(r[1]), int(r[2]), float(r[6]), sp)
                        self.done = int(r[0]) + 1
                    except ValueError:
                        continue  # line cut short by a power loss

    @staticmethod
    def create(m):
        sid = time.strftime("%Y%m%d-%H%M%S")
        os.makedirs(os.path.join(DATA, sid))
        write_json(os.path.join(DATA, sid, "meta.json"), m)
        with open(os.path.join(DATA, sid, "points.csv"), "w") as f:
            f.write("n,ix,iy,x_mm,y_mm,unix,seconds,spectrum_channel:counts\n")
        return Scan(sid)

    def _add(self, ix, iy, dt, sp):
        a = self.acc.setdefault((ix, iy), [0.0, {}])
        a[0] += dt
        for k, v in sp:
            a[1][k] = a[1].get(k, 0) + v

    def total(self):
        return len(self.xs) * len(self.ys) * self.meta["passes"]

    def point(self, n):
        """Serpentine path; n is the global index over all passes."""
        n %= len(self.xs) * len(self.ys)
        iy, k = divmod(n, len(self.xs))
        return (k if iy % 2 == 0 else len(self.xs) - 1 - k), iy

    def save(self, n, ix, iy, dt, sp):
        with self.lock:
            with open(os.path.join(self.dir, "points.csv"), "a", newline="") as f:
                csv.writer(f).writerow([n, ix, iy, self.xs[ix], self.ys[iy], int(time.time()), f"{dt:.2f}",
                                        " ".join(f"{k}:{v}" for k, v in sp)])
                f.flush()
                os.fsync(f.fileno())
            self._add(ix, iy, dt, sp)
            self.done = n + 1

    def calib(self, c):
        if "calib" not in self.meta:
            self.meta["calib"] = c
            write_json(os.path.join(self.dir, "meta.json"), self.meta)

    def channels(self, e0, e1):
        a, b, c = self.meta.get("calib", (0, 2.4, 0))
        return {k for k in range(1024) if e0 <= a + b * k + c * k * k < e1}

    def rate_map(self, e0, e1):
        ch = self.channels(e0, e1)
        with self.lock:
            return [[(lambda a: None if not a else round(sum(v for k, v in a[1].items() if k in ch) / a[0], 4))(
                self.acc.get((i, j))) for i in range(len(self.xs))] for j in range(len(self.ys))]

    def spectrum(self, ix=None, iy=None):
        with self.lock:
            v = [self.acc[(ix, iy)]] if ix is not None and (ix, iy) in self.acc else \
                ([] if ix is not None else list(self.acc.values()))
            c, t = [0] * 1024, 0.0
            for a in v:
                t += a[0]
                for k, n in a[1].items():
                    if k < 1024:
                        c[k] += n
        return {"seconds": t, "counts": c, "calib": self.meta.get("calib", (0, 2.4, 0))}


def grid(a, b, p):
    return [round(a + i * p, 3) for i in range(int(math.floor((b - a) / p + 1e-6)) + 1)]


def number(d, k, lo, hi):
    v = float(d[k])
    if not (math.isfinite(v) and lo <= v <= hi):
        raise ValueError(f"{k} must be between {lo} and {hi}")
    return v


class Engine:
    def __init__(self, a):
        self.a, self.config = a, load_config()
        self.mutex = threading.Lock()        # one motion command at a time
        self.stop = threading.Event()
        self.st = self.probe = None
        self.homed, self.phase, self.msg, self.pos = False, "idle", "", None
        self.scan = None
        os.makedirs(DATA, exist_ok=True)
        e = self.listing()
        if e:
            self.scan = Scan(e[0])
        self.probe = None if a.demo else Probe(a.mac, a.quiet)
        try:
            self.connect()
        except Exception as x:
            self.msg = f"Printer not connected: {x}"

    def listing(self):
        return sorted((d for d in os.listdir(DATA) if os.path.exists(os.path.join(DATA, d, "meta.json"))), reverse=True)

    def connect(self):
        if self.st:
            self.st.close()
            self.st = None
        self.homed = False
        self.st = FakePrinter() if self.a.demo else Printer(self.a.port)
        if self.a.demo:
            self.probe = FakeProbe(self.st)

    def machine(self, x, y):
        c = self.config
        return c["cx"] + x * c["sx"], c["cy"] + y * c["sy"]

    def inside(self, x, y):
        a, b = self.machine(x, y)
        return 0 <= a <= XMAX and 0 <= b <= YMAX

    def move(self, a, b):
        if not self.homed:
            raise ValueError("Home X and Y first")
        if not (0 <= a <= XMAX and 0 <= b <= YMAX):
            raise ValueError("Outside the printer area")
        try:
            self.st.go(a, b)
        except Exception:
            self.homed = False
            raise
        self.pos = (a, b)

    def command(self, d):
        c = d.get("cmd")
        if c == "stop":
            self.stop.set()
            return "Stopping after the current point"
        if self.phase == "scanning" or not self.mutex.acquire(blocking=False):
            raise ValueError("Busy: stop the scan first")
        release = True
        try:
            if c == "reconnect":
                self.connect()
                return "Connected: now home X and Y"
            if c == "home":
                if not self.st:
                    raise ValueError("Printer not connected")
                self.homed = False
                self.st.home()
                self.homed, self.pos = True, (0.0, 0.0)
                self.msg = ""
                return "X and Y homed"
            if c == "jog":
                if not self.pos:
                    raise ValueError("Home X and Y first")
                self.move(self.pos[0] + number(d, "dx", -50, 50), self.pos[1] + number(d, "dy", -50, 50))
                return "Done"
            if c == "z":
                if not self.a.setup:
                    raise ValueError("The Z axis is locked: it moves only with --setup, in front of the printer")
                self.st.z(number(d, "dz", -10, 10))
                return "Done"
            if c == "centre":
                if not self.pos or not self.homed:
                    raise ValueError("Home X and Y first")
                self.config["cx"], self.config["cy"] = self.pos
                write_json(CONFIG, self.config)
                return "Centre saved"
            if c == "scale":
                self.config["sx"] = number(d, "lx", 180, 220) / 200
                self.config["sy"] = number(d, "ly", 180, 220) / 200
                write_json(CONFIG, self.config)
                return "Scale saved"
            if self.config["cx"] is None:
                raise ValueError("Set the grid centre first")
            if c == "go":
                self.move(*self.machine(number(d, "x", -120, 120), number(d, "y", -120, 120)))
                return "Done"
            if not self.homed:
                raise ValueError("Home X and Y first")
            if c in ("new", "dry_run"):
                m = {k: number(d, k, -120, 120) for k in ("x0", "x1", "y0", "y1")}
                m["step"] = number(d, "step", 1, 50)
                m["dwell"] = number(d, "dwell", 1, 3600)
                m["passes"] = int(number(d, "passes", 1, 1000))
                m["name"] = str(d.get("name", ""))[:60]
                if m["x1"] < m["x0"] or m["y1"] < m["y0"]:
                    raise ValueError("Limits are reversed")
                if len(grid(m["x0"], m["x1"], m["step"])) * len(grid(m["y0"], m["y1"], m["step"])) > 20000:
                    raise ValueError("Too many points")
                outside = [(x, y) for x in (m["x0"], m["x1"]) for y in (m["y0"], m["y1"]) if not self.inside(x, y)]
                if outside:
                    raise ValueError(f"Corners out of reach of the printer: {outside}. Reduce the area")
                if c == "dry_run":
                    self.launch(self.dry_run, m)
                    release = False
                    return "Dry run started"
                self.scan = Scan.create(m)
            elif c == "resume":
                if not self.scan or self.scan.done >= self.scan.total():
                    raise ValueError("No scan to resume")
            else:
                raise ValueError("Unknown command")
            self.launch(self.run_scan)
            release = False
            return "Scan started"
        except PositionLost as x:
            self.homed = False
            raise ValueError(f"Printer: {x}. Press Reconnect, then Home X and Y")
        finally:
            if release:
                self.mutex.release()

    def launch(self, f, *a):
        self.stop.clear()
        self.phase, self.msg = "scanning", ""

        def body():
            try:
                f(*a)
                self.msg = self.msg or ("Stopped" if self.stop.is_set() else "Completed")
            except Exception as x:
                self.msg = f"Interrupted: {x}"
            finally:
                self.phase = "idle"
                self.mutex.release()
        threading.Thread(target=body, daemon=True).start()

    def dry_run(self, m):
        """Visit the edges and a line every 2 cm, without stops, to check for collisions."""
        ys = grid(m["y0"], m["y1"], 20)
        for i, y in enumerate(ys + [m["y1"]]):
            for x in ((m["x0"], m["x1"]) if i % 2 == 0 else (m["x1"], m["x0"])):
                if self.stop.is_set():
                    return
                self.move(*self.machine(x, y))

    def read(self):
        """Read the probe with retries: a USB glitch must not end the scan."""
        for i in range(20):
            try:
                return self.probe.read()
            except Exception as x:
                self.msg = f"RadiaCode not responding, attempt {i + 1}: {x or type(x).__name__}"
                if self.stop.wait(10):
                    break
        raise RuntimeError("RadiaCode unreachable")

    def run_scan(self):
        s = self.scan
        dwell = s.meta["dwell"] / (50 if self.a.demo else 1)
        while s.done < s.total() and not self.stop.is_set():
            n = s.done
            ix, iy = s.point(n)
            self.move(*self.machine(s.xs[ix], s.ys[iy]))
            t0, c0, cal = self.read()
            if self.stop.wait(dwell):
                break
            t1, c1, _ = self.read()
            dt = (t1 - t0) * (50 if self.a.demo else 1)
            if dt > 3 * s.meta["dwell"] + 30 or len(c0) != len(c1):
                continue  # the probe dropped out during the stop: repeat the point
            diff = [b - a for a, b in zip(c0, c1)]
            if min(diff) < 0:
                continue  # spectrum reset on the device: repeat the point
            s.calib(cal)
            s.save(n, ix, iy, dt, [(k, v) for k, v in enumerate(diff) if v])
            self.msg = ""

    def status(self):
        s = self.scan
        p = None
        if self.pos and self.config["cx"] is not None:
            p = [round((self.pos[0] - self.config["cx"]) / self.config["sx"], 1),
                 round((self.pos[1] - self.config["cy"]) / self.config["sy"], 1)]
        r = {"phase": self.phase, "msg": self.msg, "homed": self.homed, "pos": p, "setup": self.a.setup,
             "connected": self.st is not None, "centre": self.config["cx"] is not None,
             "webcam": self.a.webcam is not None, "scans": self.listing()}
        if s:
            r["scan"] = {"id": s.id, "meta": s.meta, "done": s.done, "total": s.total(),
                         "hours": round((s.total() - s.done) * (s.meta["dwell"] + 1.2) / 3600, 1)}
        return r


def network_photo(url):
    """Fetch a JPEG photo from a network camera (Basic authentication, if given in the URL)."""
    u = urlparse(url)
    q = urllib.request.Request(u._replace(netloc=u.netloc.rpartition("@")[2]).geturl())
    if u.username is not None:
        c = f"{unquote(u.username)}:{unquote(u.password or '')}"
        q.add_header("Authorization", "Basic " + base64.b64encode(c.encode()).decode())
    with urllib.request.urlopen(q, timeout=10) as f:
        b = f.read()
    if not b.startswith(b"\xff\xd8"):
        raise RuntimeError("the webcam did not return a photo")
    return b


def make_server(M, port):
    cache = {}

    def get_scan(sid):
        if M.scan and (not sid or sid == M.scan.id):
            return M.scan
        if sid not in M.listing():
            raise ValueError("Unknown scan")
        if sid not in cache:
            cache.clear()
            cache[sid] = Scan(sid)
        return cache[sid]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, ctype, body, name=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if name:
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, d, code=200):
            self.reply(code, "application/json", json.dumps(d).encode())

        def ok(self, q):
            k = (q.get("k") or [""])[0]
            if secrets.compare_digest(k.encode(), M.config["key"].encode()):
                return True
            time.sleep(1)
            self.send_json({"error": "Missing or wrong key"}, 403)
            return False

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self.ok(q):
                return
            g = lambda k, d=None: (q.get(k) or [d])[0]
            try:
                if u.path == "/":
                    with open(PAGE, "rb") as f:
                        return self.reply(200, "text/html; charset=utf-8", f.read())
                if u.path == "/api/status":
                    return self.send_json(M.status())
                if u.path == "/api/map":
                    s = get_scan(g("id"))
                    return self.send_json({"id": s.id, "xs": s.xs, "ys": s.ys, "meta": s.meta,
                                    "m": s.rate_map(float(g("e0", 0)), float(g("e1", 3000)))})
                if u.path == "/api/spectrum":
                    s = get_scan(g("id"))
                    return self.send_json(s.spectrum(*((int(g("ix")), int(g("iy"))) if g("ix") else ())))
                if u.path == "/download":
                    s = get_scan(g("id"))
                    b = io.BytesIO()
                    with s.lock, zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
                        for n in ("meta.json", "points.csv"):
                            z.write(os.path.join(s.dir, n), f"{s.id}/{n}")
                    return self.reply(200, "application/zip", b.getvalue(), f"scan_{s.id}.zip")
                if u.path == "/photo" and M.a.webcam is not None:
                    if not M.a.webcam.isdigit():
                        return self.reply(200, "image/jpeg", network_photo(M.a.webcam))
                    import cv2
                    v = cv2.VideoCapture(int(M.a.webcam))
                    try:
                        for _ in range(8):
                            ok, im = v.read()
                    finally:
                        v.release()
                    if not ok:
                        raise RuntimeError("webcam unavailable")
                    return self.reply(200, "image/jpeg", cv2.imencode(".jpg", im)[1].tobytes())
                self.send_json({"error": "Not found"}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as x:
                self.send_json({"error": str(x)}, 400)

        def do_POST(self):
            u = urlparse(self.path)
            if not self.ok(parse_qs(u.query)):
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                if u.path != "/api/command" or n > 10000:
                    raise ValueError("Invalid request")
                self.send_json({"ok": M.command(json.loads(self.rfile.read(n)))})
            except Exception as x:
                self.send_json({"error": str(x)}, 400)

    return ThreadingHTTPServer(("0.0.0.0", port), H)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--setup", action="store_true", help="enable Z movements (only in front of the printer)")
    p.add_argument("--port", help="serial port of the printer, e.g. /dev/ttyUSB0")
    p.add_argument("--mac", help="Bluetooth address of the RadiaCode (USB is the default)")
    p.add_argument("--webcam", help="USB webcam number, e.g. 0 (needs opencv), or "
                   "address of a JPEG photo on the network, e.g. http://user:password@IP/image/jpeg.cgi")
    p.add_argument("--quiet", action="store_true", help="turn off RadiaCode sound and vibration")
    p.add_argument("--http", type=int, default=8080)
    p.add_argument("--demo", action="store_true")
    a = p.parse_args()
    M = Engine(a)
    s = make_server(M, a.http)
    print(f"\nControl page:  http://ADDRESS-OF-THIS-COMPUTER:{a.http}/?k={M.config['key']}\n")
    if M.msg:
        print(M.msg)
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        M.stop.set()
        print("Closing")


if __name__ == "__main__":
    main()
