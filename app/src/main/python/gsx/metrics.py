"""
Settings (data/settings.json), fuel model, acceleration timers, service reminders, alerts, charging check.

FUEL: the Gixxer has no airflow sensor, so fuel is estimated by "speed-density", the same physics the ECU uses:
    air (g/s)  = MAP x displacement x (rpm/2/60) x VE / (R x T_intake)
    fuel (g/s) = air / AFR        petrol 745 g/L
Absolute accuracy depends on VE (volumetric efficiency). Fill-up calibration fixes that: fill to the brim, ride,
fill to the brim again, enter the litres. The app compares real vs estimated and corrects itself (fuel_factor).
"""
import json, logging, math, os, threading, time

import paths

log = logging.getLogger("metrics")

DEFAULTS = {
    "fuel_price": 103.0, "currency": "₹", "displacement_l": 0.249, "ve": 0.9, "fuel_factor": 1.0,
    "shift_rpm": 9000, "redline_rpm": 10500, "max_speed_dial": 180,
    "eot_warn": 115, "rev_cold_rpm": 5000,
    "fan_on_c": 93.0, "fan_off_c": 88.0, "fan_on_obs": [], "fan_off_obs": [],
    "cold_start_below_c": 40.0, "warm_ready_c": 60.0, "oil_circulate_s": 45, "long_rest_days": 2.0, "last_engine_off_t": None,
    "odo_base": None, "odo_base_app_km": 0.0,
    "total_km": 0.0, "total_fuel_raw_l": 0.0, "total_engine_s": 0.0,
    "fill_mark": None, "fills": [],
    "best_times": {}, "best_brake": {},
    "tank_l": None, "reserve_l": 2.5, "trip_a_base": None, "trip_b_base": None,
    "init_method": None,
    "journey_active": None, "bike_photo": None,
    "anthropic_api_key": "", "vision_model": "claude-haiku-5-5",
    "reminders": [
        {"id": "oil", "name": "Engine oil change", "every_km": 3000, "last_done_odo": None, "nag": "daily"},
        {"id": "chain", "name": "Chain lube", "every_km": 500, "last_done_odo": None, "nag": "ride"},
    ],
}


class Settings:
    """Persistent per-bike settings and running totals, stored in data/settings-<bike>.json.

    Read with st['key'], change with st.set(key=value) or st.add('total_km', x). Missing keys fall
    back to DEFAULTS, so old files keep working after an update. Writes go to a .tmp file first so a
    crash can never corrupt the file.
    """
    def __init__(self, bike_id):
        """Load the bike's settings file over the defaults (a missing or broken file just means
        defaults).
        """
        self.file = os.path.join(paths.data(), f"settings-{bike_id}.json")
        self.lock = threading.RLock()
        self.v = json.loads(json.dumps(DEFAULTS))
        try:
            with open(self.file, encoding="utf-8") as f:
                self.v.update(json.load(f))
        except FileNotFoundError:
            pass
        except Exception:
            log.exception("settings file unreadable, using defaults")
        self._dirty, self._saved = False, 0

    def __getitem__(self, k):
        """st['key'] -> current value (thread-safe)."""
        with self.lock:
            return self.v[k]

    def set(self, **kw):
        """Change one or more settings and save immediately."""
        with self.lock:
            self.v.update(kw)
            self._dirty = True
        self.save(force=True)

    def add(self, k, x):
        """Add x to a running total such as total_km or total_fuel_raw_l (saved later by save())."""
        with self.lock:
            self.v[k] = (self.v.get(k) or 0) + x
            self._dirty = True

    def save(self, force=False):
        """Write the file if something changed. Without force it saves at most every 10 s, because
        totals change ~10x a second.
        """
        with self.lock:
            if not self._dirty or (not force and time.time() - self._saved < 10):
                return
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.v, f, indent=1, ensure_ascii=False)
            os.replace(tmp, self.file)
            self._dirty, self._saved = False, time.time()

    def public(self):
        """Settings safe to show/send: the API key is never included, only whether one is set."""
        with self.lock:
            v = json.loads(json.dumps(self.v))
        v["anthropic_api_key"] = bool(v.get("anthropic_api_key")) or bool(os.environ.get("ANTHROPIC_API_KEY"))
        return v

    # ---- odometer
    def odo(self):
        """The bike's odometer reading: the value you entered once + km the app has measured since
        then. None until you enter it.
        """
        with self.lock:
            if self.v["odo_base"] is None:
                return None
            return self.v["odo_base"] + self.v["total_km"] - self.v["odo_base_app_km"]


# --------------------------------------------------------------------------- fuel
def fuel_lph(st, rpm, map_kpa, iat_c, tps):
    """Estimated fuel flow in litres/hour (already corrected by the fill-up factor)."""
    if not rpm or rpm < 300 or map_kpa is None:
        return 0.0
    t_k = (iat_c if iat_c is not None and -30 < iat_c < 80 else 30) + 273.15
    air_g_s = (map_kpa * 1000 * st["displacement_l"] / 1000 * (rpm / 120) * st["ve"]) / (287.05 * t_k) * 1000
    afr = 13.0 if (tps or 0) > 70 else 14.7          # richer at wide-open throttle
    if map_kpa < 28 and (tps or 0) < 1 and rpm > 2000:
        return 0.0                                    # closed throttle, engine braking: fuel cut
    return air_g_s / afr * 3600 / 745 * st["fuel_factor"]


