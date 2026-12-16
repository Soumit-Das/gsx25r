"""
Journeys: a long trip you start and stop yourself, across many rides, days and states.

Distance comes from up to four sources, shown side by side:
  ECU     road speed from the bike's ECU, added up while connected
  GPS     this laptop/phone's location (browser geolocation), when you switch it on
  Odo     start / end odometer readings you type in
  Meter   your bike's trip-meter reading you type in at the end (most trusted)

Fuel stops record place, price per litre (different in every state), litres and amount, with an
optional photo of the pump display that AI can read for you (vision.py).

Mileage uses the fill-to-fill method: km between the first and last FULL-tank stops, divided by
the litres added after the first full stop. That's the real-world number, independent of the app's estimate.
"""
import json, logging, math, os, threading, time, uuid

import paths

log = logging.getLogger("journey")


def _dir(jid=None, *sub):
    """Folder for all journeys, one journey (jid), or a subfolder of it, e.g. _dir(jid, 'photos').
    Created if missing.
    """
    return paths.data("journeys", *( [jid] if jid else []), *sub)


def haversine_m(a, b):
    """Great-circle distance in metres between two (lat, lon) points."""
    r = 6371000
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


class KalmanLatLong:
    """Smooths noisy phone GPS before distances are summed (the stationary-jitter and jump problems).
    Same simple filter used by many open-source trackers (e.g. the KalmanLatLong used with Android
    location apps, and the idea behind maddevsio/mad-location-manager and lacker/ikalman):
    position variance grows with time x q^2 between fixes, each fix is weighted by its reported accuracy."""
    def __init__(self, q=3.0):
        """q: how fast the real position may change (metres/second). var < 0 means no fix yet."""
        self.q, self.var, self.t, self.lat, self.lon, self.rejects = q, -1.0, 0.0, 0.0, 0.0, 0

    def process(self, lat, lon, acc, t):
        """Blend one GPS fix (with its accuracy in metres) into the smoothed position and return (lat,
        lon). Poor fixes move it less.
        """
        acc = max(1.0, acc)
        if self.var < 0:
            self.t, self.lat, self.lon, self.var = t, lat, lon, acc * acc
            return self.lat, self.lon
        dt = t - self.t
        if dt > 0:
            self.var += dt * self.q * self.q
            self.t = t
        k = self.var / (self.var + acc * acc)
        self.lat += k * (lat - self.lat)
        self.lon += k * (lon - self.lon)
        self.var = (1 - k) * self.var
        return self.lat, self.lon


