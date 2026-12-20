#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
zi2_imager.py — Zi² v2 : imagerie AFM multicanal synchronisée TTL (HF2LI)

Évolution de Zi² (Adrianos Sidiras Galante & David Albertini, INL 2020) :
- acquisition par le module Data Acquisition en mode grille (1 trigger DIO = 1 ligne),
  géré dans l'instrument ; Python ne lit que les lignes finies -> mémoire bornée ;
- multithread : fil d'acquisition, fil serveur web, sauvegarde asynchrone ;
- interface web locale (navigateur) : images qui se construisent ligne par ligne ;
- pas de matplotlib/Tkinter -> léger et rapide.

TTL (façade HF2LI, câbles coax 50 ohms) :
- Start Of Line  -> DIO bit 0
- Start Of Frame  -> DIO bit 1

Usage :
  python zi2_imager.py            -> interface sur http://127.0.0.1:8050
  python zi2_imager.py --sim     -> mode simulation (sans HF2LI, pour tester)
  python zi2_imager.py --diag    -> diagnostic connexion + nœuds du module DAQ

Licence : GNU GPL-3.0 ou, au choix, CeCILL v2.1 (voir README.md et LICENSE).
Hommage : Zi² a été créé au CNRS/INL en 2020 par Adrianos Sidiras Galante,
dont le travail est à l'origine directe de ce logiciel.
"""

import json
import math
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ----------------------------- Configuration -----------------------------
CONF_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zi2_config.json")

DEFAULT_CONF = {
    "host": "localhost",
    "port": 8005,             # Data Server HF2LI (API level 1)
    "api_level": 1,
    "device": "dev1413",
    "sol_bit": 0,             # bit DIO start of line
    "sof_bit": 1,             # bit DIO start of frame (statut/alignement)
    "size": 256,              # pixels par ligne
    "line_freq": 1.0,         # fréquence de balayage du microscope (Hz) :
                              # 1 ligne = 1 trace + 1 retrace = 1 cycle à line_freq
    "mode": "trace",          # trace | retrace | both
    "channels": [             # canaux affichés/sauvegardés
        {"demod": 0, "signal": "r"},
        {"demod": 0, "signal": "theta"},
        {"demod": 1, "signal": "r"}
    ],
    "cmap": "viridis",
    "autosave": True,
    "sample_name": "sample",
    "web_port": 8050
}

SIZE_MIN, SIZE_MAX = 31, 4096
FREQ_MIN, FREQ_MAX = 0.1, 8.0
POLL_S = 0.05           # période de lecture du module (s)
WEB_REFRESH_S = 0.05    # anti-spam réponses /data

try:
    import numpy as np
except ImportError:
    print("numpy requis : pip install numpy"); sys.exit(1)
try:
    import zhinst.core
except ImportError:
    print("zhinst requis : pip install zhinst"); sys.exit(1)
try:
    import gwyfile                # optionnel (pip install gwyfile)
    from gwyfile import save as gwy_save
    from gwyfile.objects import GwyContainer, GwyDataField
    HAVE_GWY = True
except ImportError:
    HAVE_GWY = False

# ----------------------------- Utilitaires ------------------------------

def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_conf():
    conf = dict(DEFAULT_CONF)
    if os.path.isfile(CONF_PATH):
        try:
            with open(CONF_PATH, encoding="utf-8") as f:
                conf.update(json.load(f))
        except Exception as e:
            log(f"config illisible ({e}), défauts utilisés")
    return conf


def save_conf(conf):
    with open(CONF_PATH, "w", encoding="utf-8") as f:
        json.dump(conf, f, indent=2, ensure_ascii=False)


def subscribe_path(dev, ch):
    """Nœud auquel le module DAQ s'abonne pour un canal (module ancienne génération)."""
    s, d = ch["signal"], ch["demod"]
    if s in ("r", "theta", "x", "y", "frequency"):
        return f"/{dev}/demods/{d}/sample"
    if s in ("auxin0", "auxin1"):
        return f"/{dev}/auxins/0/sample"
    raise ValueError(s)


