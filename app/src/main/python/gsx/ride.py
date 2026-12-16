"""
Ride computer: fuel left / range / reserve, Trip A and Trip B, mileage coach (self-learning), braking timers.

FUEL LEFT
    Starts from the last FULL fill-up (= tank size), then follows every fill-up after it:
        level = tank_l at the full fill  ->  minus fuel burned  ->  plus litres of any partial fill  ->  ...
    Fuel burned comes from the airflow model, corrected by your real fill-to-fill mileage (fuel_factor),
    so it gets more accurate with every full-tank fill-up you log.
RANGE
    litres left x mileage. Mileage = average of your last 3 real fill-to-fill results if you have them,
    else what this tank has done so far, else a starting guess (labelled as a guess).
MILEAGE COACH
    While riding steadily (no hard acceleration / braking, engine pulling, gear known) it adds distance and
    fuel into a box for each gear x 10 km/h speed band. km/L per box = distance / fuel. After a few rides the
    best boxes tell you which gear and speed give the best mileage on YOUR bike. Saved in data/eco-<bike>.json.
    It uses the model's fuel numbers, so compare boxes with each other (that is reliable even before calibration).
"""
import json, logging, os, threading, time

import paths

log = logging.getLogger("ride")

GUESS_KMPL = 35.0          # only used until there is real data; always labelled "guess"
MIN_BOX_KM = 0.8           # a speed/gear box needs this much steady riding before we trust it


# ------------------------------------------------------------------------------------------- fuel tank
def tank(st, bike, live_kmpl=None, trip_kmpl=None):
    """Fuel gauge + range for the live screen (see FUEL LEFT / RANGE in the module docstring).

    Returns litres left, percent, reserve flag, range in km and the mileage basis used for the range
    ('your fill-ups', 'this tank so far', 'this ride' or 'guess'). The level is unknown (None) until
    the first full fill-up is logged.
    """
    tank_l = float(st.v.get("tank_l") or bike.get("tank_l") or 12)
    reserve_l = float(st.v.get("reserve_l") or 2.5)
    factor = st["fuel_factor"]
    raw_now = st["total_fuel_raw_l"]
    km_now = st["total_km"]
    fills = st["fills"] or []
    true_kmpl = [f["kmpl"] for f in fills if f.get("kmpl")]
    calibrated = any("factor_after" in f for f in fills)

    # walk the fills from the last full one
    last_full = max((i for i, f in enumerate(fills) if f.get("full")), default=None)
    level, since_raw, since_km, basis = None, None, None, None
    if last_full is not None:
        f0 = fills[last_full]
        mark = st.v.get("fill_mark") or {}
        raw0 = f0.get("raw_l", mark.get("raw_l"))
        km0 = f0.get("km_total", mark.get("km"))
        if raw0 is not None:
            level, last_raw, since_raw, since_km = tank_l, raw0, raw0, km0
            for f in fills[last_full + 1:]:
                if f.get("raw_l") is None:
                    continue
                level = max(0.0, level - (f["raw_l"] - last_raw) * factor)
                level = min(tank_l, level + float(f.get("litres") or 0))
                last_raw = f["raw_l"]
            level = max(0.0, level - (raw_now - last_raw) * factor)
    out = {"tank_l": tank_l, "reserve_l": reserve_l, "calibrated": calibrated, "fills_with_mileage": len(true_kmpl)}
    if level is None:
        out.update(left_l=None, range_km=None, msg="Log a full-tank fill-up to start the fuel gauge.")
        return out
    used_since = (raw_now - since_raw) * factor
    km_since = km_now - since_km if since_km is not None else 0.0
    if true_kmpl:
        kmpl, basis = sum(true_kmpl[-3:]) / len(true_kmpl[-3:]), "your fill-ups"
    elif used_since > 0.3 and km_since > 5:
        kmpl, basis = km_since / used_since, "this tank so far"
    elif trip_kmpl:
        kmpl, basis = trip_kmpl, "this ride"
    else:
        kmpl, basis = GUESS_KMPL, "guess"
    out.update(left_l=round(level, 2), pct=round(100 * level / tank_l), range_km=round(level * kmpl), kmpl_for_range=round(kmpl, 1),
               basis=basis, reserve=level <= reserve_l, km_since_fill=round(km_since, 1), used_since_fill=round(used_since, 2),
               kmpl_since_fill=round(km_since / used_since, 1) if used_since > 0.3 and km_since > 2 else None,
               best_tank_kmpl=max(true_kmpl) if true_kmpl else None, history=[{"t": f["t"], "kmpl": f["kmpl"]} for f in fills if f.get("kmpl")][-10:],
               accuracy="about ±0.5 L" if calibrated else "rough until 2 full-tank fill-ups are logged")
    return out