class Journeys:
    """Multi-day journeys (e.g. Bengaluru -> Goa): distance from ECU and GPS, fuel/food stops, pump
    photos, notes.

    One journey can be running at a time (self.cur); it is saved to data/journeys/<id>/journey.json.
    """
    def __init__(self, settings):
        """settings: Settings. Resumes a journey that was still running when the app was closed."""
        self.st = settings
        self.lock = threading.RLock()
        self.cur = None
        self._saved = 0
        self.kf, self.gps_stats = KalmanLatLong(), {"fixes": 0, "accepted": 0, "speed_kmh": None}
        aid = settings["journey_active"]
        if aid:
            try:
                self.cur = self.load(aid)
            except Exception:
                log.exception("active journey %s could not be loaded", aid)
                settings.set(journey_active=None)

    # ---------------------------------------------------------------- storage
    @staticmethod
    def load(jid):
        """Load a saved journey by id. The id is checked so it can't point outside the journeys folder.
        """
        if not jid.replace("-", "").isalnum():
            raise ValueError("bad journey id")
        with open(os.path.join(_dir(jid), "journey.json"), encoding="utf-8") as f:
            return json.load(f)

    def save(self, force=True):
        """Write the running journey to disk; without force at most every 15 s (GPS updates are
        frequent).
        """
        with self.lock:
            if not self.cur or (not force and time.time() - self._saved < 15):
                return
            p = os.path.join(_dir(self.cur["id"]), "journey.json")
            with open(p + ".tmp", "w", encoding="utf-8") as f:
                json.dump(self.cur, f)
            os.replace(p + ".tmp", p)
            self._saved = time.time()

    @staticmethod
    def listing():
        """Summaries of all saved journeys, newest first. Unreadable folders are skipped."""
        out = []
        for jid in sorted(os.listdir(_dir()), reverse=True):
            try:
                j = Journeys.load(jid)
                out.append({"id": jid, "name": j["name"], "start": j["start"], "end": j.get("end"),
                            "status": j["status"], **{k: v for k, v in summary(j).items() if k in ("km", "spend", "kmpl", "litres")}})
            except Exception:
                pass
        return out

    # ---------------------------------------------------------------- lifecycle
    def start(self, name, start_odo=None, full_at_start=False):
        """Start a new journey. start_odo: odometer at the start (optional). full_at_start: tank filled
        to full at the start. Raises ValueError if one is already running.
        """
        with self.lock:
            if self.cur:
                raise ValueError(f"journey '{self.cur['name']}' is already running. End it first.")
            jid = time.strftime("%Y%m%d-%H%M%S")
            self.cur = {"id": jid, "name": name or f"Journey {time.strftime('%d %b %Y')}", "start": time.time(), "end": None,
                        "status": "active", "start_odo": start_odo, "end_odo": None, "manual_km": None,
                        "full_at_start": bool(full_at_start), "ecu_km": 0.0, "est_fuel_l": 0.0,
                        "gps_km": 0.0, "gps": [], "gps_last": None, "stops": [], "notes": ""}
            self.st.set(journey_active=jid)
            self.save()
            log.info("journey started: %s", self.cur["name"])
            return self.cur

    def end(self, manual_km=None, end_odo=None):
        """End the running journey. manual_km / end_odo let you correct the distance by hand."""
        with self.lock:
            if not self.cur:
                raise ValueError("no journey running")
            self.cur.update(end=time.time(), status="ended",
                            manual_km=manual_km if manual_km is not None else self.cur["manual_km"],
                            end_odo=end_odo if end_odo is not None else self.cur["end_odo"])
            self.save()
            j, self.cur = self.cur, None
            self.st.set(journey_active=None)
            log.info("journey ended: %s", j["name"])
            return j

    def update(self, jid, **kw):
        """Edit a journey's details (only the listed fields can be changed)."""
        allowed = {"name", "manual_km", "start_odo", "end_odo", "notes", "full_at_start"}
        with self.lock:
            j = self.cur if self.cur and self.cur["id"] == jid else self.load(jid)
            j.update({k: v for k, v in kw.items() if k in allowed})
            self._write(j)
            return j

    def _write(self, j):
        """Save a journey dict: the running one in memory + disk, an old one straight to its file.
        """
        if self.cur and j["id"] == self.cur["id"]:
            self.cur = j
            self.save()
        else:
            with open(os.path.join(_dir(j["id"]), "journey.json"), "w", encoding="utf-8") as f:
                json.dump(j, f)

    # ---------------------------------------------------------------- live inputs
    def ecu_tick(self, km, fuel_l):
        """Add distance and estimated fuel measured by the bike (called from State.update_block)."""
        with self.lock:
            if self.cur:
                self.cur["ecu_km"] += km
                self.cur["est_fuel_l"] += fuel_l
        self.save(force=False)

    def gps_point(self, lat, lon, acc, t=None, gps_speed=None, ecu_speed=None):
        """One location fix -> Kalman-smoothed position -> distance added only when really moving.
        gps_speed (m/s, from the phone) and ecu_speed (km/h, from the bike) are used to detect standing still."""
        with self.lock:
            if not self.cur:
                return {"accepted": False, "why": "no journey running"}
            t = t if t is not None else time.time()
            self.gps_stats["fixes"] += 1
            if gps_speed is not None and gps_speed >= 0:
                self.gps_stats["speed_kmh"] = round(gps_speed * 3.6, 1)
            if acc is None or acc > 50:
                return {"accepted": False, "why": f"accuracy ±{acc:.0f} m too poor" if acc else "no accuracy"}
            last = self.cur.get("gps_last")
            if last and t - last[0] > 0:
                raw_d = haversine_m((last[1], last[2]), (lat, lon))
                if raw_d / (t - last[0]) * 3.6 > 200 and raw_d > 3 * acc + 30:          # teleport: reject
                    self.kf.rejects += 1
                    if self.kf.rejects > 3:                                              # we were the ones lost: reset
                        self.kf = KalmanLatLong()
                        self.kf.process(lat, lon, acc, t)
                        self.cur["gps_last"] = [t, lat, lon, acc]
                    return {"accepted": False, "why": "jump too fast to be real"}
            self.kf.rejects = 0
            flat, flon = self.kf.process(lat, lon, acc, t)
            still = (ecu_speed is not None and ecu_speed < 1) or (gps_speed is not None and 0 <= gps_speed < 0.8)
            if last:
                d = haversine_m((last[1], last[2]), (flat, flon))
                if still:
                    return {"accepted": False, "why": "standing still"}
                if d < max(5.0, 0.4 * acc):
                    return {"accepted": False, "why": "not moved enough (GPS jitter)"}
                self.cur["gps_km"] += d / 1000
            self.cur["gps_last"] = [t, flat, flon, acc]
            self.cur["gps"].append([round(t), round(flat, 6), round(flon, 6)])
            self.gps_stats["accepted"] += 1
        self.save(force=False)
        return {"accepted": True, "gps_km": round(self.cur["gps_km"], 3)}

    def auto_km(self):
        """Best automatic distance of the running journey: the larger of ECU km and GPS km (one may
        have gaps).
        """
        with self.lock:
            if not self.cur:
                return None
            return max(self.cur["ecu_km"], self.cur["gps_km"])

    # ---------------------------------------------------------------- fuel stops
    def add_stop(self, stop):
        """Add a stop (fuel, food, rest...) to the running journey; it gets an id, time and the
        distance so far.
        """
        with self.lock:
            if not self.cur:
                return None
            s = {"id": uuid.uuid4().hex[:8], "t": time.time(), "auto_km": round(self.auto_km() or 0, 2)} | stop
            self.cur["stops"].append(s)
            self.save()
            return s

    def edit_stop(self, jid, sid, **kw):
        """Change fields of one stop in a journey."""
        with self.lock:
            j = self.cur if self.cur and self.cur["id"] == jid else self.load(jid)
            for s in j["stops"]:
                if s["id"] == sid:
                    s.update({k: v for k, v in kw.items() if k in STOP_FIELDS})
            self._write(j)
            return j

    def delete_stop(self, jid, sid):
        """Remove one stop from a journey."""
        with self.lock:
            j = self.cur if self.cur and self.cur["id"] == jid else self.load(jid)
            j["stops"] = [s for s in j["stops"] if s["id"] != sid]
            self._write(j)
            return j

    def save_photo(self, data, ext="jpg"):
        """Save a pump/receipt photo into the journey's photos folder; returns (journey id, file name)."""
        jid = self.cur["id"] if self.cur else "no-journey"
        name = time.strftime("pump-%Y%m%d-%H%M%S") + f".{ext}"
        with open(os.path.join(_dir(jid, "photos"), name), "wb") as f:
            f.write(data)
        return jid, name


