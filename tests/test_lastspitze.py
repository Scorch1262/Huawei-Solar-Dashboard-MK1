"""Tests für „Lastspitzen abfangen“ – ohne Netzwerk. Aufruf: python -m unittest discover tests"""

import os
import random
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from solar import lastspitze as ls                                    # noqa: E402
from solar.lastspitze import PeakShaver, SensorStore, parse_sensor_value, peak_checks, target_power  # noqa: E402
from tests.test_sicherheit import FakeClient, STATIC                  # noqa: E402

LS = dict(aktiv=True, probebetrieb=False, sensor=0, schwelle_w=2500, hysterese_w=800, min_soc=20,
          max_leistung_w=5000, reserve_w=300, verzoegerung_s=0, max_alter_s=60, max_dauer_min=40)


def cfg(**over):
    c = {"steuerung": {"aktiv": True, "pin": "1234", "geraet_sn": "SN1", "geraet_modell": "SUN2000-10K-MAP0",
                       "einspeisung_erlaubt": False},
         "wechselrichter": {"intervall_s": 10, "timeout_s": 15},
         "verbraucher": [{"name": "WP innen", "topic": "wp/innen", "json_pfad": "apower", "faktor": 1}],
         "lastspitze": dict(LS)}
    c["lastspitze"].update(over)
    return c


def vals(**over):
    v = {"_akku": True, "_zaehler": True, "akku_soc": 60.0, "akku_kapazitaet": 10000, "netz_leistung": -500.0,
         "akku_leistung": 0.0, "akku_max_entladen": 5000, "st_zwang": 0}
    v.update(over)
    return v


class Sensorwert(unittest.TestCase):
    def test_formate(self):
        self.assertEqual(parse_sensor_value(b"4123.5", "", 1), 4123.5)
        self.assertEqual(parse_sensor_value(b"4.2", "", 1000), 4200)
        self.assertEqual(parse_sensor_value(b'{"apower": 3000}', "apower", 1), 3000)
        self.assertEqual(parse_sensor_value(b'{"ENERGY":{"Power":2500}}', "ENERGY.Power", 1), 2500)
        self.assertEqual(parse_sensor_value(b'{"emeters":[{"power":10},{"power":2600}]}', "emeters.1.power", 1), 2600)

    def test_unbrauchbares_wird_abgelehnt(self):
        for payload, pfad in [(b"abc", ""), (b"nan", ""), (b"inf", ""), (b"1e9", ""), (b'{"x":1}', "apower"),
                              (b'{"apower":true}', "apower"), (b'{"apower":null}', "apower"), (b"{", "apower")]:
            with self.assertRaises((ValueError, TypeError), msg=payload):
                parse_sensor_value(payload, pfad, 1)

    def test_store_behaelt_letzten_guten_wert_zeitstempel(self):
        c = cfg()
        st = SensorStore(lambda: c)
        st.on_message("wp/innen", b'{"apower": 4000}')
        w, ts = st.get(0)
        self.assertEqual(w, 4000)
        st.on_message("wp/innen", b"kaputt")
        w2, ts2 = st.get(0)
        self.assertEqual((w2, ts2), (w, ts))       # Fehler aktualisiert den Zeitstempel NICHT -> wird alt
        st.on_message("anderes/topic", b'{"apower": 1}')
        self.assertEqual(st.get(0)[0], 4000)