# ------------------------------------------------------------------------------------------- trip meters
def trip_meters(st):
    """Trip A and Trip B in km (distance since each was last reset)."""
    km = st["total_km"]
    a, b = st.v.get("trip_a_base"), st.v.get("trip_b_base")
    return {"a": round(km - a, 1) if a is not None else round(km, 1), "b": round(km - b, 1) if b is not None else round(km, 1)}


def reset_trip(st, which):
    """Reset Trip A or B (which = 'a' or 'b') to zero by remembering the current total km."""
    st.set(**{f"trip_{which}_base": st["total_km"]})


# ------------------------------------------------------------------------------------------- mileage coach
class EcoCoach:
    """Self-learning mileage coach (see MILEAGE COACH in the module docstring). Learns km/L per gear x
    10 km/h speed band from steady riding and suggests shifts.
    """
    BAND = 10                       # km/h per speed band

    def __init__(self, bike_id):
        """Load what was learned before from data/eco-<bike>.json (a broken file is ignored and
        learning starts fresh).
        """
        self.file = os.path.join(paths.data(), f"eco-{bike_id}.json")
        self.lock = threading.Lock()
        self.boxes = {}             # "gear:band" -> {"km", "l", "rpm_s", "n"}
        self.total_km = 0.0
        try:
            with open(self.file, encoding="utf-8") as f:
                d = json.load(f)
            self.boxes, self.total_km = d.get("boxes", {}), d.get("total_km", 0.0)
        except FileNotFoundError:
            pass
        except Exception:
            log.exception("eco file unreadable, starting fresh")
        self._spd_hist, self._saved, self._dirty, self.now = [], 0, False, None

    def update(self, spd, rpm, gear, tps, lph, dt, now):
        """Called every block. Learns only from steady riding."""
        self._spd_hist.append((now, spd or 0))
        self._spd_hist = [x for x in self._spd_hist if now - x[0] <= 3]
        self.now = None
        if not dt or spd is None or rpm is None or gear is None or gear < 1:
            return
        g, band = int(gear), int(spd // self.BAND)
        self.now = {"gear": g, "band": band, "speed": spd, "rpm": rpm, "tps": tps}
        old = self._spd_hist[0]
        accel = (spd - old[1]) / max(0.5, now - old[0])          # km/h per s over the last ~3 s
        steady = spd >= 15 and abs(accel) < 1.5 and lph > 0.05 and (tps or 0) < 60
        if not steady:
            return
        with self.lock:
            b = self.boxes.setdefault(f"{g}:{band}", {"km": 0.0, "l": 0.0, "rpm_s": 0.0, "n": 0})
            b["km"] += spd * dt / 3600
            b["l"] += lph * dt / 3600
            b["rpm_s"] += rpm
            b["n"] += 1
            self.total_km += spd * dt / 3600
            self._dirty = True
        if now - self._saved > 30:
            self.save()

    def save(self):
        """Write the learned boxes to disk if anything changed (atomic .tmp write)."""
        with self.lock:
            if not self._dirty:
                return
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"boxes": self.boxes, "total_km": self.total_km}, f)
            os.replace(tmp, self.file)
            self._dirty, self._saved = False, time.time()

    def reset(self):
        """Forget everything learned (button in Settings)."""
        with self.lock:
            self.boxes, self.total_km, self._dirty = {}, 0.0, True
        self.save()

    def _view(self, key, b):
        """Turn one stored box ('gear:band') into a dict for the dashboard: gear, speed range, km,
        km/L, average rpm.
        """
        g, band = map(int, key.split(":"))
        return {"gear": g, "lo": band * self.BAND, "hi": band * self.BAND + self.BAND, "km": round(b["km"], 2),
                "kmpl": round(b["km"] / b["l"], 1) if b["l"] > 0 else None, "rpm": round(b["rpm_s"] / b["n"], -2) if b["n"] else None}

    def snapshot(self):
        """What the coach knows: all boxes, the best one, the box you are riding in now, a shift hint
        and the best km/L per gear.
        """
        with self.lock:
            boxes = [self._view(k, b) for k, b in self.boxes.items()]
        good = [x for x in boxes if x["km"] >= MIN_BOX_KM and x["kmpl"]]
        best = max(good, key=lambda x: x["kmpl"], default=None)
        per_gear = {}
        for x in good:
            if x["gear"] not in per_gear or x["kmpl"] > per_gear[x["gear"]]["kmpl"]:
                per_gear[x["gear"]] = x
        cur, hint, target = None, None, None
        if self.now:
            n = self.now
            here = next((x for x in good if x["gear"] == n["gear"] and x["lo"] <= n["speed"] < x["hi"]), None)
            same_speed = [x for x in good if x["lo"] <= n["speed"] < x["hi"]]
            better = max(same_speed, key=lambda x: x["kmpl"], default=None)
            cur = {"gear": n["gear"], "speed": round(n["speed"]), "rpm": round(n["rpm"], -1), "kmpl": here["kmpl"] if here else None}
            if better and here and better["gear"] != n["gear"] and better["kmpl"] > here["kmpl"] * 1.08:
                hint = {"kind": "up" if better["gear"] > n["gear"] else "down", "gear": better["gear"], "gain": round(better["kmpl"] - here["kmpl"], 1),
                        "source": "learned", "msg": f"Gear {better['gear']} gives about {better['kmpl']:.0f} km/L at this speed"}
            elif best and here and here is best:
                hint = {"kind": "best", "source": "learned", "msg": "You are in your best mileage zone"}
            else:
                hint = self._rule_hint(n)
            g_best = per_gear.get(n["gear"])
            if g_best:
                target = {"gear": n["gear"], "lo": g_best["lo"], "hi": g_best["hi"], "kmpl": g_best["kmpl"]}
        return {"learned_km": round(self.total_km, 1), "best": best, "per_gear": [per_gear[k] for k in sorted(per_gear)],
                "boxes": boxes, "now": cur, "hint": hint, "target": target, "min_box_km": MIN_BOX_KM, "band": self.BAND}

    # Starting rules, used until the coach has learned this gear and speed on your bike.
    # Single-cylinder 250: smooth and efficient roughly 3,000-5,000 rpm; below ~2,300 rpm under throttle it lugs.
    UP_RPM, LUG_RPM, TOP_GEAR = 5200, 2300, 6

    def _rule_hint(self, n):
        """Simple rule-of-thumb shift hint used before enough data is learned, e.g. 'shift up' when
        revving hard in a low gear with a light throttle.
        """
        g, rpm, tps, spd = n["gear"], n["rpm"] or 0, n.get("tps") or 0, n["speed"] or 0
        if spd < 8:
            return None
        if g < self.TOP_GEAR and rpm > self.UP_RPM and tps < 55:
            return {"kind": "up", "gear": g + 1, "gain": None, "source": "rule", "msg": f"Shift up to {g + 1} to save fuel"}
        if g > 1 and rpm < self.LUG_RPM and tps > 35:
            return {"kind": "down", "gear": g - 1, "gain": None, "source": "rule", "msg": f"Engine is labouring, shift down to {g - 1}"}
        if 3000 <= rpm <= 5000 and tps < 45:
            return {"kind": "ok", "source": "rule", "msg": "Good gear for mileage"}
        return None


