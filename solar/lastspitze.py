"""Lastspitzen abfangen: Bei hoher Leistung eines großen Verbrauchers (z. B. Heizstab der
Wärmepumpe, per MQTT-Sensor gemessen) entlädt sich der Akku gezielt ins Hausnetz.

Hintergrund (Messkonzept 8, Huawei-Zähler nur im Haushaltszweig): Der Wechselrichter sieht
die Wärmepumpe nicht und deckt sie im normalen Betrieb nicht. Deshalb Zwangsentladen.

Sicherheitsgrundsätze
- Entladeleistung so geregelt, dass am Huawei-Zähler höchstens (WP-Leistung - Reserve)
  hinausfließt  -> kein Akkustrom ins öffentliche Netz.
  Zusätzlich nie mehr als die gemessene WP-Leistung, die eingestellte Höchstleistung und
  das Akku-Maximum.
- Nur wenn ALLE Prüfungen bestanden sind (Sensor aktuell, SOC über Mindest-SOC, Smart Meter,
  Schreibfreigabe, keine Netzladung, keine Störung ...). Fällt eine weg -> sofort Stopp.
- Jeder Auftrag höchstens 10 min, wird bei Bedarf verlängert -> endet im Wechselrichter
  von selbst, wenn das Programm ausfällt.
- Ab Werk Probebetrieb (rechnet und protokolliert, schreibt nie).
"""

import json
import math
import os
import threading
import time
from collections import deque

from .control import ControlError, make_executor, write_guard
from .modbus import ModbusError

MAX_CMD_MIN = 10
MAX_CMDS_HOUR = 20
MAX_CMDS_DAY = 120
MAX_SENSORS = 4
START_MIN_W = 500        # Entladen erst ab diesem Bedarf starten …
STOP_MIN_W = 200         # … und erst beenden, wenn der Bedarf länger darunter liegt (kein Flattern)
SENSOR_MAX_W = 100000
VERLAUF_RASTER_S = 15     # Auflösung der Aufzeichnung
VERLAUF_DAUER_S = 24 * 3600


# --------------------------------------------------------------------------
def parse_sensor_value(payload, json_pfad, faktor):
    """MQTT-Nachricht -> Leistung in W. json_pfad z. B. "ENERGY.Power" oder "apower";
    leer = Nachricht ist eine reine Zahl. Wirft ValueError bei unbrauchbaren Daten."""
    text = payload.decode("utf-8", "replace").strip() if isinstance(payload, (bytes, bytearray)) else str(payload)
    if json_pfad:
        obj = json.loads(text)
        for part in json_pfad.split("."):
            if isinstance(obj, list):
                obj = obj[int(part)]
            elif isinstance(obj, dict):
                if part not in obj:
                    raise ValueError(f"Feld „{part}“ fehlt in der Nachricht")
                obj = obj[part]
            else:
                raise ValueError(f"Feld „{part}“ nicht gefunden")
        val = obj
    else:
        val = text
    if isinstance(val, bool):
        raise ValueError("Wert ist kein Zahlenwert")
    w = float(val) * float(faktor)
    if not math.isfinite(w) or abs(w) > SENSOR_MAX_W:
        raise ValueError(f"unplausibler Wert {w:g} W")
    return w