class FuelLive:
    """Smoothed live numbers for the dashboard.
    Instant km/L is worked out from the fuel flow at this moment (not a slow average, which lags and shoots up to
    silly numbers when you roll off), smoothed over ~2.5 s and capped at what the bike can really do (bike kmpl_max).
    On a closed throttle the injector is shut (fuel cut): `cut` is True and the cluster says COAST instead of a number."""
    def __init__(self):
        """lph: smoothed fuel flow (litres/hour). kmpl: smoothed instant mileage. cut: True while the
        ECU has cut fuel (coasting).
        """
        self.lph, self.kmpl, self.cut = 0.0, None, False

    def update(self, lph, speed, dt, kmax=65.0):
        """Smooth the fuel flow and instant km/L for the live screen.

        Instant km/L = speed / fuel flow, capped at kmax (from the bike profile, 65 for the GSX25R)
        so engine braking never shows an impossible number. When moving with zero fuel flow,
        cut=True and the dashboard shows COAST instead of a number. Standing still clears km/L.
        """
        a = min(1.0, dt / 1.5)
        self.lph += (lph - self.lph) * a
        moving = speed is not None and speed > 3
        self.cut = bool(moving and lph <= 0.0)
        if moving and lph > 0.05:
            k = min(kmax, speed / lph)
            self.kmpl = k if self.kmpl is None else self.kmpl + (k - self.kmpl) * min(1.0, dt / 2.5)
        elif not moving:
            self.kmpl = None


def record_fill(st, litres, full=True, price=None, place=None):
    """A fill-up. The first one starts tracking; later ones calibrate fuel_factor and give the TRUE mileage.
    A price per litre also becomes the current fuel price (prices differ by state)."""
    with st.lock:
        mark = st.v.get("fill_mark")
        rec = {"t": time.time(), "litres": litres, "odo": st.odo(), "full": full, "price_per_l": price, "place": place,
               "raw_l": st.v["total_fuel_raw_l"], "km_total": st.v["total_km"]}      # where the fuel gauge restarts from
        if price:
            st.v["fuel_price"] = float(price)
        if mark and full:
            km = st.v["total_km"] - mark["km"]
            est_raw = st.v["total_fuel_raw_l"] - mark["raw_l"]
            rec.update(km=round(km, 2), est_l=round(est_raw * st.v["fuel_factor"], 3))
            if litres > 0.2 and km > 1:
                rec["kmpl"] = round(km / litres, 2)
            if est_raw > 0.3 and litres > 0.3:
                new = max(0.4, min(2.5, litres / est_raw))
                old = st.v["fuel_factor"]
                factor = new if len([f for f in st.v["fills"] if "kmpl" in f]) == 0 else 0.5 * old + 0.5 * new
                rec.update(factor_before=round(old, 4), factor_after=round(factor, 4))
                st.v["fuel_factor"] = factor
        st.v["fills"] = (st.v.get("fills") or []) + [rec]
        if full:
            st.v["fill_mark"] = {"t": time.time(), "km": st.v["total_km"], "raw_l": st.v["total_fuel_raw_l"]}
        st._dirty = True
    st.save(force=True)
    return rec


def tank_since_fill(st):
    """Fuel used and km ridden since the last full tank, or None before the first fill-up is logged.
    """
    with st.lock:
        m = st.v.get("fill_mark")
        if not m:
            return None
        return {"km": st.v["total_km"] - m["km"], "litres": (st.v["total_fuel_raw_l"] - m["raw_l"]) * st.v["fuel_factor"], "since": m["t"]}


# --------------------------------------------------------------------------- acceleration timers
class AccelTimers:
    """Automatic 0-40/60/80/100 km/h timers: arm when the bike is stopped, start when it moves, record
    each target speed reached.
    """
    TARGETS = (40, 60, 80, 100)

    def __init__(self):
        """Start disarmed; nothing is timed until the bike has been seen standing still."""
        self.armed, self.t0, self.vmax, self.hit, self.last, self.running = False, None, 0, {}, {}, False

    def update(self, speed, now):
        """Feed one speed reading. Returns ('0-60', seconds) when a target is reached, else None."""
        if speed is None:
            return None
        if speed < 1.5:
            self.armed, self.running, self.t0, self.vmax, self.hit = True, False, None, 0, {}
            return None
        if self.armed and not self.running:
            self.running, self.t0, self.vmax, self.hit = True, now, speed, {}
            self.armed = False
        if not self.running:
            return None
        if speed < self.vmax - 6:                   # lifted off: run over
            self.running = False
            return None
        self.vmax = max(self.vmax, speed)
        new = None
        for tgt in self.TARGETS:
            if tgt not in self.hit and speed >= tgt:
                self.hit[tgt] = round(now - self.t0, 2)
                self.last[f"0-{tgt}"] = {"s": self.hit[tgt], "t": now}
                new = (f"0-{tgt}", self.hit[tgt])
        if len(self.hit) == len(self.TARGETS):
            self.running = False
        return new

    def snapshot(self, now):
        """Current run (running / elapsed seconds), targets hit in this run and the last time for each
        target.
        """
        return {"running": self.running, "elapsed": round(now - self.t0, 1) if self.running and self.t0 else None,
                "hit": {f"0-{k}": v for k, v in self.hit.items()}, "last": self.last}