def channel_key(ch):
    return f"demod{ch['demod']}_{ch['signal']}"


# ----------------------------- Backend -----------------------------------

class Backend:
    def __init__(self, conf, sim=False):
        self.conf = conf
        self.sim = sim
        self.lock = threading.RLock()
        self.status = "idle"
        self.error = ""
        self.logs = []
        self.daq = None
        self.module = None
        self.running = False
        self.stop_event = threading.Event()
        self.gen = 0                  # génération d'acquisition (tue les fils fantômes)
        self.acq_thread = None
        self.save_thread = None
        self.save_queue = []
        # état image
        self.frames = {}       # key -> dict(data=np[rows,cols], cursor=int)
        self.frame_count = 0
        self.line_count = 0
        self.t0 = None
        self.version = ""

    # ---- infra
    def add_log(self, msg):
        self.logs.append(f"{time.strftime('%H:%M:%S')} {msg}")
        self.logs = self.logs[-200:]
        log(msg)

    def connect(self):
        if self.daq is not None:
            return
        self.add_log(f"connexion Data Server {self.conf['host']}:{self.conf['port']}...")
        self.daq = zhinst.core.ziDAQServer(self.conf["host"], self.conf["port"],
                                           self.conf["api_level"])
        self.version = str(self.daq.version())
        self.add_log(f"Data Server {self.version}")
        try:  # connexion explicite de l'appareil si l'API l'expose
            if hasattr(self.daq, "connectDevice"):
                self.daq.connectDevice(self.conf["device"], "")
        except Exception:
            pass
        self.module = self.daq.dataAcquisitionModule()
        self.add_log("module Data Acquisition chargé")

    def _set(self, *pairs):
        """module.set robuste : tente plusieurs noms, log ce qui marche."""
        for name, value in pairs:
            try:
                self.module.set(name, value)
                self.add_log(f"  set {name} = {value}")
            except Exception as e:
                self.add_log(f"  !! set {name} = {value} -> {e}")

    # ---- acquisition
    def start(self):
        with self.lock:
            if self.running:
                return
            if not self.sim:
                self.connect()
            conf = self.conf
            size = max(SIZE_MIN, min(SIZE_MAX, int(conf["size"])))
            rows = size * 2  # trace + retrace
            m = self.module
            self.add_log(f"démarrage acquisition {size}x{size}, "
                         f"ligne {conf['line_freq']} Hz, {len(conf['channels'])} canal(aux)")
            if not self.sim:
                m.set("device", conf["device"])
            # module DAQ ancienne génération (HF2) : noms courts, canaux via subscribe()
            if not self.sim:
                self._set(("type", 0),
                      ("triggernode", f"/{conf['device']}/dios/0/input"),
                      ("bitmask", 1 << conf["sol_bit"]),
                      ("edge", "rise"),
                      ("level", 0),
                      ("grid/mode", 4),            # grille remplie par trigger
                      ("grid/cols", size),         # pixels par ligne
                      ("grid/rows", rows),          # lignes (trace + retrace)
                      ("grid/overwrite", 0),
                      ("duration", 0.5 / conf["line_freq"]),  # durée d'une ligne (s)
                      ("historylength", 1),
                      ("saveonread", 0),
                      ("preview", 0),
                      ("endless", 1))
            # avertissement si le débit des démods est trop faible pour la ligne
            for ch in (conf["channels"] if not self.sim else []):
                try:
                    rate = self.daq.getDouble(
                        f"/{conf['device']}/demods/{ch['demod']}/rate")
                    need = size * conf["line_freq"] * 2
                    if rate < need:
                        self.add_log(f"  !! demod {ch['demod']} : rate {rate:.1f} S/s < "
                                     f"{need:.1f} S/s requis — augmente le rate dans LabOne")
                except Exception:
                    pass  # nœud éventuellement indisponible
            if not self.sim:
                try:
                    m.execute()
                except Exception as e:
                    self.status = "error"
                    self.error = f"execute: {e}"
                    self.add_log(self.error)
                    return
            if not self.sim:
                for ch in conf["channels"]:
                    path = subscribe_path(conf["device"], ch)
                    try:
                        m.subscribe(path)
                        self.add_log(f"  subscribe {path}")
                    except Exception as e:
                        self.add_log(f"  !! subscribe {path} -> {e}")
            else:
                self.add_log("mode simulation : lignes générées localement")
            self.frames = {}
            for ch in conf["channels"]:
                self.frames[channel_key(ch)] = {"data": np.zeros((rows, size)),
                                                "cursor": 0, "seq": 0}
            self.frame_count = 0
            self.line_count = 0
            self.error = ""
            self.t0 = time.time()
            self.running = True
            self.stop_event.clear()
            self.status = "running"
            self.gen += 1
            loop = self._sim_loop if self.sim else self._acq_loop
            self.acq_thread = threading.Thread(target=loop, args=(self.gen,),
                                               daemon=True)
            self.acq_thread.start()
            self.save_thread = threading.Thread(target=self._save_loop, daemon=True)
            self.save_thread.start()
            self.add_log("acquisition lancée")

    def stop(self):
        self.running = False
        self.stop_event.set()          # réveille immédiatement les fils d'attente
        if self.module is not None:
            try:
                self.module.finish()
            except Exception:
                pass
        self.status = "idle"
        self.add_log("acquisition arrêtée")

    def _sim_loop(self, gen):
        """Mode simulation : génère de fausses lignes avec un motif réaliste."""
        rng = np.random.default_rng()
        conf = self.conf
        size = max(SIZE_MIN, min(SIZE_MAX, int(conf["size"])))
        rows = size * 2
        x = np.linspace(0.0, 4.0 * np.pi, size)
        # motif simulé (cercles concentriques + structure fine)
        yy, xx = np.mgrid[0:size, 0:size]
        base = np.sin(np.sqrt((xx - size / 2) ** 2 + (yy - size / 2) ** 2) * 0.4) \
            + 0.3 * np.sin(xx * 0.35) * np.cos(yy * 0.3)
        row_i = 0
        while self.running and self.gen == gen:
            t0 = time.time()
            with self.lock:
                if row_i >= rows:            # image complète
                    self._frame_complete()
                    row_i = 0
                # une ligne (trace ou retrace) par itération
                y = row_i / 2
                line = base[int(y) % size] + 0.05 * rng.standard_normal(size)
                for key, fr in self.frames.items():
                    if key.endswith("_theta"):
                        fr["data"][row_i] = np.degrees(
                            np.arctan2(line, 0.9 + 0.4 * np.cos(x + y / 7)))
                    elif key.endswith("_frequency"):
                        fr["data"][row_i] = 1e6 + 2e3 * line
                    else:
                        fr["data"][row_i] = line
                    fr["cursor"] = row_i + 1
                row_i += 1
                self.line_count = row_i
            # cadence : 2 lignes (trace+retrace) par période de ligne ;
            # l'événement d'arrêt réveille l'attente immédiatement
            period = 1.0 / (2 * float(conf["line_freq"]))
            self.stop_event.wait(max(0.0, period - (time.time() - t0)))

    def _acq_loop(self, gen):
        while self.running and self.gen == gen:
            try:
                result = self.module.read(True)   # lecture avec vidage -> mémoire bornée
            except Exception as e:
                self.error = str(e)
                self.add_log(f"read: {e}")
                self.stop_event.wait(0.5)
                continue
            if not result:
                self.stop_event.wait(POLL_S)
                continue
            with self.lock:
                grids = self._extract_grids(result)
                for key, grid in grids.items():
                    fr = self.frames.get(key)
                    if fr is None or not isinstance(grid, np.ndarray) or grid.ndim != 2:
                        continue
                    prev = fr["cursor"]
                    n = grid.shape[0]
                    if n < prev:
                        # la grille a rebouclé -> image complète
                        self._frame_complete()
                        fr = self.frames[key]
                        prev = 0
                    n2 = min(n, fr["data"].shape[0])
                    if n2 > prev:
                        fr["data"][prev:n2, :] = grid[prev:n2]
                        fr["cursor"] = n2
                self.line_count = max((fr["cursor"] for fr in self.frames.values()),
                                      default=0)
            self.stop_event.wait(POLL_S)

    def _extract_grids(self, result):
        """Normalise la sortie du module en {canal: np.array 2D}.

        Le module ancien s'abonne à /demods/n/sample et /auxins/0/sample ;
        les grilles portent le nom du champ (x, y, r, ...) dans leur chemin.
        """
        import re
        arrays = {}

        def walk(obj, path=""):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    walk(v, f"{path}/{k}")
            elif isinstance(obj, (list, tuple)):
                for i, v in enumerate(obj):
                    walk(v, f"{path}/{i}")
            elif isinstance(obj, np.ndarray) and obj.ndim == 2:
                arrays[path] = obj

        walk(result)
        # indexe les grilles par (n° demod, champ) ou auxin
        demod_fields = {}
        auxin_fields = {}
        for path, arr in arrays.items():
            m = re.search(r"demods/(\d+)/sample\.?/?([a-z0-9]*)", path)
            if m:
                demod_fields[(int(m.group(1)), m.group(2))] = arr
                continue
            m = re.search(r"auxins?/(\d+)/sample\.?/?([a-z0-9]*)", path)
            if m:
                auxin_fields[(int(m.group(1)), m.group(2))] = arr

        def compute(sig, d):
            g = demod_fields.get((d, sig))
            if g is not None:
                return g
            gx = demod_fields.get((d, "x"))
            gy = demod_fields.get((d, "y"))
            if gx is None or gy is None or gx.shape != gy.shape:
                return None
            if sig == "r":
                return np.hypot(gx, gy)
            if sig == "theta":
                return np.degrees(np.arctan2(gy, gx))
            return None

        out = {}
        for ch in self.conf["channels"]:
            ck = channel_key(ch)
            s, d = ch["signal"], ch["demod"]
            if s in ("r", "theta", "x", "y", "frequency"):
                if s in ("x", "y", "frequency"):
                    g = demod_fields.get((d, s))
                    if g is None and s in ("x", "y"):
                        g = compute(s, d)
                else:
                    g = compute(s, d)
            elif s == "auxin0":
                g = auxin_fields.get((0, "channel0"), auxin_fields.get((0, "")))
            else:
                g = auxin_fields.get((0, "channel1"), auxin_fields.get((0, "")))
            if g is not None:
                out[ck] = g
        return out

    def _frame_complete(self):
        """Image complète : empile la sauvegarde (asynchrone) et reset les grilles."""
        self.frame_count += 1
        snapshot = {}
        for key, fr in self.frames.items():
            snapshot[key] = fr["data"].copy()
            fr["cursor"] = 0
            fr["seq"] += 1
        if self.conf.get("autosave"):
            self.save_queue.append((time.time(), snapshot, dict(self.conf)))

    # ---- sauvegarde
    def _save_loop(self):
        while True:
            item = None
            with self.lock:
                if self.save_queue:
                    item = self.save_queue.pop(0)
            if item is None:
                time.sleep(0.2)
                continue
            ts, snapshot, conf = item
            try:
                self._save_frame(ts, snapshot, conf)
            except Exception:
                self.add_log("erreur sauvegarde:\n" + traceback.format_exc())

    def _save_frame(self, ts, snapshot, conf):
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "saved_data")
        os.makedirs(base, exist_ok=True)
        stem = os.path.join(base, f"{conf.get('sample_name','sample')}_"
                            f"{time.strftime('%Y%m%d_%H%M%S', time.localtime(ts))}_f{self.frame_count}")
        size = int(conf["size"])
        npz = {}
        for key, grid in snapshot.items():
            npz[f"{key}_trace"] = grid[0::2]
            npz[f"{key}_retrace"] = grid[1::2]
        np.savez_compressed(stem + ".npz", **npz)
        meta = {"device": conf["device"], "size": size, "line_freq": conf["line_freq"],
                "channels": conf["channels"], "sol_bit": conf["sol_bit"],
                "sof_bit": conf["sof_bit"], "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        with open(stem + ".json", "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)
        self.add_log(f"image {self.frame_count} sauvegardée : {os.path.basename(stem)}.npz")
        if HAVE_GWY:
            try:
                self._save_gwy(stem + ".gwy", snapshot, conf, size)
            except Exception as e:
                self.add_log(f"gwy ignoré ({e})")

    def _save_gwy(self, path, snapshot, conf, size):
        c = GwyContainer()
        units = {"r": "V", "theta": "deg", "x": "V", "y": "V",
                 "frequency": "Hz", "auxin0": "V", "auxin1": "V"}
        i = 0
        for key, grid in snapshot.items():
            for half, name in ((0, "trace"), (1, "retrace")):
                arr = np.ascontiguousarray(grid[half::2], dtype=np.float64)
                sig = key.split("_", 1)[1] if "_" in key else key
                df = GwyDataField(arr.shape[1], arr.shape[0],
                                  data=arr.ravel(), si_unit_xy="m",
                                  si_unit_z=units.get(sig, "V"))
                c[f"/{i}/data"] = df
                c[f"/{i}/data/title"] = f"{key} {name}"
                i += 1
        gwy_save(c, path)

    # ---- données incrémentales pour l'interface
    def get_updates(self, cursors):
        """Renvoie les lignes nouvelles depuis cursors {canal: curseur}."""
        with self.lock:
            out = {"status": self.status, "error": self.error,
                   "frame_count": self.frame_count,
                   "line_count": max(
                       (fr["cursor"] for fr in self.frames.values()), default=0) // 2,
                   "size": int(self.conf["size"]),
                   "mode": self.conf["mode"],
                   "channels": {}, "logs": self.logs[-8:],
                   "version": self.version}
            for key, fr in self.frames.items():
                cur = cursors.get(key, 0)
                rows = fr["data"].shape[0]
                # en cas de nouvelle frame, renvoyer tout
                start = cur if cur <= fr["cursor"] else 0
                end = fr["cursor"]
                if end <= start:
                    out["channels"][key] = {"cursor": cur, "seq": fr["seq"], "rows": []}
                    continue
                sub = fr["data"][start:end]
                out["channels"][key] = {
                    "cursor": end, "seq": fr["seq"],
                    "rows": sub.tolist()}
            return out


