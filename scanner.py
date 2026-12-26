#!/usr/bin/env python3
"""Scanner gamma: Ender 3 Pro + RadiaCode 110, con pagina web per il controllo a distanza.

  python3 scanner.py --setup     la sera, davanti alla stampante (abilita la Z)
  python3 scanner.py             uso normale / a distanza (la Z e' bloccata)
  python3 scanner.py --demo      prova senza hardware

La stampante si muove SOLO in X e Y; niente viene mai scaldato.
"""
import argparse, base64, csv, io, json, math, os, random, secrets, threading, time, urllib.request, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

QUI = os.path.dirname(os.path.abspath(__file__))
DATI = os.path.join(QUI, "scansioni")
CONF = os.path.join(QUI, "config.json")
PAGINA = os.path.join(QUI, "pagina.html")
XMAX = YMAX = 220.0
FEED = 2400  # mm/min


def scrivi_json(p, d):
    with open(p + ".tmp", "w") as f:
        json.dump(d, f, indent=1)
    os.replace(p + ".tmp", p)


def carica_conf():
    c = {"cx": None, "cy": None, "sx": 1.0, "sy": 1.0, "chiave": secrets.token_urlsafe(9)}
    if os.path.exists(CONF):
        with open(CONF) as f:
            c.update(json.load(f))
    scrivi_json(CONF, c)
    return c


# ---------------------------------------------------------------- hardware
class PosizionePersa(Exception):
    pass


class Stampante:
    def __init__(self, porta):
        import serial
        from serial.tools import list_ports
        if not porta:
            c = [p.device for p in list_ports.comports()
                 if any(k in p.device for k in ("ttyUSB", "ttyACM", "usbserial", "usbmodem", "wchusb"))
                 or p.device.upper().startswith("COM")]
            if len(c) != 1:
                raise RuntimeError(f"Porta della stampante non univoca {c}: indicala con --porta")
            porta = c[0]
        self.s = serial.Serial(porta, 115200, timeout=1)
        time.sleep(4)  # la scheda si riavvia all'apertura della porta
        self.s.reset_input_buffer()
        for c in ("M104 S0", "M140 S0", "M107", "G21", "G90", "M84 S0", "M204 P300 T300"):
            self.cmd(c)

    def cmd(self, c, timeout=60):
        self.s.write((c + "\n").encode())
        fine = time.monotonic() + timeout
        out = []
        while time.monotonic() < fine:
            r = self.s.readline().decode("ascii", "replace").strip()
            if not r:
                continue
            if r.startswith("ok"):
                return out + [r]
            if r == "start":
                raise PosizionePersa("la stampante si e' riavviata")
            if r.startswith("Error") or "Printer halted" in r:
                raise PosizionePersa(r)
            if "busy" in r:
                fine = time.monotonic() + timeout
            out.append(r)
        raise PosizionePersa(f"nessuna risposta a {c}")

    def azzera(self):
        self.cmd("G92 Z100")          # quota fittizia: evita che la Z si muova
        self.cmd("G28 R0 X Y", 120)
        self.cmd("G90")

    def vai(self, x, y):
        self.cmd(f"G0 X{x:.2f} Y{y:.2f} F{FEED}")
        self.cmd("M400", 90)

    def z(self, d):
        self.cmd("G91")
        try:
            self.cmd(f"G0 Z{d:.2f} F180")
            self.cmd("M400", 90)
        finally:
            self.cmd("G90")

    def chiudi(self):
        self.s.close()


class Sonda:
    def __init__(self, mac=None, silenzio=False):
        self.mac, self.d, self.silenzio = mac, None, silenzio

    def leggi(self):
        try:
            if self.d is None:
                from radiacode import RadiaCode
                self.d = RadiaCode(bluetooth_mac=self.mac) if self.mac else RadiaCode()
                if self.silenzio:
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


class FintaStampante:
    def __init__(self):
        self.x = self.y = 0

    def azzera(self):
        time.sleep(.3)
        self.x = self.y = 0

    def vai(self, x, y):
        time.sleep(.01)
        self.x, self.y = x, y

    def z(self, d):
        pass

    def chiudi(self):
        pass


