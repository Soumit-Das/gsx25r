"""
Engine temperature features: cooling-fan state and cold-start warm-up.

FAN  The Gixxer SF250's oil cooler has an electric fan. Its exact switch points aren't published;
     one owner reports it comes on above ~200 °F (93 °C). So:
       1. If the bike profile has a verified "fan" field (an ECU flag found in the Byte Lab) -> use it.
       2. Otherwise model it from engine temperature with hysteresis: ON at fan_on_c, OFF at fan_off_c.
       3. "Fan just turned ON/OFF" buttons record the real temperature when you hear it, and the
          thresholds move to the average of your observations. You can also type them in Settings.

COLD START  Engine starts with oil below cold_start_below_c (or after a long rest):
       phase "circulate"  idle until the oil has circulated (oil_circulate_s), don't ride off yet
       phase "warming"    ride gently, keep below rev_cold_rpm, until oil reaches warm_ready_c
       phase "ready"      engine warm, full revs OK
"""
import logging, time

log = logging.getLogger("thermal")


class Notices:
    """Short pop-up notices for the dashboard (auto-dismissed there after a few seconds)."""
    def __init__(self):
        """items: recent notices (newest last); seq gives each notice a unique id so the dashboard
        shows it once.
        """
        self.items, self.seq = [], 0

    def add(self, kind, title, msg="", icon=None):
        """Add a notice. kind: machine id (e.g. 'fan_on'); title/msg: text shown; icon: dashboard icon
        name. Only the last few are kept.
        """
        self.seq += 1
        self.items = (self.items + [{"id": self.seq, "t": time.time(), "kind": kind, "title": title, "msg": msg, "icon": icon}])[-20:]
        log.info("notice: %s %s", title, msg)

    def recent(self, secs=30):
        """Notices from the last secs seconds (the dashboard polls these)."""
        now = time.time()
        return [n for n in self.items if now - n["t"] < secs]


class Fan:
    """Tracks the oil-cooler fan: from an ECU flag if one is verified, otherwise modelled from engine
    temperature (see FAN in the module docstring).
    """
    def __init__(self, st, notices):
        """st: Settings (holds fan_on_c / fan_off_c and your observations). notices: where 'fan on/off'
        pop-ups go.
        """
        self.st, self.n = st, notices
        self.on, self.since, self.source = False, None, "temperature"

    def update(self, live, now):
        """Update the fan state from one reading and pop a notice when it switches. The model only runs
        while the engine is running.
        """
        rpm = live.get("rpm", {})
        running = rpm.get("plausible") and rpm.get("value", 0) > 300
        ecu = live.get("fan")
        eot = live.get("eot", {})
        if ecu and ecu.get("verified") and ecu.get("plausible"):
            state, self.source = bool(ecu["value"]), "ECU"
        elif eot.get("plausible"):
            self.source = "temperature"
            t = eot["value"]
            state = t >= self.st["fan_on_c"] if not self.on else t > self.st["fan_off_c"]
        else:
            state = False
        if not running and self.source == "temperature":
            state = False
        if state != self.on:
            self.on, self.since = state, now
            t = eot.get("value")
            if state:
                self.n.add("fan_on", "Cooling fan ON", f"Engine {t:.0f} °C" if t is not None else "", "fan")
            else:
                self.n.add("fan_off", "Cooling fan OFF", f"Engine {t:.0f} °C" if t is not None else "", "fan-off")

    def observe(self, state, eot):
        """Rider heard the fan switch. Move the threshold toward real observations."""
        key, obs = ("fan_on_c", "fan_on_obs") if state == "on" else ("fan_off_c", "fan_off_obs")
        lst = (self.st[obs] or [])[-9:] + [round(eot, 1)]
        avg = round(sum(lst) / len(lst), 1)
        upd = {obs: lst, key: avg}
        if state == "on" and avg <= self.st["fan_off_c"]:
            upd["fan_off_c"] = round(avg - 5, 1)
        if state == "off" and avg >= self.st["fan_on_c"]:
            upd["fan_on_c"] = round(avg + 5, 1)
        self.st.set(**upd)
        return upd

    def snapshot(self, now):
        """Fan state for the dashboard: on/off, for how long, where the state comes from and the
        thresholds in use.
        """
        return {"on": self.on, "since": self.since, "for_s": round(now - self.since) if self.since else None,
                "source": self.source, "on_c": self.st["fan_on_c"], "off_c": self.st["fan_off_c"],
                "observed_on": self.st["fan_on_obs"], "observed_off": self.st["fan_off_obs"]}