# ----------------------------- Serveur web ------------------------------

class Handler(BaseHTTPRequestHandler):
    backend = None
    html = ""

    def log_message(self, fmt, *a):
        # journalise les requêtes HTTP utiles, mais pas le polling /data et /state
        # (toutes les 200 ms, ça noierait la console et le journal)
        line = fmt % a
        if "GET /data" in line or "GET /state" in line:
            return
        print(f"[{time.strftime('%H:%M:%S')}] HTTP {self.address_string()} {line}",
              flush=True)

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        b = self.backend
        if self.path == "/" or self.path.startswith("/index"):
            body = self.html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/state":
            with b.lock:
                self._json({"conf": b.conf, "status": b.status,
                            "running": b.running, "error": b.error,
                            "frame_count": b.frame_count,
                            "version": b.version, "have_gwy": HAVE_GWY})
        elif self.path.startswith("/data"):
            qs = self.path.split("?", 1)
            cursors = {}
            if len(qs) > 1:
                try:
                    from urllib.parse import parse_qs
                    p = parse_qs(qs[1])
                    cursors = {k: int(v[0]) for k, v in p.items() if k != "_"}
                except Exception:
                    cursors = {}
            self._json(b.get_updates(cursors))
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        b = self.backend
        if self.path == "/conf":
            try:
                length = int(self.headers.get("Content-Length", 0))
                new = json.loads(self.rfile.read(length).decode())
            except Exception as e:
                self._json({"ok": False, "error": str(e)}); return
            was_running = b.running
            if was_running:
                b.stop()
            with b.lock:
                b.conf.update(new)
                b.conf["size"] = max(SIZE_MIN, min(SIZE_MAX, int(b.conf["size"])))
                b.conf["line_freq"] = max(FREQ_MIN, min(FREQ_MAX, float(b.conf["line_freq"])))
                save_conf(b.conf)
            if was_running:
                time.sleep(0.5)
                b.start()
            self._json({"ok": True, "conf": b.conf})
        elif self.path == "/start":
            try:
                b.start()
                self._json({"ok": True})
            except Exception as e:
                b.status = "error"; b.error = str(e)
                self._json({"ok": False, "error": str(e)})
        elif self.path == "/stop":
            b.stop()
            self._json({"ok": True})
        else:
            self.send_response(404); self.end_headers()


