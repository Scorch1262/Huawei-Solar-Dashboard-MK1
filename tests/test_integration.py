"""Integrationstests: echtes Programm + Wechselrichter-Simulator + Nachbau der Internetdienste.

Geprüft wird, was tatsächlich in den (simulierten) Wechselrichter geschrieben wird – und vor allem,
dass in allen Sperrfällen NICHTS geschrieben wird. Laufzeit ca. 2–3 Minuten.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from mini_broker import MiniBroker  # noqa: E402
PY = sys.executable
SN = "HV2399999999"
PIN = "4711"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="hsd-test-")
        cls.web, cls.mb, cls.dienst = free_port(), free_port(), free_port()
        cls.procs = []
        cls.logs = []
        cls.broker = MiniBroker().start()
        cls.mock = cls.start([PY, os.path.join(ROOT, "tools", "dienste_nachbau.py"), str(cls.dienst), "--kein-pv"], "dienste")
        cls.sim = cls.start_sim()
        app_dir = os.path.join(cls.tmp, "app")
        shutil.copytree(ROOT, app_dir, ignore=shutil.ignore_patterns("tests", ".git", "daten", "config.json", "__pycache__"))
        with open(os.path.join(app_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"web": {"port": cls.web},
                       "wechselrichter": {"host": "127.0.0.1", "port": cls.mb, "intervall_s": 3, "verbindungs_pause_s": 0.2},
                       "mqtt": {"aktiv": True, "host": "127.0.0.1", "port": cls.broker.port},
                       "smart": {"ort_name": "Test", "lat": 51.5, "lon": 7.5, "preis_max_ct": 10, "ziel_soc": 95},
                       "config_version": 2}, f)
        env = dict(os.environ)
        u = f"http://127.0.0.1:{cls.dienst}"
        env.update(HSD_URL_ENERGYCHARTS=u + "/price", HSD_URL_AWATTAR_DE=u + "/awattar",
                   HSD_URL_OPENMETEO=u + "/forecast", HSD_URL_GEOCODING=u + "/search", PYTHONUNBUFFERED="1",
                   PYTHONIOENCODING="utf-8")
        cls.app_log = open(os.path.join(cls.tmp, "app.log"), "w", encoding="utf-8")
        cls.app = subprocess.Popen([PY, os.path.join(app_dir, "app.py")], cwd=app_dir, env=env,
                                   stdout=cls.app_log, stderr=subprocess.STDOUT)
        cls.procs.append(cls.app)
        cls.wait(lambda: cls.get("/api/data")["wechselrichter"]["verbunden"], 30, "Verbindung")

    @classmethod
    def tearDownClass(cls):
        for p in cls.procs:
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        cls.app_log.close()
        cls.broker.stop()
        for f in cls.logs:
            f.close()
        if not os.environ.get("HSD_TEST_BEHALTEN"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ Helfer
    @classmethod
    def start(cls, args, name):
        log = open(os.path.join(cls.tmp, name + ".log"), "w", encoding="utf-8")
        cls.logs.append(log)
        p = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT,
                             env=dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8"))
        p.logfile = log.name
        cls.procs.append(p)
        time.sleep(0.8)
        return p

    @classmethod
    def start_sim(cls, *extra, sn=SN):
        return cls.start([PY, os.path.join(ROOT, "tools", "huawei_simulator.py"), "--port", str(cls.mb),
                          "--sn", sn, *extra], f"sim-{sn}-{len(cls.procs)}")

    @classmethod
    def restart_sim(cls, *extra, sn=SN):
        cls.sim.terminate()
        cls.sim.wait(10)
        time.sleep(1)
        cls.sim = cls.start_sim(*extra, sn=sn)

    @classmethod
    def get(cls, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{cls.web}{path}", timeout=30) as r:
            return json.load(r)

    @classmethod
    def post(cls, path, obj, ctype="application/json", origin=None):
        h = {"Content-Type": ctype}
        if origin:
            h["Origin"] = origin
        req = urllib.request.Request(f"http://127.0.0.1:{cls.web}{path}", data=json.dumps(obj).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    @classmethod
    def wait(cls, cond, timeout, what):
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if cond():
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        try:
            z = cls.get("/api/smart")["zustand"]
            info = z["status"] + " | " + "; ".join(c["name"] + ": " + c["info"] for c in z["pruefungen"] if not c["ok"])
        except Exception as e:  # noqa: BLE001
            info = str(e)
        try:
            cls.app_log.flush()
            with open(cls.app_log.name, encoding="utf-8") as f:
                tail = "".join(f.readlines()[-15:])
        except OSError:
            tail = ""
        raise AssertionError(f"Zeitüberschreitung: {what} – Zustand: {info}\n--- Protokoll ---\n{tail}")

    def writes(self, proc=None):
        with open((proc or self.sim).logfile, encoding="utf-8") as f:
            return [line.strip() for line in f if "geschrieben" in line]

    def connected_sn(self):
        d = self.get("/api/data")
        return d["geraet"].get("seriennummer") if d["wechselrichter"]["verbunden"] else None

    def smart(self):
        return self.get("/api/smart")["zustand"]

    # ------------------------------------------------------------------ Tests (Reihenfolge wichtig)
    def test_1_fremde_herkunft_wird_abgewiesen(self):
        code, _ = self.post("/api/steuern", {"aktion": "netzladen", "werte": {"wert": True}}, ctype="text/plain")
        self.assertEqual(code, 403)
        code, _ = self.post("/api/config", {"steuerung": {"aktiv": True}}, origin="http://boese.example")
        self.assertEqual(code, 403)

    def test_2_freigabe_nur_mit_pin_und_bestaetigung(self):
        _, r = self.post("/api/steuern", {"aktion": "netzladen", "werte": {"wert": True}})
        self.assertFalse(r["ok"], "ohne Freigabe darf nicht gesteuert werden")
        _, r = self.post("/api/config", {"steuerung": {"aktiv": True}})
        self.assertFalse(r["ok"], "Freigabe ohne PIN muss scheitern")
        _, r = self.post("/api/config", {"steuerung": {"aktiv": True, "pin": PIN}})
        self.assertFalse(r["ok"], "Freigabe ohne Bestätigung der Anlage muss scheitern")
        _, r = self.post("/api/config", {"steuerung": {"aktiv": True, "pin": PIN, "geraet_bestaetigen": True}})
        self.assertTrue(r["ok"], r)
        cfg = self.get("/api/config")["config"]["steuerung"]
        self.assertEqual(cfg["geraet_sn"], SN)
        self.assertEqual(self.writes(), [], "Freigeben allein darf nichts schreiben")
        # PIN ändern ohne aktuelle PIN -> abgelehnt
        _, r = self.post("/api/config", {"steuerung": {"pin": "9999"}})
        self.assertFalse(r["ok"])

    def test_3_probebetrieb_schreibt_nie(self):
        _, r = self.post("/api/smart", {"smart": {"aktiv": True, "probebetrieb": True}})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: self.smart()["status"].startswith("Probebetrieb: würde jetzt"), 40, "Probebetrieb-Entscheidung")
        time.sleep(8)
        self.assertEqual(self.writes(), [], "im Probebetrieb darf NICHTS geschrieben werden")

    def test_4_scharf_nur_mit_pin(self):
        _, r = self.post("/api/smart", {"smart": {"aktiv": True, "probebetrieb": False}, "pin": "0000"})
        self.assertFalse(r["ok"])
        self.assertEqual(self.writes(), [])
        _, r = self.post("/api/smart", {"smart": {"aktiv": True, "probebetrieb": False}, "pin": PIN})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: any("47100 = [1]" in w for w in self.writes()), 120, "Start Zwangsladen")
        w = self.writes()
        dauer = [x for x in w if "47083 =" in x]
        self.assertTrue(dauer and all(int(x.rsplit("[", 1)[1].rstrip("]")) <= 30 for x in dauer), "max. 30 min je Auftrag")
        self.assertTrue(self.smart()["aktiv_laden"])

    def test_5_stopp_und_wiederherstellen(self):
        _, r = self.post("/api/smart", {"smart": {"preis_max_ct": 1}, "pin": PIN})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: any("47100 = [0]" in w for w in self.writes()), 40, "Stopp")
        self.wait(lambda: any("47087 = [0]" in w for w in self.writes()), 40, "Netzladen zurückgesetzt")
        self.assertFalse(self.smart()["aktiv_laden"])
        # Ausschalten geht ohne PIN
        _, r = self.post("/api/smart", {"smart": {"aktiv": False, "preis_max_ct": 10}})
        self.assertTrue(r["ok"], r)

    def test_6_fremdes_geraet_wird_nie_beschrieben(self):
        self.restart_sim(sn="FREMD000001")
        self.wait(lambda: self.connected_sn() == "FREMD000001", 90, "neues Gerät")
        _, r = self.post("/api/steuern", {"aktion": "netzladen", "werte": {"wert": True}, "pin": PIN})
        self.assertFalse(r["ok"])
        self.assertIn("SN", r["fehler"])
        _, r = self.post("/api/smart", {"smart": {"aktiv": True, "probebetrieb": False}, "pin": PIN})
        self.assertTrue(r["ok"])
        time.sleep(12)
        self.assertEqual(self.writes(), [], "ein nicht bestätigtes Gerät darf nie beschrieben werden")
        self.assertFalse(self.smart()["aktiv_laden"])
        _, r = self.post("/api/smart", {"smart": {"aktiv": False}})

    def test_6b_geraetewechsel_waehrend_steuerbefehl(self):
        """Nachgestellter Windows-Fall: Der Verbindungsabbruch wird zuerst bei einem Steuerbefehl
        bemerkt, das neue Gerät ist da schon erreichbar. Es muss als neues Gerät erkannt werden
        (keine veralteten Gerätedaten aus einem stillen Neuverbinden)."""
        cls = type(self)
        self.restart_sim()
        self.wait(lambda: self.connected_sn() == SN, 90, "Originalgerät")
        # langes Intervall: die normale Abfrage soll den Abbruch NICHT zuerst bemerken
        _, r = self.post("/api/config", {"wechselrichter": {"intervall_s": 60}})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: self.connected_sn() == SN, 90, "Originalgerät nach Intervall-Änderung")
        time.sleep(3)
        cls.sim.terminate()
        cls.sim.wait(10)
        time.sleep(0.5)
        cls.sim = cls.start_sim(sn="FREMD000002")          # neues Gerät ist sofort erreichbar
        self.post("/api/steuern", {"aktion": "entladeschluss", "werte": {"wert": 10}, "pin": PIN})
        try:
            self.wait(lambda: self.get("/api/data")["geraet"].get("seriennummer") == "FREMD000002", 30,
                      "neues Gerät erkannt (Gerätedaten neu gelesen)")
            self.assertIsNotNone(self.get("/api/data")["steuerung"]["sperre"])
            self.assertEqual(self.writes(), [], "fremdes Gerät darf nie beschrieben werden")
        finally:
            self.post("/api/config", {"wechselrichter": {"intervall_s": 3}})

    def test_7_ruecklesefehler_fuehrt_zu_stoerung(self):
        self.restart_sim("--falsch-zurueck")
        self.wait(lambda: self.connected_sn() == SN, 90, "Originalgerät")
        _, r = self.post("/api/smart", {"smart": {"aktiv": True, "probebetrieb": False}, "pin": PIN})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: self.smart()["stoerung"], 120, "Störung nach Rücklesefehler")
        self.wait(lambda: any("47100 = [0]" in w for w in self.writes()) or not any("47100 = [1]" in w for w in self.writes()),
                  20, "kein laufendes Zwangsladen")
        self.assertFalse(any("47100 = [1]" in w for w in self.writes()), "nach Rücklesefehler darf nicht gestartet werden")
        _, r = self.post("/api/smart/quittieren", {"pin": PIN})
        self.assertTrue(r["ok"])
        _, r = self.post("/api/smart", {"smart": {"aktiv": False}})
        self.assertEqual(self.smart()["stoerung"], "")


    def test_8_schnellladen_30_minuten(self):
        self.restart_sim("--soc", "50")
        self.wait(lambda: self.connected_sn() == SN and self.get("/api/data")["schnellladen"]["moeglich"], 90,
                  "Schnellladen möglich")
        n0 = len(self.writes())
        _, r = self.post("/api/schnellladen", {"aktion": "start", "pin": "0000"})
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.writes()), n0, "falsche PIN darf nichts schreiben")
        _, r = self.post("/api/schnellladen", {"aktion": "start", "pin": PIN})
        self.assertTrue(r["ok"], r)
        w = self.writes()
        self.assertTrue(any("47083 = [30]" in x for x in w), "Dauer 30 min")
        self.assertTrue(any("47100 = [1]" in x for x in w), "Zwangsladen gestartet")
        q = self.get("/api/data")["schnellladen"]
        self.assertTrue(q["laeuft"])
        self.assertFalse(q["moeglich"], "während des Ladens kein zweiter Start")
        # Automatik darf die Schnellaktion nicht beenden
        time.sleep(8)
        self.assertTrue(self.get("/api/data")["schnellladen"]["laeuft"])
        _, r = self.post("/api/schnellladen", {"aktion": "stop"})
        self.assertTrue(r["ok"], r)
        w = self.writes()
        self.assertTrue(any("47100 = [0]" in x for x in w), "gestoppt")
        self.assertTrue(any("47087 = [0]" in x for x in w), "Laden aus dem Netz zurückgesetzt")

    def test_8b_schnellladen_endet_bei_80_prozent(self):
        self.restart_sim("--soc", "79.9")
        self.wait(lambda: self.connected_sn() == SN and self.get("/api/data")["schnellladen"]["moeglich"], 90,
                  "Schnellladen möglich")
        _, r = self.post("/api/schnellladen", {"aktion": "start", "pin": PIN})
        self.assertTrue(r["ok"], r)
        # Simulator lädt mit der beauftragten Leistung -> 80 % nach kurzer Zeit
        self.wait(lambda: any("47100 = [0]" in x for x in self.writes()), 90, "Ende bei 80 %")
        self.assertFalse(self.get("/api/data")["schnellladen"]["laeuft"])
        self.wait(lambda: any("47087 = [0]" in x for x in self.writes()), 30, "Laden aus dem Netz zurückgesetzt")

    def test_9_schnellladen_ab_80_prozent_gesperrt(self):
        self.restart_sim("--soc", "85")
        self.wait(lambda: self.connected_sn() == SN, 90, "Gerät")
        self.wait(lambda: (self.get("/api/data")["werte"].get("akku_soc") or 0) >= 80, 30, "SOC 85 %")
        q = self.get("/api/data")["schnellladen"]
        self.assertFalse(q["moeglich"])
        self.assertIn("80", q["grund"])
        _, r = self.post("/api/schnellladen", {"aktion": "start", "pin": PIN})
        self.assertFalse(r["ok"], "ab 80 % muss das Programm selbst ablehnen")
        self.assertEqual(self.writes(), [], "ab 80 % darf nichts geschrieben werden")

    # ------------------------------------------------------------------ Lastspitzen
    def peak(self):
        return self.get("/api/lastspitze")["zustand"]

    def test_9c_lastspitze_abfangen(self):
        self.restart_sim("--soc", "60")
        self.wait(lambda: self.connected_sn() == SN, 90, "Gerät")
        _, r = self.post("/api/verbraucher", {"verbraucher": [{"name": "WP innen", "topic": "test/wp/innen",
                                                               "json_pfad": "apower", "faktor": 1}]})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: self.broker.publish("test/wp/innen", '{"apower": 800}') or
                  self.peak()["sensor_w"] == 800, 30, "Sensorwert über MQTT")
        # Probebetrieb: rechnet, schreibt nie
        _, r = self.post("/api/lastspitze", {"lastspitze": {"aktiv": True, "probebetrieb": True, "verzoegerung_s": 0,
                                                            "max_alter_s": 15}})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: self.broker.publish("test/wp/innen", '{"apower": 9000}') or
                  self.peak()["status"].startswith("Probebetrieb: würde"), 40, "Probebetrieb-Entscheidung")
        self.assertEqual(self.writes(), [])
        # scharf nur mit PIN
        _, r = self.post("/api/lastspitze", {"lastspitze": {"probebetrieb": False}, "pin": "0000"})
        self.assertFalse(r["ok"])
        self.assertEqual(self.get("/api/lastspitze")["einstellungen"]["probebetrieb"], True)
        _, r = self.post("/api/lastspitze", {"lastspitze": {"probebetrieb": False}, "pin": PIN})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: self.broker.publish("test/wp/innen", '{"apower": 9000}') or
                  any("47100 = [2]" in x for x in self.writes()), 40, "Entladen gestartet")
        w = self.writes()
        p = [x for x in w if "47249" in x][0]
        power = int(p.rsplit("[", 1)[1].split("]")[0].split(",")[1])
        self.assertGreater(power, 0)
        self.assertLessEqual(power, 9000 - 300, "nie mehr als Verbraucher minus Reserve")
        self.assertTrue(self.peak()["aktiv_entladen"])
        # Smart-/Schnellladen ist während des Entladens gesperrt
        self.assertFalse(self.get("/api/data")["schnellladen"]["moeglich"])
        # Verbraucher fällt ab -> Stopp
        self.wait(lambda: self.broker.publish("test/wp/innen", '{"apower": 300}') or
                  any("47100 = [0]" in x for x in self.writes()), 40, "Entladen beendet")
        self.assertFalse(self.peak()["aktiv_entladen"])

    def test_9d_lastspitze_sensor_ausfall_stoppt(self):
        n0 = len(self.writes())
        self.wait(lambda: self.broker.publish("test/wp/innen", '{"apower": 9000}') or
                  sum("47100 = [2]" in x for x in self.writes()[n0:]) > 0, 90, "Entladen gestartet")
        # Sensor schweigt -> nach max_alter_s (15 s) muss gestoppt werden
        t0 = time.time()
        self.wait(lambda: any("47100 = [0]" in x for x in self.writes()[n0:]), 40, "Stopp bei Sensorausfall")
        self.assertLess(time.time() - t0, 35)
        self.assertIn("Sensorwert", self.peak()["status"])
        _, r = self.post("/api/lastspitze", {"lastspitze": {"aktiv": False}})
        self.assertTrue(r["ok"], r)


    def test_9e_app_symbol_fuer_homebildschirm(self):
        import struct
        import urllib.request
        base = f"http://127.0.0.1:{self.web}"
        html = urllib.request.urlopen(base + "/").read().decode("utf-8")
        self.assertIn('rel="apple-touch-icon"', html)
        self.assertIn('rel="manifest"', html)
        for path, size in (("/apple-touch-icon.png", 180), ("/icon-152.png", 152), ("/icon-167.png", 167),
                           ("/icon-192.png", 192), ("/icon-512.png", 512)):
            r = urllib.request.urlopen(base + path)
            self.assertEqual(r.headers["Content-Type"], "image/png")
            data = r.read()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", path)
            self.assertEqual(struct.unpack(">II", data[16:24]), (size, size), path)
            self.assertEqual(data[25], 2, path + ": muss ohne Transparenz sein (RGB)")
        m = json.loads(urllib.request.urlopen(base + "/manifest.webmanifest").read())
        self.assertEqual(m["display"], "standalone")
        self.assertEqual({i["sizes"] for i in m["icons"]}, {"192x192", "512x512"})

    def test_9f_mqtt_auswahl_je_wert(self):
        import socket as _s
        import struct
        # eigener Abonnent auf alle Topics des Programms
        c = _s.create_connection(("127.0.0.1", self.broker.port), timeout=5)

        def enc(x):
            b = x.encode()
            return struct.pack(">H", len(b)) + b
        body = enc("MQTT") + bytes([4, 2]) + struct.pack(">H", 60) + enc("testsub")
        c.sendall(b"\x10" + bytes([len(body)]) + body)
        c.recv(4)
        self.addCleanup(c.close)
        body = struct.pack(">H", 1) + enc("huawei_solar/#") + b"\x00"
        c.sendall(b"\x82" + bytes([len(body)]) + body)
        got = {}
        buf = b""
        sys.path.insert(0, ROOT)
        from solar.mqtt import parse_packets, parse_publish

        def collect(sec):
            nonlocal buf
            end = time.time() + sec
            c.settimeout(0.5)
            while time.time() < end:
                try:
                    buf += c.recv(65536)
                except _s.timeout:
                    continue
                pk, buf = parse_packets(buf)
                for head, b in pk:
                    if head >> 4 == 3:
                        tp, pl, _q, _p = parse_publish(head, b)
                        got.setdefault(tp, []).append(pl)
        collect(12)
        self.assertIn("huawei_solar/akku/soc_pct", got)
        self.assertIn("huawei_solar/pv/leistung_w", got)
        # abwählen: SOC und Lastspitzen-Status
        _, r = self.post("/api/mqtt/auswahl", {"ausgeschlossen": ["akku/soc_pct", "lastspitze/status"]})
        self.assertTrue(r["ok"], r)
        _, r = self.post("/api/mqtt/auswahl", {"ausgeschlossen": ["akku/#"]})
        self.assertFalse(r["ok"])                                     # keine Platzhalter
        got.clear()
        collect(15)
        # Vor der Löschung können noch Werte ankommen, die VOR dem Abwählen gesendet wurden und im
        # Empfangspuffer lagen (langsame Rechner). Entscheidend: Löschung kommt, danach nichts mehr.
        for t in ("huawei_solar/akku/soc_pct", "huawei_solar/lastspitze/status"):
            msgs = got.get(t, [])
            self.assertIn(b"", msgs, t + ": gespeicherter Wert wurde nicht gelöscht")
            self.assertEqual(msgs[msgs.index(b""):], [b""], t + ": nach dem Abwählen noch gesendet")
        self.assertIn("huawei_solar/pv/leistung_w", got)
        js = json.loads(got["huawei_solar/json"][-1])
        self.assertNotIn("akku_soc", js)
        self.assertIn("pv_leistung", js)
        a = self.get("/api/mqtt/auswahl")
        self.assertEqual(a["ausgeschlossen"], ["akku/soc_pct", "lastspitze/status"])
        self.assertIn("lastspitze/status", [t for t, _v in a["weitere"]])
        # wieder anwählen -> wird wieder gesendet
        _, r = self.post("/api/mqtt/auswahl", {"ausgeschlossen": []})
        self.assertTrue(r["ok"])
        got.clear()
        collect(12)
        self.assertTrue(any(p for p in got.get("huawei_solar/akku/soc_pct", [])))

if __name__ == "__main__":
    unittest.main(verbosity=2)