class FintaSonda:
    SORG = [(75, 75, 200, 59.5), (-45, 45, 9, 239), (-55, -50, 6, 93), (47, 5, 4, 239)]

    def __init__(self, st):
        self.st, self.c, self.t = st, [0] * 1024, time.monotonic()

    def leggi(self):
        n = time.monotonic()
        dt = (n - self.t) * 50
        self.t = n
        x, y = self.st.x - 110, self.st.y - 110
        for sx, sy, r, e in self.SORG + [(x, y, 13, None)]:
            m = r * dt * math.exp(-((x - sx) ** 2 + (y - sy) ** 2) / 2 / 25)
            for _ in range(max(0, int(random.gauss(m, math.sqrt(m) + 1e-9) + .5))):
                en = random.gauss(e, 1.05 * math.sqrt(e)) if e else 20 + random.expovariate(1 / 180)
                k = int((en - 9) / 2.4)
                if 0 <= k < 1024:
                    self.c[k] += 1
        return n, list(self.c), (9.0, 2.4, 0.0)


# ---------------------------------------------------------------- scansione
class Scansione:
    """Una cartella: meta.json + punti.csv (uno spettro completo per ogni sosta)."""

    def __init__(self, sid):
        self.id, self.dir = sid, os.path.join(DATI, sid)
        self.lock = threading.Lock()
        with open(os.path.join(self.dir, "meta.json")) as f:
            self.meta = json.load(f)
        m = self.meta
        self.xs = griglia(m["x0"], m["x1"], m["passo"])
        self.ys = griglia(m["y0"], m["y1"], m["passo"])
        self.acc, self.fatti = {}, 0
        p = os.path.join(self.dir, "punti.csv")
        if os.path.exists(p):
            with open(p, newline="") as f:
                for r in csv.reader(f):
                    try:
                        if r[0] == "n" or len(r) != 8:
                            continue
                        sp = [tuple(map(int, q.split(":"))) for q in r[7].split()]
                        self._somma(int(r[1]), int(r[2]), float(r[6]), sp)
                        self.fatti = int(r[0]) + 1
                    except ValueError:
                        continue  # riga troncata da uno spegnimento

    @staticmethod
    def nuova(m):
        sid = time.strftime("%Y%m%d-%H%M%S")
        os.makedirs(os.path.join(DATI, sid))
        scrivi_json(os.path.join(DATI, sid, "meta.json"), m)
        with open(os.path.join(DATI, sid, "punti.csv"), "w") as f:
            f.write("n,ix,iy,x_mm,y_mm,unix,secondi,spettro_canale:conteggi\n")
        return Scansione(sid)

    def _somma(self, ix, iy, dt, sp):
        a = self.acc.setdefault((ix, iy), [0.0, {}])
        a[0] += dt
        for k, v in sp:
            a[1][k] = a[1].get(k, 0) + v

    def totale(self):
        return len(self.xs) * len(self.ys) * self.meta["passate"]

    def punto(self, n):
        """Percorso a serpentina; n e' l'indice globale su tutte le passate."""
        n %= len(self.xs) * len(self.ys)
        iy, k = divmod(n, len(self.xs))
        return (k if iy % 2 == 0 else len(self.xs) - 1 - k), iy

    def salva(self, n, ix, iy, dt, sp):
        with self.lock:
            with open(os.path.join(self.dir, "punti.csv"), "a", newline="") as f:
                csv.writer(f).writerow([n, ix, iy, self.xs[ix], self.ys[iy], int(time.time()), f"{dt:.2f}",
                                        " ".join(f"{k}:{v}" for k, v in sp)])
                f.flush()
                os.fsync(f.fileno())
            self._somma(ix, iy, dt, sp)
            self.fatti = n + 1

    def calib(self, c):
        if "calib" not in self.meta:
            self.meta["calib"] = c
            scrivi_json(os.path.join(self.dir, "meta.json"), self.meta)

    def canali(self, e0, e1):
        a, b, c = self.meta.get("calib", (0, 2.4, 0))
        return {k for k in range(1024) if e0 <= a + b * k + c * k * k < e1}

    def mappa(self, e0, e1):
        ch = self.canali(e0, e1)
        with self.lock:
            return [[(lambda a: None if not a else round(sum(v for k, v in a[1].items() if k in ch) / a[0], 4))(
                self.acc.get((i, j))) for i in range(len(self.xs))] for j in range(len(self.ys))]

    def spettro(self, ix=None, iy=None):
        with self.lock:
            v = [self.acc[(ix, iy)]] if ix is not None and (ix, iy) in self.acc else \
                ([] if ix is not None else list(self.acc.values()))
            c, t = [0] * 1024, 0.0
            for a in v:
                t += a[0]
                for k, n in a[1].items():
                    if k < 1024:
                        c[k] += n
        return {"secondi": t, "conteggi": c, "calib": self.meta.get("calib", (0, 2.4, 0))}


def griglia(a, b, p):
    return [round(a + i * p, 3) for i in range(int(math.floor((b - a) / p + 1e-6)) + 1)]