# ----------------------------- Diagnostic -------------------------------

def diag(conf):
    daq = zhinst.core.ziDAQServer(conf["host"], conf["port"], conf["api_level"])
    print("Data Server :", daq.version())
    try:
        if hasattr(daq, "connectDevice"):
            daq.connectDevice(conf["device"], "")
            print("connectDevice OK")
    except Exception as e:
        print("connectDevice :", e)
    m = daq.dataAcquisitionModule()
    print("\n--- méthodes du module ---")
    print([a for a in dir(m) if not a.startswith("_")])
    print("\n--- tentatives de lecture de nœuds module ---")
    for node in ("device", "endless", "grid/mode", "grid/cols", "grid/rows",
                 "triggernode", "bitmask", "edge", "type",
                 "duration", "historylength", "saveonread", "preview"):
        try:
            print(f"{node} = {m.get(node)}")
        except Exception as e:
            print(f"{node} -> {e}")
    try:
        print("progress() =", m.progress())
    except Exception as e:
        print("progress() :", e)
    if hasattr(m, "listNodes"):
        try:
            print("\n--- arborescence module ---")
            print(m.listNodes("*", 3))
        except Exception as e:
            print("listNodes :", e)
    print("\n--- DIO ---")
    try:
        print("dios/0/input =", daq.getInt(f"/{conf['device']}/dios/0/input"))
    except Exception as e:
        print("DIO read :", e)
    for ch in conf["channels"]:
        p = f"/{conf['device']}/demods/{ch['demod']}/sample"
        try:
            d = daq.get(p, flat=True)
            print(f"{p} ->", {k: d[k] for k in d if k in ('x','y','frequency')} if d else d)
        except Exception as e:
            print(p, "->", e)