class SensorStore:
    """Letzte Werte der Verbraucher-Sensoren (aus MQTT)."""

    def __init__(self, cfg_getter):
        self.cfg_getter = cfg_getter
        self.lock = threading.Lock()
        self.data = {}          # index -> {"w":..., "zeit":..., "fehler":...}

    def topics(self):
        return sorted({s["topic"] for s in self.cfg_getter()["verbraucher"] if s.get("topic")})

    def on_message(self, topic, payload):
        now = time.time()
        for i, s in enumerate(self.cfg_getter()["verbraucher"]):
            if s.get("topic") != topic:
                continue
            with self.lock:
                d = self.data.setdefault(i, {"w": None, "zeit": 0, "fehler": "", "roh": ""})
                d["roh"] = payload[:200].decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)[:200]
                try:
                    d["w"] = round(parse_sensor_value(payload, s.get("json_pfad", ""), s.get("faktor", 1)), 1)
                    d["zeit"] = now
                    d["fehler"] = ""
                except (ValueError, TypeError, KeyError, IndexError) as e:
                    d["fehler"] = str(e) or type(e).__name__

    def reset(self):
        with self.lock:
            self.data = {}

    def get(self, idx):
        with self.lock:
            d = self.data.get(idx)
            return (d["w"], d["zeit"]) if d else (None, 0)

    def snapshot(self):
        out = []
        now = time.time()
        sensors = self.cfg_getter()["verbraucher"]
        with self.lock:
            for i, s in enumerate(sensors):
                d = self.data.get(i, {})
                out.append({"name": s.get("name") or f"Sensor {i + 1}", "topic": s.get("topic"),
                            "w": d.get("w"), "alter_s": round(now - d["zeit"], 1) if d.get("zeit") else None,
                            "fehler": d.get("fehler", ""), "roh": d.get("roh", "")})
        return out