# ------------------------------------------------------------------------------------------- braking timer
class BrakeTimer:
    """60-0 and 100-0: distance and time from passing the start speed (slowing down) to a stop."""
    STARTS = (60, 100)

    def __init__(self):
        """No runs in progress; last holds the most recent result per test ('60-0', '100-0')."""
        self.runs, self.last, self._prev = {}, {}, None

    def update(self, spd, dt, now):
        """Feed one speed reading (km/h) and the time since the last one.

        A run starts when speed drops through 60 or 100 km/h, adds distance until the bike stops,
        and is cancelled if you speed up again or the stop takes longer than 25 s (a coast, not a
        brake). Returns ('60-0', metres, seconds) when a run completes, else None.
        """
        if spd is None:
            return None
        done = None
        prev = self._prev
        self._prev = spd
        for s in self.STARTS:
            r = self.runs.get(s)
            if r is None:
                if prev is not None and prev >= s > spd:
                    self.runs[s] = {"t0": now, "m": 0.0, "min": spd}
                continue
            if spd > r["min"] + 3:                      # sped up again: not a stop
                del self.runs[s]
                continue
            r["m"] += spd / 3.6 * dt
            r["min"] = min(r["min"], spd)
            if spd < 1.5:
                del self.runs[s]
                secs = now - r["t0"]
                if secs < 25:                           # a stop, not a long coast
                    self.last[f"{s}-0"] = {"m": round(r["m"], 1), "s": round(secs, 2), "t": now}
                    done = (f"{s}-0", round(r["m"], 1), round(secs, 2))
        return done