def numero(d, k, lo, hi):
    v = float(d[k])
    if not (math.isfinite(v) and lo <= v <= hi):
        raise ValueError(f"{k} deve stare tra {lo} e {hi}")
    return v


class Motore:
    def __init__(self, a):
        self.a, self.conf = a, carica_conf()
        self.mutex = threading.Lock()        # un solo comando di movimento alla volta
        self.stop = threading.Event()
        self.st = self.sonda = None
        self.azzerata, self.fase, self.msg, self.pos = False, "ferma", "", None
        self.scan = None
        os.makedirs(DATI, exist_ok=True)
        e = self.elenco()
        if e:
            self.scan = Scansione(e[0])
        self.sonda = None if a.demo else Sonda(a.mac, a.silenzioso)
        try:
            self.collega()
        except Exception as x:
            self.msg = f"Stampante non collegata: {x}"

    def elenco(self):
        return sorted((d for d in os.listdir(DATI) if os.path.exists(os.path.join(DATI, d, "meta.json"))), reverse=True)

    def collega(self):
        if self.st:
            self.st.chiudi()
            self.st = None
        self.azzerata = False
        self.st = FintaStampante() if self.a.demo else Stampante(self.a.porta)
        if self.a.demo:
            self.sonda = FintaSonda(self.st)

    def macchina(self, x, y):
        c = self.conf
        return c["cx"] + x * c["sx"], c["cy"] + y * c["sy"]

    def dentro(self, x, y):
        a, b = self.macchina(x, y)
        return 0 <= a <= XMAX and 0 <= b <= YMAX

    def muovi(self, a, b):
        if not self.azzerata:
            raise ValueError("Prima azzera X e Y")
        if not (0 <= a <= XMAX and 0 <= b <= YMAX):
            raise ValueError("Fuori dall'area della stampante")
        try:
            self.st.vai(a, b)
        except Exception:
            self.azzerata = False
            raise
        self.pos = (a, b)

    def comando(self, d):
        c = d.get("cmd")
        if c == "ferma":
            self.stop.set()
            return "Mi fermo al termine del punto in corso"
        if self.fase == "scansione" or not self.mutex.acquire(blocking=False):
            raise ValueError("Occupata: prima ferma la scansione")
        lascia = True
        try:
            if c == "ricollega":
                self.collega()
                return "Collegata: ora azzera X e Y"
            if c == "azzera":
                if not self.st:
                    raise ValueError("Stampante non collegata")
                self.azzerata = False
                self.st.azzera()
                self.azzerata, self.pos = True, (0.0, 0.0)
                self.msg = ""
                return "X e Y azzerati"
            if c == "sposta":
                if not self.pos:
                    raise ValueError("Prima azzera X e Y")
                self.muovi(self.pos[0] + numero(d, "dx", -50, 50), self.pos[1] + numero(d, "dy", -50, 50))
                return "Fatto"
            if c == "z":
                if not self.a.setup:
                    raise ValueError("La Z e' bloccata: si muove solo con --setup, davanti alla stampante")
                self.st.z(numero(d, "dz", -10, 10))
                return "Fatto"
            if c == "centro":
                if not self.pos or not self.azzerata:
                    raise ValueError("Prima azzera X e Y")
                self.conf["cx"], self.conf["cy"] = self.pos
                scrivi_json(CONF, self.conf)
                return "Centro salvato"
            if c == "scala":
                self.conf["sx"] = numero(d, "lx", 180, 220) / 200
                self.conf["sy"] = numero(d, "ly", 180, 220) / 200
                scrivi_json(CONF, self.conf)
                return "Scala salvata"
            if self.conf["cx"] is None:
                raise ValueError("Prima salva il centro della griglia")
            if c == "vai":
                self.muovi(*self.macchina(numero(d, "x", -120, 120), numero(d, "y", -120, 120)))
                return "Fatto"
            if not self.azzerata:
                raise ValueError("Prima azzera X e Y")
            if c in ("nuova", "giro"):
                m = {k: numero(d, k, -120, 120) for k in ("x0", "x1", "y0", "y1")}
                m["passo"] = numero(d, "passo", 1, 50)
                m["sosta"] = numero(d, "sosta", 1, 3600)
                m["passate"] = int(numero(d, "passate", 1, 1000))
                m["nome"] = str(d.get("nome", ""))[:60]
                if m["x1"] < m["x0"] or m["y1"] < m["y0"]:
                    raise ValueError("Limiti invertiti")
                if len(griglia(m["x0"], m["x1"], m["passo"])) * len(griglia(m["y0"], m["y1"], m["passo"])) > 20000:
                    raise ValueError("Troppi punti")
                fuori = [(x, y) for x in (m["x0"], m["x1"]) for y in (m["y0"], m["y1"]) if not self.dentro(x, y)]
                if fuori:
                    raise ValueError(f"Angoli non raggiungibili dalla stampante: {fuori}. Riduci l'area")
                if c == "giro":
                    self.avvia(self.giro, m)
                    lascia = False
                    return "Giro di prova avviato"
                self.scan = Scansione.nuova(m)
            elif c == "riprendi":
                if not self.scan or self.scan.fatti >= self.scan.totale():
                    raise ValueError("Nessuna scansione da riprendere")
            else:
                raise ValueError("Comando sconosciuto")
            self.avvia(self.scansiona)
            lascia = False
            return "Scansione avviata"
        except PosizionePersa as x:
            self.azzerata = False
            raise ValueError(f"Stampante: {x}. Premi Ricollega e poi Azzera")
        finally:
            if lascia:
                self.mutex.release()

    def avvia(self, f, *a):
        self.stop.clear()
        self.fase, self.msg = "scansione", ""

        def corpo():
            try:
                f(*a)
                self.msg = self.msg or ("Fermata" if self.stop.is_set() else "Completata")
            except Exception as x:
                self.msg = f"Interrotta: {x}"
            finally:
                self.fase = "ferma"
                self.mutex.release()
        threading.Thread(target=corpo, daemon=True).start()

    def giro(self, m):
        """Tocca bordi e righe ogni 2 cm, senza soste, per controllare gli ingombri."""
        ys = griglia(m["y0"], m["y1"], 20)
        for i, y in enumerate(ys + [m["y1"]]):
            for x in ((m["x0"], m["x1"]) if i % 2 == 0 else (m["x1"], m["x0"])):
                if self.stop.is_set():
                    return
                self.muovi(*self.macchina(x, y))

    def leggi(self):
        """Lettura della sonda con tentativi: un disturbo USB non deve fermare tutto."""
        for i in range(20):
            try:
                return self.sonda.leggi()
            except Exception as x:
                self.msg = f"RadiaCode non risponde, tentativo {i + 1}: {x or type(x).__name__}"
                if self.stop.wait(10):
                    break
        raise RuntimeError("RadiaCode non raggiungibile")

    def scansiona(self):
        s = self.scan
        sosta = s.meta["sosta"] / (50 if self.a.demo else 1)
        while s.fatti < s.totale() and not self.stop.is_set():
            n = s.fatti
            ix, iy = s.punto(n)
            self.muovi(*self.macchina(s.xs[ix], s.ys[iy]))
            t0, c0, cal = self.leggi()
            if self.stop.wait(sosta):
                break
            t1, c1, _ = self.leggi()
            dt = (t1 - t0) * (50 if self.a.demo else 1)
            if dt > 3 * s.meta["sosta"] + 30 or len(c0) != len(c1):
                continue  # la sonda e' caduta durante la sosta: ripeti il punto
            diff = [b - a for a, b in zip(c0, c1)]
            if min(diff) < 0:
                continue  # spettro azzerato sul dispositivo: ripeti il punto
            s.calib(cal)
            s.salva(n, ix, iy, dt, [(k, v) for k, v in enumerate(diff) if v])
            self.msg = ""

    def stato(self):
        s = self.scan
        p = None
        if self.pos and self.conf["cx"] is not None:
            p = [round((self.pos[0] - self.conf["cx"]) / self.conf["sx"], 1),
                 round((self.pos[1] - self.conf["cy"]) / self.conf["sy"], 1)]
        r = {"fase": self.fase, "msg": self.msg, "azzerata": self.azzerata, "pos": p, "setup": self.a.setup,
             "collegata": self.st is not None, "centro": self.conf["cx"] is not None,
             "webcam": self.a.webcam is not None, "scansioni": self.elenco()}
        if s:
            r["scan"] = {"id": s.id, "meta": s.meta, "fatti": s.fatti, "totale": s.totale(),
                         "ore": round((s.totale() - s.fatti) * (s.meta["sosta"] + 1.2) / 3600, 1)}
        return r