# ----------------------------- Main -------------------------------------

def main():
    conf = load_conf()
    if "--diag" in sys.argv:
        diag(conf); return
    backend = Backend(conf, sim=("--sim" in sys.argv))
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    with open(html_path, encoding="utf-8") as f:
        Handler.html = f.read()
    Handler.backend = backend
    if backend.sim:
        backend.version = "simulation"
    # garde-fou : refuse de démarrer si une autre instance écoute déjà le port
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(("127.0.0.1", int(conf["web_port"])))
        probe.close()
        print(f"\n  !! Le port {conf['web_port']} est déjà occupé : une autre instance de\n"
              f"     Zi² v2 (ou d'une autre appli) tourne encore. Ferme-la d'abord\n"
              f"     (Gestionnaire des tâches -> python.exe, ou 'netstat -ano | findstr :{conf['web_port']}').\n")
        sys.exit(1)
    except (ConnectionRefusedError, OSError):
        pass
    finally:
        probe.close()
    server = ThreadingHTTPServer(("127.0.0.1", int(conf["web_port"])), Handler)
    backend.add_log(f"interface : http://127.0.0.1:{conf['web_port']}"
                    + (" (SIMULATION)" if backend.sim else ""))
    print(f"\n  Zi² v2 — interface : http://127.0.0.1:{conf['web_port']}"
          f"{' — MODE SIMULATION' if backend.sim else ''}  (Ctrl+C pour arrêter)\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        backend.stop()
        print("\nTerminé.")


if __name__ == "__main__":
    main()