# --------------------------------------------------------------------------
def target_power(cfg, sensor_w, vals):
    """Entladeleistung so, dass am Huawei-Zähler höchstens (WP-Leistung - Reserve) hinausfließt.

    Am Huawei-Zähler gilt: Abgabe = PV - Haus + Entladung.  Ohne Akku wäre sie
    grund = Netzleistung + Akkuleistung (Akkuleistung + = laden). Gewünscht:
    grund + P = WP - Reserve  ->  P = WP - Reserve - grund.
    """
    p = cfg["lastspitze"]
    if sensor_w is None or vals.get("netz_leistung") is None or vals.get("akku_leistung") is None:
        return 0
    grund = float(vals["netz_leistung"]) + float(vals["akku_leistung"])
    want = float(sensor_w) - float(p["reserve_w"]) - grund
    cap = min(float(p["max_leistung_w"]), float(sensor_w) - float(p["reserve_w"]),
              float(vals.get("akku_max_entladen") or 1e9))
    return int(max(0.0, min(want, cap)) // 100 * 100)


def peak_checks(cfg, sensor_w, sensor_ts, mqtt_ok, vals, static, st, now, fault, budget_ok,
                charge_busy, foreign_zwang, starting):
    """Voraussetzungen für das Entladen. Liste (Bezeichnung, ok, Hinweis). Rein funktional."""
    p = cfg["lastspitze"]
    out = []

    def add(name, ok, info=""):
        out.append((name, bool(ok), info))

    add("Funktion eingeschaltet", p["aktiv"], "" if p["aktiv"] else "aus")
    add("Keine Störung", not fault, fault or "")
    if p["probebetrieb"]:
        add("Schreibfreigabe", True, "Probebetrieb – es wird nichts geschrieben")
    else:
        r = write_guard(cfg, static, st, now)
        add("Schreibfreigabe (PIN, bestätigte Anlage, Verbindung)", r is None, r or "")
    sensors = cfg["verbraucher"]
    idx = int(p["sensor"])
    add("Sensor eingerichtet", 0 <= idx < len(sensors) and bool(sensors[idx].get("topic")),
        "" if 0 <= idx < len(sensors) else "unter Einstellungen → Verbraucher-Sensoren anlegen")
    add("MQTT verbunden", mqtt_ok, "" if mqtt_ok else "MQTT ist aus oder getrennt")
    age = now - sensor_ts if sensor_ts else None
    fresh = sensor_w is not None and age is not None and age <= float(p["max_alter_s"])
    add("Sensorwert aktuell", fresh, "" if fresh else
        ("noch kein Wert empfangen" if age is None else f"letzter Wert vor {int(age)} s"))
    soc, cap = vals.get("akku_soc"), vals.get("akku_kapazitaet")
    akku_ok = bool(vals.get("_akku")) and soc is not None and 0 <= soc <= 100 and cap and 1000 <= cap <= 100000
    add("Akku erkannt und Werte plausibel", akku_ok, "" if akku_ok else f"SOC {soc}")
    need = float(p["min_soc"]) + (2 if starting else 0)
    add(f"Ladezustand über Mindest-SOC ({p['min_soc']:g} %)", akku_ok and soc > need,
        "" if akku_ok and soc > need else f"SOC {soc} %")
    add("Huawei-Zähler liefert Werte (für die Regelung)", bool(vals.get("_zaehler")) and
        vals.get("netz_leistung") is not None, "" if vals.get("_zaehler") else "kein Smart Meter")
    add("Keine Netzladung aktiv", not charge_busy, charge_busy or "")
    add("Kein manuelles Zwangsladen/-entladen", not foreign_zwang, "" if not foreign_zwang else "läuft")
    add("Schreib-Budget nicht erschöpft", budget_ok, "" if budget_ok else "zu viele Befehle")
    return out


# --------------------------------------------------------------------------
class PeakHistory:
    """Verlauf für das Diagramm: je 15 s ein Punkt, 24 h, wird regelmäßig gespeichert.
    Punkt = [t, Verbraucher W (Höchstwert), Entladung Lastspitze W, Probebetrieb-Ziel W,
             Restbezug Verbraucher W (berechnet), SOC %]"""

    KEYS = ("w", "entladen", "probe", "rest", "soc")

    def __init__(self, path=None):
        self.path = path
        self.lock = threading.Lock()
        self.rows = deque()
        self.cur = None
        self.saved = time.time()
        self._load()

    def _load(self):
        if not self.path:
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            lim = time.time() - VERLAUF_DAUER_S
            for r in data.get("punkte", []):
                if isinstance(r, list) and len(r) == 6 and r[0] >= lim:
                    self.rows.append(r)
        except (OSError, ValueError, TypeError):
            pass

    def save(self):
        if not self.path:
            return
        with self.lock:
            data = {"punkte": list(self.rows)}
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError:
            pass
        self.saved = time.time()

    def add(self, now, w, entladen, probe, rest, soc):
        slot = int(now // VERLAUF_RASTER_S * VERLAUF_RASTER_S)

        def mx(a, b):
            return b if a is None else (a if b is None else max(a, b))
        with self.lock:
            if self.cur and self.cur[0] != slot:
                self.rows.append(self.cur)
                self.cur = None
            if self.cur is None:
                self.cur = [slot, None, 0, 0, None, None]
            c = self.cur
            c[1] = mx(c[1], None if w is None else round(w))
            c[2] = max(c[2], int(entladen or 0))
            c[3] = max(c[3], int(probe or 0))
            c[4] = mx(c[4], None if rest is None else round(rest))
            if soc is not None:
                c[5] = round(float(soc), 1)
            lim = now - VERLAUF_DAUER_S
            while self.rows and self.rows[0][0] < lim:
                self.rows.popleft()
        if now - self.saved > 300:
            self.save()

    def get(self, hours, max_points=1500):
        lim = time.time() - hours * 3600
        with self.lock:
            rows = [r for r in self.rows if r[0] >= lim] + ([list(self.cur)] if self.cur else [])
        if len(rows) <= max_points:
            return rows
        # verdichten: Höchstwerte behalten, damit Spitzen sichtbar bleiben
        n = -(-len(rows) // max_points)
        out = []
        for i in range(0, len(rows), n):
            g = rows[i:i + n]
            vals = lambda k: [r[k] for r in g if r[k] is not None]  # noqa: E731
            out.append([g[0][0]] + [max(vals(k)) if vals(k) else None for k in (1, 2, 3, 4)] +
                       [g[-1][5]])
        return out


# --------------------------------------------------------------------------
class PeakShaver(threading.Thread):
    def __init__(self, cfg_getter, poller, sensors, mqtt_state, smart, log, state_path=None, history=None):
        super().__init__(daemon=True, name="Lastspitzen")
        self.cfg_getter = cfg_getter
        self.poller = poller
        self.sensors = sensors
        self.mqtt_state = mqtt_state          # () -> bool verbunden
        self.smart = smart
        self.log = log
        self.state_path = state_path
        self.active = False
        self.cmd_end = 0
        self.cmd_power = 0
        self.last_cmd = 0
        self.start_ts = 0
        self.above_since = 0
        self.below_since = 0
        self.low_since = 0
        self.exhausted = False   # Höchstdauer erreicht -> erst nach Abfall unter die Schwelle wieder
        self.fault = ""
        self.status = "aus"
        self.checks = []
        self.sim_note = ""
        self.ziel_w = 0
        self.cmds = deque(maxlen=300)
        self._stop_ev = threading.Event()
        self._wake = threading.Event()
        self._last_err = None
        self.history = history if history is not None else PeakHistory()
        self._load()

    # ------------------------------------------------------------------
    def _load(self):
        if not self.state_path:
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                d = json.load(f)
            self.active = bool(d.get("aktiv"))
            self.cmd_end = float(d.get("cmd_end") or 0)
            self.fault = d.get("stoerung") or ""
            if self.active:
                self.log("Lastspitzen: beim letzten Beenden lief noch eine Entladung – wird beendet")
        except (OSError, ValueError, TypeError):
            pass

    def _save(self):
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"aktiv": self.active, "cmd_end": self.cmd_end, "stoerung": self.fault}, f)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _set_fault(self, text):
        if not self.fault:
            self.log(f"Lastspitzen: STÖRUNG – {text}. Gesperrt bis zum Quittieren.")
        self.fault = text
        self._save()

    def acknowledge(self):
        self.fault = ""
        self.cmds.clear()
        self._save()
        self._wake.set()

    def poke(self):
        self._wake.set()

    def stop(self):
        self._stop_ev.set()
        self._wake.set()

    def shutdown(self):
        self.history.save()
        if self.active:
            self._stop_discharge("Programm wird beendet")

    def budget_ok(self, now=None):
        now = now or time.time()
        return (sum(1 for t in self.cmds if now - t < 3600) < MAX_CMDS_HOUR and
                sum(1 for t in self.cmds if now - t < 86400) < MAX_CMDS_DAY)

    def snapshot(self):
        cfg = self.cfg_getter()
        idx = int(cfg["lastspitze"]["sensor"])
        w, ts = self.sensors.get(idx)
        return {"status": self.status, "aktiv_entladen": self.active, "stoerung": self.fault,
                "leistung_w": self.cmd_power if self.active else 0, "ziel_w": self.ziel_w,
                "sensor_w": w, "sensor_alter_s": round(time.time() - ts, 1) if ts else None,
                "probe_hinweis": self.sim_note,
                "pruefungen": [{"name": n, "ok": ok, "info": i} for n, ok, i in self.checks],
                "sensoren": self.sensors.snapshot()}

    # ------------------------------------------------------------------
    def run(self):
        while not self._stop_ev.is_set():
            try:
                self._step()
            except Exception as e:  # noqa: BLE001 – Thread darf nicht sterben
                self.log(f"Lastspitzen: unerwarteter Fehler: {type(e).__name__}: {e}")
                if self.active:
                    self._set_fault(f"interner Fehler ({type(e).__name__})")
                    self._stop_discharge("interner Fehler")
            self._wake.wait(2)
            self._wake.clear()

    def _charge_busy(self):
        if self.smart is None:
            return ""
        if self.smart.active:
            return "Netzladung (Smart-Laden/Schnellaktion) läuft"
        return ""

    def _step(self):
        try:
            self._step_inner()
        finally:
            self._record()

    def _record(self):
        """Ein Punkt für das Diagramm – Fehler hier dürfen die Regelung nie stören."""
        try:
            vals, _, _ = self.poller.snapshot()
            w, ts = self.sensors.get(int(self.cfg_getter()["lastspitze"]["sensor"]))
            now = time.time()
            if w is not None and now - ts > float(self.cfg_getter()["lastspitze"]["max_alter_s"]):
                w = None
            rest = None
            netz = vals.get("netz_leistung")
            if w is not None and netz is not None:
                # Was der Verbraucher noch aus dem Netz zieht: Abgabe des Huawei-Zweigs geht in den Verbraucher
                rest = max(0.0, w - max(0.0, float(netz)))
            self.history.add(now, w, self.cmd_power if self.active else 0,
                             self.ziel_w if self.sim_note else 0, rest, vals.get("akku_soc"))
        except Exception:  # noqa: BLE001
            pass

    def _step_inner(self):
        cfg = self.cfg_getter()
        p = cfg["lastspitze"]
        now = time.time()
        vals, static, st = self.poller.snapshot()
        idx = int(p["sensor"])
        w, ts = self.sensors.get(idx)
        zw = vals.get("st_zwang")
        foreign = bool(zw) and not self.active
        # eigenes Entladen vom Wechselrichter beendet?
        if self.active and zw == 0 and now > self.last_cmd + 90:
            self.log("Lastspitzen: Zwangsentladen ist beendet (vom Wechselrichter oder abgelaufen)")
            self.active = False
            self._save()
        self.checks = peak_checks(cfg, w, ts, self.mqtt_state(), vals, static, st, now, self.fault,
                                  self.budget_ok(now), self._charge_busy(), foreign, not self.active)
        failed = [(n, i) for n, ok, i in self.checks if not ok]
        thr, hyst = float(p["schwelle_w"]), float(p["hysterese_w"])
        delay = float(p["verzoegerung_s"])
        # Auslöser mit Verzögerung (entprellt kurze Spitzen, z. B. Verdichteranlauf)
        if w is not None and w >= thr:
            self.above_since = self.above_since or now
            self.below_since = 0
        elif w is not None and w < thr - hyst:
            self.below_since = self.below_since or now
            self.above_since = 0
        triggered = bool(self.above_since) and now - self.above_since >= delay
        released = bool(self.below_since) and now - self.below_since >= delay
        if released:
            self.exhausted = False
        self.ziel_w = target_power(cfg, w, vals) if w is not None else 0

        if failed:
            reason = f"{failed[0][0]}: {failed[0][1]}" if failed[0][1] else failed[0][0]
            self.status = "aus" if not p["aktiv"] else ("STÖRUNG – " + self.fault if self.fault else "Gesperrt – " + reason)
            self.sim_note = ""
            if self.active:
                self._stop_discharge("Prüfung nicht bestanden: " + reason)
            return

        too_long = self.active and now - self.start_ts > float(p["max_dauer_min"]) * 60
        if p["probebetrieb"]:
            if self.active:
                self._stop_discharge("Probebetrieb eingeschaltet")
            if triggered and self.ziel_w >= START_MIN_W:
                note = f"Probebetrieb: würde jetzt mit {self.ziel_w} W entladen (Verbraucher {w:.0f} W)"
                if not self.sim_note:
                    self.log(note)
                self.sim_note = note
                self.status = note
            else:
                if self.sim_note:
                    self.log("Probebetrieb: würde das Entladen jetzt beenden")
                self.sim_note = ""
                self.status = "Probebetrieb – wartet auf Lastspitze" + (f" (Verbraucher {w:.0f} W)" if w is not None else "")
            return

        if self.active:
            stop_reason = None
            if released:
                stop_reason = "Verbraucher wieder unter der Schwelle"
            elif too_long:
                stop_reason = f"Höchstdauer {p['max_dauer_min']:g} min erreicht"
                self.exhausted = True
            else:
                if self.ziel_w < STOP_MIN_W:
                    self.low_since = self.low_since or now
                else:
                    self.low_since = 0
                if self.low_since and now - self.low_since >= max(delay, 30):
                    stop_reason = "keine nennenswerte Leistung nötig (PV-Überschuss deckt den Verbraucher)"
            if stop_reason:
                self._stop_discharge(stop_reason)
                self.status = "Wartet auf Lastspitze – zuletzt beendet: " + stop_reason
                return
            # Leistung nachführen / Auftrag verlängern (nie unter 100 W schreiben)
            if self.ziel_w < STOP_MIN_W:
                self.ziel_w = 100
            if (abs(self.ziel_w - self.cmd_power) >= 400 or self.cmd_end - now < 180) and now - self.last_cmd >= 30:
                self._start_discharge(self.ziel_w, "angepasst")
            self.status = (f"Fängt Lastspitze ab: entlädt mit {self.cmd_power} W "
                           f"(Verbraucher {w:.0f} W, Reserve {p['reserve_w']:g} W)")
            return

        if self.exhausted:
            self.status = "Höchstdauer erreicht – wartet, bis der Verbraucher wieder unter die Schwelle fällt"
            return
        if triggered and not too_long and self.ziel_w >= START_MIN_W and now - self.last_cmd > 60:
            self.start_ts = now
            self.low_since = 0
            self._start_discharge(self.ziel_w, "gestartet")
            if self.active:
                self.status = f"Fängt Lastspitze ab: entlädt mit {self.cmd_power} W (Verbraucher {w:.0f} W)"
            return
        self.status = "Wartet auf Lastspitze" + (f" (Verbraucher {w:.0f} W, Schwelle {thr:.0f} W)" if w is not None else "")

    # ------------------------------------------------------------------ Schreiben
    def _execute(self, writes, strict=True):
        cfg = self.cfg_getter()
        self.cmds.append(time.time())
        if not self.budget_ok():
            self._set_fault("Schreib-Budget überschritten (mögliche Fehlfunktion)")
            raise ControlError("Schreib-Budget überschritten")
        lock = self.smart._io if self.smart is not None else threading.RLock()
        with lock:
            return self.poller.execute(make_executor(writes, cfg["steuerung"]["geraet_sn"], strict=strict), timeout=60)

    def _start_discharge(self, power, what):
        self.last_cmd = time.time()
        power = int(power)
        try:
            self._execute([("st_zwang_modus", 0), ("st_zwang_entladeleistung", power),
                           ("st_zwang_dauer", MAX_CMD_MIN), ("st_zwang", 2)])
            if not self.active:
                self.log(f"Lastspitzen: Entladen gestartet ({power} W, Auftrag {MAX_CMD_MIN} min)")
            elif abs(power - self.cmd_power) >= 400:
                self.log(f"Lastspitzen: Leistung angepasst auf {power} W")
            self.active = True
            self.cmd_power = power
            self.cmd_end = time.time() + MAX_CMD_MIN * 60
            self._save()
        except (ControlError, ModbusError, OSError) as e:
            self.log(f"Lastspitzen: Start fehlgeschlagen: {e}")
            if isinstance(e, ControlError):
                self._set_fault(str(e))
            if self.active:
                self._stop_discharge("Fehler beim Anpassen")

    def _stop_discharge(self, reason):
        self.last_cmd = time.time()
        sn = self.cfg_getter()["steuerung"]["geraet_sn"]
        if not sn:
            self.active = False
            return
        try:
            with (self.smart._io if self.smart is not None else threading.RLock()):
                self.poller.execute(make_executor([("st_zwang", 0)], sn, strict=False), timeout=60)
            self.cmds.append(time.time())
            self.log(f"Lastspitzen: Entladen beendet ({reason})")
            self.active = False
            self.cmd_power = 0
            self._save()
            self._last_err = None
        except (ControlError, ModbusError, OSError) as e:
            if str(e) != self._last_err:
                self.log(f"Lastspitzen: Stopp fehlgeschlagen ({e}) – wird wiederholt; der Wechselrichter beendet "
                         f"das Entladen spätestens nach {MAX_CMD_MIN} min selbst")
            self._last_err = str(e)
            if time.time() > self.cmd_end + 60:
                self.active = False
                self._save()