# ---------------------------------------------------------------- web
def foto_rete(url):
    """Scarica una foto JPEG da una telecamera di rete (accesso Basic, se indicato nell'URL)."""
    u = urlparse(url)
    q = urllib.request.Request(u._replace(netloc=u.netloc.rpartition("@")[2]).geturl())
    if u.username is not None:
        c = f"{unquote(u.username)}:{unquote(u.password or '')}"
        q.add_header("Authorization", "Basic " + base64.b64encode(c.encode()).decode())
    with urllib.request.urlopen(q, timeout=10) as f:
        b = f.read()
    if not b.startswith(b"\xff\xd8"):
        raise RuntimeError("la webcam non ha restituito una foto")
    return b


def crea_server(M, porta):
    cache = {}

    def prendi(sid):
        if M.scan and (not sid or sid == M.scan.id):
            return M.scan
        if sid not in M.elenco():
            raise ValueError("Scansione sconosciuta")
        if sid not in cache:
            cache.clear()
            cache[sid] = Scansione(sid)
        return cache[sid]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def esci(self, cod, tipo, corpo, nome=None):
            self.send_response(cod)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if nome:
                self.send_header("Content-Disposition", f'attachment; filename="{nome}"')
            self.end_headers()
            self.wfile.write(corpo)

        def js(self, d, cod=200):
            self.esci(cod, "application/json", json.dumps(d).encode())

        def ok(self, q):
            k = (q.get("k") or [""])[0]
            if secrets.compare_digest(k.encode(), M.conf["chiave"].encode()):
                return True
            time.sleep(1)
            self.js({"errore": "Chiave mancante o errata"}, 403)
            return False

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self.ok(q):
                return
            g = lambda k, d=None: (q.get(k) or [d])[0]
            try:
                if u.path == "/":
                    with open(PAGINA, "rb") as f:
                        return self.esci(200, "text/html; charset=utf-8", f.read())
                if u.path == "/api/stato":
                    return self.js(M.stato())
                if u.path == "/api/mappa":
                    s = prendi(g("id"))
                    return self.js({"id": s.id, "xs": s.xs, "ys": s.ys, "meta": s.meta,
                                    "m": s.mappa(float(g("e0", 0)), float(g("e1", 3000)))})
                if u.path == "/api/spettro":
                    s = prendi(g("id"))
                    return self.js(s.spettro(*((int(g("ix")), int(g("iy"))) if g("ix") else ())))
                if u.path == "/scarica":
                    s = prendi(g("id"))
                    b = io.BytesIO()
                    with s.lock, zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
                        for n in ("meta.json", "punti.csv"):
                            z.write(os.path.join(s.dir, n), f"{s.id}/{n}")
                    return self.esci(200, "application/zip", b.getvalue(), f"scansione_{s.id}.zip")
                if u.path == "/foto" and M.a.webcam is not None:
                    if not M.a.webcam.isdigit():
                        return self.esci(200, "image/jpeg", foto_rete(M.a.webcam))
                    import cv2
                    v = cv2.VideoCapture(int(M.a.webcam))
                    try:
                        for _ in range(8):
                            ok, im = v.read()
                    finally:
                        v.release()
                    if not ok:
                        raise RuntimeError("webcam non disponibile")
                    return self.esci(200, "image/jpeg", cv2.imencode(".jpg", im)[1].tobytes())
                self.js({"errore": "Non trovato"}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as x:
                self.js({"errore": str(x)}, 400)

        def do_POST(self):
            u = urlparse(self.path)
            if not self.ok(parse_qs(u.query)):
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                if u.path != "/api/comando" or n > 10000:
                    raise ValueError("Richiesta non valida")
                self.js({"ok": M.comando(json.loads(self.rfile.read(n)))})
            except Exception as x:
                self.js({"errore": str(x)}, 400)

    return ThreadingHTTPServer(("0.0.0.0", porta), H)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--setup", action="store_true", help="abilita i movimenti Z (solo davanti alla stampante)")
    p.add_argument("--porta", help="porta seriale della stampante, es. /dev/ttyUSB0")
    p.add_argument("--mac", help="indirizzo Bluetooth del RadiaCode (di norma si usa l'USB)")
    p.add_argument("--webcam", help="numero della webcam USB, es. 0 (richiede opencv), oppure "
                   "indirizzo di una foto JPEG in rete, es. http://utente:password@IP/image/jpeg.cgi")
    p.add_argument("--silenzioso", action="store_true", help="spegne suoni e vibrazione del RadiaCode")
    p.add_argument("--http", type=int, default=8080)
    p.add_argument("--demo", action="store_true")
    a = p.parse_args()
    M = Motore(a)
    s = crea_server(M, a.http)
    print(f"\nPagina di controllo:  http://INDIRIZZO-DI-QUESTO-COMPUTER:{a.http}/?k={M.conf['chiave']}\n")
    if M.msg:
        print(M.msg)
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        M.stop.set()
        print("Chiusura")


if __name__ == "__main__":
    main()