# --------------------------------------------------------------------------- service reminders
def reminders(st):
    """Service reminders with km left, due odometer, progress % and status: 'setup' (no odometer yet),
    'ok', 'soon' (last 10% or 50 km) or 'overdue'.
    """
    odo = st.odo()
    out = []
    for r in st["reminders"]:
        x = dict(r)
        if odo is None or r.get("last_done_odo") is None:
            x.update(status="setup", left_km=None, due_odo=None)
        else:
            due = r["last_done_odo"] + r["every_km"]
            left = due - odo
            x.update(due_odo=round(due), left_km=round(left, 1),
                     status="overdue" if left <= 0 else "soon" if left <= max(50, r["every_km"] * 0.1) else "ok",
                     pct=max(0, min(100, 100 * (odo - r["last_done_odo"]) / r["every_km"])))
        out.append(x)
    return out


# --------------------------------------------------------------------------- alerts + charging
class Charging:
    """Battery at idle vs battery above 3500 rpm, smoothed. Tells you if the stator/regulator is charging."""
    def __init__(self):
        """Smoothed battery voltage at idle and above 3500 rpm, plus the highest seen."""
        self.idle, self.rev, self.max = None, None, None

    def update(self, rpm, volts):
        """Feed rpm and battery volts; idle (1000-2000 rpm) and revved (>3500 rpm) voltages are
        averaged separately.
        """
        if volts is None or rpm is None:
            return
        if 1000 < rpm < 2000:
            self.idle = volts if self.idle is None else self.idle * 0.95 + volts * 0.05
        elif rpm > 3500:
            self.rev = volts if self.rev is None else self.rev * 0.95 + volts * 0.05
        if rpm > 1000:
            self.max = volts if self.max is None else max(self.max, volts)

    def verdict(self):
        """Plain-English charging check from the revved voltage: waiting (not revved yet), bad (< 13.0 V
        or > 15.0 V), warn (13.0-13.5 V) or ok.
        """
        if self.rev is None:
            return {"status": "waiting", "msg": "Rev above 3500 rpm for a few seconds to test charging.", "idle": self.idle, "rev": None}
        if self.rev < 13.0:
            s, m = "bad", "Not charging enough above 3500 rpm. Check stator, regulator/rectifier and connectors."
        elif self.rev > 15.0:
            s, m = "bad", "Over-charging (above 15 V). The regulator/rectifier may be failing and can cook the battery."
        elif self.rev < 13.5:
            s, m = "warn", "Charging is weak. Keep an eye on it."
        else:
            s, m = "ok", "Charging system healthy."
        return {"status": s, "msg": m, "idle": round(self.idle, 2) if self.idle else None, "rev": round(self.rev, 2), "max": self.max}


def alerts(st, live, dtcs, charging):
    """Build the list of red/amber alerts for the dashboard: fault codes, overheating, low/high
    battery, charging problems, etc.
    """
    v = lambda k: live[k]["value"] if k in live and live[k].get("plausible") else None
    rpm, eot, bat = v("rpm"), v("eot"), v("battery")
    out = []
    if dtcs:
        out.append({"level": "bad", "id": "dtc", "msg": f"{len(dtcs)} stored trouble code(s). See Health."})
    if eot is not None and eot >= st["eot_warn"]:
        out.append({"level": "bad", "id": "hot", "msg": f"Engine temperature {eot:.0f} °C. Find a place to stop and let it cool."})
    if eot is not None and rpm and eot < st["warm_ready_c"] and rpm > st["rev_cold_rpm"]:
        out.append({"level": "warn", "id": "cold", "msg": f"Engine still cold ({eot:.0f} °C). Keep revs below {st['rev_cold_rpm']} until {st['warm_ready_c']:.0f} °C."})
    if bat is not None and rpm and rpm > 3500 and bat < 12.8:
        out.append({"level": "bad", "id": "charge", "msg": f"Battery {bat:.1f} V at {rpm:.0f} rpm: not charging."})
    if bat is not None and bat > 15.2:
        out.append({"level": "bad", "id": "overv", "msg": f"Battery {bat:.1f} V: over-charging."})
    if rpm and rpm >= st["shift_rpm"]:
        out.append({"level": "info", "id": "shift", "msg": "Shift up"})
    for r in reminders(st):
        if r["status"] == "overdue":
            out.append({"level": "warn", "id": f"svc-{r['id']}", "msg": f"{r['name']} is overdue by {-r['left_km']:.0f} km."})
    return out