class ColdStart:
    """Cold-start warm-up guide: circulate -> warming -> ready (see COLD START in the module
    docstring).
    """
    def __init__(self, st, notices):
        """st: Settings (thresholds). notices: where warm-up pop-ups go. Also tracks how long the
        engine was off (rest days).
        """
        self.st, self.n = st, notices
        self.running, self.start_t, self.start_eot, self.phase = False, None, None, None
        self.rest_days, self.off_since = None, None
        self.warned_rev = 0

    def update(self, live, now):
        """Follow the warm-up from one reading: detect engine start, move through the phases and warn
        if revved too high while cold.
        """
        g = lambda k: live[k]["value"] if k in live and live[k].get("plausible") else None
        rpm, eot = g("rpm") or 0, g("eot")
        running = rpm > 300
        if running and not self.running:                      # engine just started
            self.running, self.start_t, self.off_since = True, now, None
            last = self.st["last_engine_off_t"]
            self.rest_days = round((now - last) / 86400, 1) if last else None
            self.start_eot = eot
            long_rest = self.rest_days is not None and self.rest_days >= self.st["long_rest_days"]
            if eot is not None and (eot < self.st["cold_start_below_c"] or long_rest):
                self.phase = "circulate"
                rest = f" after {self.rest_days:.0f} day(s) parked" if self.rest_days and self.rest_days >= 1 else ""
                self.n.add("cold", "Cold start" + rest, f"Engine {eot:.0f} °C. Let it idle {self.st['oil_circulate_s']} s for oil to circulate.", "snow")
            else:
                self.phase = "ready" if eot is not None and eot >= self.st["warm_ready_c"] else "warming"
        if not running and self.running:                      # engine stopped
            self.off_since = self.off_since or now
            if now - self.off_since > 10:
                self.running = False
                self.st.set(last_engine_off_t=now)
                self.phase = None
            return
        if running:
            self.off_since = None
        if not self.running or eot is None:
            return
        idle_s = now - self.start_t
        if self.phase == "circulate" and idle_s >= self.st["oil_circulate_s"]:
            self.phase = "warming"
            self.n.add("warming", "OK to ride gently", f"Keep below {self.st['rev_cold_rpm']} rpm until {self.st['warm_ready_c']:.0f} °C.", "snow")
        if self.phase == "warming" and eot >= self.st["warm_ready_c"]:
            self.phase = "ready"
            self.n.add("warm", "Engine warm", f"{eot:.0f} °C: full revs OK. Ride safe!", "sun")
        if self.phase in ("circulate", "warming") and rpm > self.st["rev_cold_rpm"] and now - self.warned_rev > 15:
            self.warned_rev = now
            self.n.add("rev_cold", "Easy on the revs", f"Engine only {eot:.0f} °C", "snow")

    def snapshot(self, live, now):
        """Warm-up status for the dashboard: phase, progress 0-1 (time to circulate + temperature rise)
        and the advice text.
        """
        eot = live.get("eot", {}).get("value") if live.get("eot", {}).get("plausible") else None
        prog = None
        if self.phase in ("circulate", "warming") and eot is not None:
            t_part = min(1.0, (now - self.start_t) / max(1, self.st["oil_circulate_s"]))
            lo = self.start_eot if self.start_eot is not None else eot
            span = max(5.0, self.st["warm_ready_c"] - lo)
            temp_part = max(0.0, min(1.0, (eot - lo) / span))
            prog = 0.25 * t_part + 0.75 * temp_part if self.phase == "warming" else 0.25 * t_part
        elif self.phase == "ready":
            prog = 1.0
        return {"phase": self.phase, "progress": round(prog, 3) if prog is not None else None, "eot": eot,
                "since_start_s": round(now - self.start_t) if self.running and self.start_t else None,
                "circulate_left_s": max(0, round(self.st["oil_circulate_s"] - (now - self.start_t))) if self.phase == "circulate" else 0,
                "ready_c": self.st["warm_ready_c"], "rev_limit": self.st["rev_cold_rpm"], "rest_days": self.rest_days,
                "was_cold_start": self.start_eot is not None and self.start_eot < self.st["cold_start_below_c"]}