class Leistung(unittest.TestCase):
    def test_nie_mehr_als_verbraucher_minus_reserve(self):
        rnd = random.Random(7)
        for _ in range(20000):
            c = cfg(reserve_w=rnd.choice([0, 100, 300, 800]), max_leistung_w=rnd.choice([300, 2000, 5000, 10000]))
            w = rnd.uniform(-500, 12000)
            v = vals(netz_leistung=rnd.uniform(-8000, 8000), akku_leistung=rnd.uniform(-5000, 5000),
                     akku_max_entladen=rnd.choice([2500, 5000, None]))
            p = target_power(c, w, v)
            self.assertGreaterEqual(p, 0)
            self.assertLessEqual(p, max(0, w - c["lastspitze"]["reserve_w"]) + 1e-6)
            self.assertLessEqual(p, c["lastspitze"]["max_leistung_w"])
            if v["akku_max_entladen"]:
                self.assertLessEqual(p, v["akku_max_entladen"])
            # Abgabe am Huawei-Zähler (ohne Akku: netz+akku) + P darf W - Reserve nicht übersteigen
            grund = v["netz_leistung"] + v["akku_leistung"]
            if p > 0:
                self.assertLessEqual(grund + p, w - c["lastspitze"]["reserve_w"] + 1e-6)

    def test_typische_spitze(self):
        # Haus bezieht 500 W, Akku steht, Heizstab 4200 W -> 4200-300+500 wäre zu viel -> gedeckelt auf W-Reserve
        self.assertEqual(target_power(cfg(), 4200, vals(netz_leistung=-500)), 3900)
        # PV speist 3000 W ein -> nur noch 900 W nötig
        self.assertEqual(target_power(cfg(), 4200, vals(netz_leistung=3000)), 900)
        # PV-Überschuss größer als Verbraucher -> 0
        self.assertEqual(target_power(cfg(), 4200, vals(netz_leistung=5000)), 0)
        # fehlende Messwerte -> 0
        self.assertEqual(target_power(cfg(), 4200, vals(netz_leistung=None)), 0)
        self.assertEqual(target_power(cfg(), None, vals()), 0)


def checks(c=None, w=4000, ts=None, mqtt=True, v=None, st=None, fault="", budget=True, busy="", foreign=False,
           starting=True):
    now = time.time()
    return peak_checks(c or cfg(), w, now - 1 if ts is None else ts, mqtt, v or vals(), STATIC,
                       st or {"verbunden": True, "letzte_abfrage": now - 1}, now, fault, budget, busy, foreign, starting)


def failed(res):
    return [n for n, ok, _ in res if not ok]


class Voraussetzungen(unittest.TestCase):
    def test_alles_ok(self):
        self.assertEqual(failed(checks()), [])

    def test_jede_bedingung_sperrt(self):
        now = time.time()
        fälle = [dict(c=cfg(aktiv=False)), dict(fault="x"), dict(mqtt=False), dict(ts=now - 120), dict(w=None),
                 dict(v=vals(akku_soc=21)), dict(v=vals(akku_soc=20)), dict(v=vals(_akku=False)),
                 dict(v=vals(akku_soc=150)), dict(v=vals(_zaehler=False)), dict(v=vals(netz_leistung=None)),
                 dict(busy="lädt"), dict(foreign=True), dict(budget=False),
                 dict(st={"verbunden": False, "letzte_abfrage": now}), dict(st={"verbunden": True, "letzte_abfrage": now - 600})]
        c = cfg()
        c["steuerung"]["aktiv"] = False
        fälle.append(dict(c=c))
        c2 = cfg()
        c2["verbraucher"] = []
        fälle.append(dict(c=c2))
        for f in fälle:
            self.assertTrue(failed(checks(**f)), f)

    def test_start_braucht_2_prozent_abstand(self):
        self.assertTrue(failed(checks(v=vals(akku_soc=21.5), starting=True)))
        self.assertFalse(failed(checks(v=vals(akku_soc=21.5), starting=False)))

    def test_probebetrieb_braucht_keine_freigabe(self):
        c = cfg(probebetrieb=True)
        c["steuerung"]["aktiv"] = False
        self.assertEqual(failed(checks(c=c)), [])


# --------------------------------------------------------------------------
class FakePoller:
    def __init__(self):
        self.client = FakeClient()
        self.v = vals()
        self.st = {"verbunden": True, "letzte_abfrage": time.time()}

    def snapshot(self):
        self.st["letzte_abfrage"] = time.time()
        v = dict(self.v)
        v["st_zwang"] = self.client.mem.get(47100, 0)
        return v, dict(STATIC), dict(self.st)

    def execute(self, fn, timeout=60):
        return fn(self.client)


class FakeSensors:
    def __init__(self):
        self.w, self.ts = None, 0

    def set(self, w, age=0):
        self.w, self.ts = w, time.time() - age

    def get(self, idx):
        return self.w, self.ts

    def snapshot(self):
        return []