STOP_FIELDS = {"place", "price_per_l", "litres", "amount", "full", "odo", "note", "photo", "extracted"}


def _stop_km(j, s):
    """Distance into the journey at a fuel stop: odometer if given, else the app's auto distance."""
    if s.get("odo") not in (None, "") and j.get("start_odo") not in (None, ""):
        return float(s["odo"]) - float(j["start_odo"])
    return s.get("auto_km")


def summary(j):
    """Totals for a journey: distance (manual > odometer > automatic, in that order of trust), fuel
    bought, cost, km/L and stop counts.
    """
    stops = j.get("stops", [])
    auto = max(j.get("ecu_km", 0), j.get("gps_km", 0))
    odo_km = (float(j["end_odo"]) - float(j["start_odo"])) if j.get("end_odo") not in (None, "") and j.get("start_odo") not in (None, "") else None
    if j.get("manual_km") not in (None, ""):
        km, src = float(j["manual_km"]), "your trip meter"
    elif odo_km:
        km, src = odo_km, "odometer readings"
    elif j.get("ecu_km", 0) >= j.get("gps_km", 0) and j.get("ecu_km", 0) > 0:
        km, src = j["ecu_km"], "ECU road speed"
    else:
        km, src = j.get("gps_km", 0), "GPS"
    litres = sum(float(s.get("litres") or 0) for s in stops)
    spend = sum(float(s.get("amount") or 0) or float(s.get("litres") or 0) * float(s.get("price_per_l") or 0) for s in stops)
    prices = [float(s["price_per_l"]) for s in stops if s.get("price_per_l")]
    avg_price = (spend / litres) if litres > 0 else None

    # fill-to-fill mileage
    kmpl, method, f2f = None, None, None
    fulls = [s for s in stops if s.get("full")]
    if len(fulls) >= 2:
        a, b = fulls[0], fulls[-1]
        ka, kb = _stop_km(j, a), _stop_km(j, b)
        added = sum(float(s.get("litres") or 0) for s in stops if a["t"] < s["t"] <= b["t"])
        if ka is not None and kb is not None and added > 0 and kb > ka:
            kmpl, method = (kb - ka) / added, "fill-to-fill (between full-tank stops)"
            f2f = {"km": round(kb - ka, 1), "litres": round(added, 2)}
    if kmpl is None and j.get("full_at_start") and fulls and km > 0:
        b = fulls[-1]
        kb = _stop_km(j, b)
        added = sum(float(s.get("litres") or 0) for s in stops if s["t"] <= b["t"])
        if kb and added > 0:
            kmpl, method = kb / added, "full tank at start to last full stop"
            f2f = {"km": round(kb, 1), "litres": round(added, 2)}
    used = km / kmpl if kmpl else None
    return {"km": round(km, 1), "km_source": src, "km_sources": {"ecu": round(j.get("ecu_km", 0), 1), "gps": round(j.get("gps_km", 0), 1),
            "odometer": round(odo_km, 1) if odo_km else None, "trip_meter": j.get("manual_km")},
            "litres": round(litres, 2), "spend": round(spend, 2), "stops": len(stops),
            "avg_price": round(avg_price, 2) if avg_price else None, "min_price": min(prices) if prices else None, "max_price": max(prices) if prices else None,
            "kmpl": round(kmpl, 1) if kmpl else None, "kmpl_method": method, "f2f": f2f,
            "fuel_used_l": round(used, 2) if used else None,
            "fuel_cost_used": round(used * avg_price, 2) if used and avg_price else None,
            "cost_per_km": round(used * avg_price / km, 2) if used and avg_price and km else (round(spend / km, 2) if km and spend else None),
            "app_est_fuel_l": round(j.get("est_fuel_l", 0), 2),
            "duration_s": (j.get("end") or time.time()) - j["start"]}