class Ablauf(unittest.TestCase):
    def make(self, **over):
        self.c = cfg(**over)
        self.p = FakePoller()
        self.s = FakeSensors()
        self.logs = []
        sh = PeakShaver(lambda: self.c, self.p, self.s, lambda: True, None, self.logs.append)
        return sh

    def zwang(self):
        return self.p.client.mem.get(47100, 0)

    def test_start_regelung_stopp(self):
        sh = self.make()
        self.s.set(1000)
        sh._step()
        self.assertEqual(self.p.client.writes, [])
        self.s.set(4200)
        sh._step()
        self.assertTrue(sh.active)
        self.assertEqual(self.zwang(), 2)
        self.assertEqual(self.p.client.mem[47250], 3900)                 # 47249 U32 low word
        self.assertLessEqual(self.p.client.mem[47083], 10)              # Auftrag max. 10 min
        # Verbraucher fällt unter Schwelle - Hysterese -> Stopp
        self.s.set(1500)
        sh._step()
        self.assertFalse(sh.active)
        self.assertEqual(self.zwang(), 0)

    def test_hysterese_kein_stopp_knapp_unter_schwelle(self):
        sh = self.make()
        self.s.set(4200); sh._step()
        self.s.set(2000); sh._step()                                   # > 2500-800
        self.assertTrue(sh.active)

    def test_probebetrieb_schreibt_nie(self):
        sh = self.make(probebetrieb=True)
        self.c["steuerung"]["aktiv"] = False
        for w in (4200, 5000, 100, 4200):
            self.s.set(w); sh._step()
        self.assertEqual(self.p.client.writes, [])
        self.assertFalse(sh.active)

    def test_sensor_veraltet_stoppt(self):
        sh = self.make()
        self.s.set(4200); sh._step()
        self.assertTrue(sh.active)
        self.s.set(4200, age=120); sh._step()
        self.assertFalse(sh.active)
        self.assertEqual(self.zwang(), 0)

    def test_min_soc_stoppt(self):
        sh = self.make()
        self.s.set(4200); sh._step()
        self.p.v["akku_soc"] = 20
        sh._step()
        self.assertFalse(sh.active)
        self.assertEqual(self.zwang(), 0)

    def test_zaehler_weg_stoppt(self):
        sh = self.make()
        self.s.set(4200); sh._step()
        self.p.v["_zaehler"] = False
        sh._step()
        self.assertEqual(self.zwang(), 0)

    def test_ausschalten_stoppt(self):
        sh = self.make()
        self.s.set(4200); sh._step()
        self.c["lastspitze"]["aktiv"] = False
        sh._step()
        self.assertEqual(self.zwang(), 0)
        self.c["lastspitze"].update(aktiv=True, probebetrieb=True)
        sh.active = True; self.p.client.mem[47100] = 2
        sh._step()
        self.assertEqual(self.zwang(), 0)

    def test_fremdes_geraet_wird_nie_beschrieben(self):
        sh = self.make()
        self.p.client = FakeClient(sn="ANDERES")
        self.s.set(4200); sh._step()
        self.assertEqual(self.p.client.writes, [])
        self.assertTrue(sh.fault)

    def test_hoechstdauer_und_kein_sofortiger_neustart(self):
        sh = self.make(max_dauer_min=5)
        self.s.set(4200); sh._step()
        sh.start_ts -= 6 * 60
        sh._step()
        self.assertFalse(sh.active)
        sh.last_cmd -= 120
        sh._step()
        self.assertFalse(sh.active)                                    # bleibt aus, solange Verbraucher hoch
        self.s.set(500); sh._step()
        self.s.set(4200); sh.last_cmd -= 120; sh._step()
        self.assertTrue(sh.active)

    def test_budget_fuehrt_zu_stoerung(self):
        sh = self.make()
        now = time.time()
        for i in range(ls.MAX_CMDS_HOUR):
            sh.cmds.append(now - i)
        self.s.set(4200); sh._step()
        self.assertFalse(sh.active)
        self.assertEqual(self.p.client.writes, [])

    def test_leistung_nie_ueber_verbraucher_im_zufallsbetrieb(self):
        rnd = random.Random(3)
        sh = self.make()
        for _ in range(400):
            w = rnd.choice([None, rnd.uniform(0, 9000)])
            self.s.set(w, age=rnd.choice([0, 0, 0, 90]))
            self.p.v.update(netz_leistung=rnd.uniform(-3000, 6000), akku_soc=rnd.uniform(15, 100))
            sh.last_cmd -= 100
            sh.cmds.clear()
            sh._step()
            if self.zwang() == 2:
                p = self.p.client.mem[47250]
                self.assertIsNotNone(w)
                self.assertLessEqual(p, w - 300 + 1e-6)
                self.assertGreater(self.p.v["akku_soc"], 20)


class Verlauf(unittest.TestCase):
    def test_raster_hoechstwert_und_speichern(self):
        import tempfile
        d = tempfile.mkdtemp()
        path = os.path.join(d, "v.json")
        h = ls.PeakHistory(path)
        base = (time.time() // 15) * 15 - 600
        for i in range(40):                          # 10 min, alle 15 s ein Raster mit 3 Messungen
            for j, w in enumerate((1000, 4000 + i, 2000)):
                h.add(base + i * 15 + j * 4, w, 3000 if i > 20 else 0, 0, 500, 55)
        rows = h.get(1)
        self.assertGreaterEqual(len(rows), 39)
        self.assertEqual(rows[0][1], 4000)           # Höchstwert im Raster
        self.assertEqual(rows[25][2], 3000)
        h.save()
        h2 = ls.PeakHistory(path)
        self.assertEqual(len(h2.get(1)), len(rows) - 1)   # laufendes Raster wird nicht gespeichert
        self.assertEqual(len(h.get(1, max_points=10)), 10)
        self.assertEqual(max(r[1] for r in h.get(1, max_points=10)), 4039)   # Spitze bleibt beim Verdichten

    def test_alte_punkte_fallen_weg(self):
        h = ls.PeakHistory()
        h.add(time.time() - 30 * 3600, 1, 0, 0, 0, 50)
        h.add(time.time(), 2, 0, 0, 0, 50)
        self.assertEqual([r[1] for r in h.get(24)], [2])

    def test_aufzeichnung_stoert_regelung_nie(self):
        p = FakePoller()
        p.snapshot = lambda: (_ for _ in ()).throw(RuntimeError("kaputt"))
        sh = PeakShaver(lambda: cfg(), p, FakeSensors(), lambda: True, None, lambda m: None)
        sh._record()                                 # darf keine Ausnahme werfen


class MqttAuswahl(unittest.TestCase):
    def test_bereinigen(self):
        import app
        self.assertEqual(app.clean_excluded([" akku/soc_pct/ ", "json", "json"]), ["akku/soc_pct", "json"])
        self.assertEqual(app.clean_excluded(None), [])
        for bad in ("x", ["a/#"], ["a/+/b"], [""], [1], ["x" * 200], ["a"] * 0 + ["ok"] * 1 + [None]):
            self.assertIsNone(app.clean_excluded(bad), bad)

    def test_filter_und_json(self):
        import app

        class M:
            def publish_values(self, items):
                self.items = dict(items)
        m = M()
        cfg = app.copy.deepcopy(app.DEFAULT_CONFIG)
        cfg["mqtt"]["aktiv"] = True
        cfg["mqtt"]["ausgeschlossen"] = ["akku/soc_pct", "akku/vorhanden"]
        old = (app.mqtt, app.CONFIG, app.smart, app.peak)
        try:
            app.mqtt, app.CONFIG, app.smart, app.peak = m, cfg, None, None
            app.on_new_values({"akku_soc": 55.0, "pv_leistung": 1200, "_akku": True, "_zaehler": False}, {"modell": "X"})
        finally:
            app.mqtt, app.CONFIG, app.smart, app.peak = old
        self.assertNotIn("akku/soc_pct", m.items)
        self.assertNotIn("akku/vorhanden", m.items)
        self.assertIn("pv/leistung_w", m.items)
        js = __import__("json").loads(m.items["json"])
        self.assertNotIn("akku_soc", js)
        self.assertEqual(js["pv_leistung"], 1200)


if __name__ == "__main__":
    unittest.main()
