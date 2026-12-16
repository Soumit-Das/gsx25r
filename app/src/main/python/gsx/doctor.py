"""
Connection Doctor: tests the chain  laptop -> COM port -> ELM327 -> cable -> K-line -> Suzuki ECU
one link at a time, records every byte, and explains in plain words WHY a step failed and what to try.

Every run is saved to logs/doctor/doctor-<time>.txt (readable) and .json (for the dashboard / for me).
Read-only: it only sends adapter (AT) commands and the read services allowed in sds.py.
"""
import json, logging, os, re, time

import logsetup
import paths
from sds import SdsError, SdsSession, hexbytes, split_frames
from transport import ElmLink, LinkError

log = logging.getLogger("doctor")

# ----------------------------------------------------------------------------- explanations
EXPLAIN = {
    "port_open": {
        "title": "Windows could not open the COM port",
        "meaning": "The app never reached the adapter. Nothing was sent to the bike.",
        "fixes": ["Use the OUTGOING port: Settings > Bluetooth > More Bluetooth settings > COM Ports.",
                  "Close Torque, other OBD apps, PuTTY or Arduino IDE. Only one program can hold a COM port.",
                  "Is the adapter plugged in with its LED on? Bluetooth adapters are powered by the bike (OBD pin 16).",
                  "Remove the device in Bluetooth settings and pair again (PIN 1234 or 0000)."]},
    "adapter_silent": {
        "title": "Port opened, but the adapter never answered",
        "meaning": "Windows opened the port but no ELM327 replied, so the problem is between laptop and adapter, not the bike.",
        "fixes": ["You may have opened the INCOMING COM port. Use the Outgoing one.",
                  "Adapter LED off = no power: the cable may not bring bike 12 V to OBD pin 16 or ground to pins 4/5. Turn the ignition ON.",
                  "Unpair, re-pair, and retry. Some clones need a few seconds after power-up."]},
    "missing_features": {
        "title": "Your adapter rejects commands that Suzuki K-line needs",
        "meaning": "The adapter answered '?' to commands every genuine ELM327 v1.4b+ supports. That is clone firmware: it was built for CAN cars only. Software can't fix this.",
        "fixes": ["Plan B (cheap): a KKL / FTDI 'VAG-COM 409.1' USB K-line cable. The app talks to the bike directly through it.",
                  "Or an adapter with a real K-line chip (OBDLink, vLinker, or ELM327 sold as 'PIC18F25K80 + K-line tested')."]},
    "bus_init_error": {
        "title": "The adapter sent the wake-up pulse, but the ECU never answered",
        "meaning": "The laptop-to-adapter link is fine. The adapter pulsed the K-line (fast init) and heard no reply from the engine ECU at address 0x12.",
        "fixes": ["Ignition ON and kill switch on RUN. The ECU is asleep otherwise. Check side-stand/neutral too.",
                  "Cable pinout: the bike's K-line must reach OBD pin 7, 12 V pin 16, ground pins 4 and 5. Check against the seller's diagram with a multimeter (continuity mode).",
                  "Cheap 'v2.1/v2.2' clones are often CAN-only inside, with no working K-line transceiver. If wiring checks out, this is the likely cause; plan B is a KKL USB cable.",
                  "See 'Alternative wake-up methods' below: if one of those worked, the app can use it."]},
    "bus_error": {
        "title": "BUS ERROR: the K-line looks stuck",
        "meaning": "The adapter found the K-line held at ground or at 12 V. That usually means a wiring fault, not software.",
        "fixes": ["Stop and check the cable: OBD pin 7 may be wired to ground or 12 V instead of the K-line.",
                  "Look for a damaged pin or water in the 6-pin coupler."]},
    "fb_error": {
        "title": "FB ERROR: the adapter reads back something different from what it sent",
        "meaning": "On the K-line the adapter hears its own transmission. A mismatch means the line is overloaded, shorted or wrongly wired.",
        "fixes": ["Check the cable pinout (K-line to pin 7).", "Make sure no other tester is connected to the bike."]},
    "data_error": {
        "title": "Replies arrived corrupted",
        "meaning": "The ECU is talking, but the bytes failed checksum or framing checks.",
        "fixes": ["Loose connector: reseat the 6-pin coupler and the OBD plug. Wiggle-test while watching the log.",
                  "Engine off with ignition ON gives a cleaner signal than a running engine.", "Retry. Occasional errors are normal, constant ones are not."]},
    "no_data": {
        "title": "Request sent, no reply in time",
        "meaning": "The adapter transmitted, but nothing came back before its timeout.",
        "fixes": ["If this happens after a successful init, the session may have dropped (keep-alive). The app re-inits automatically.",
                  "If it happens on every request, treat it like 'ECU never answered' above."]},
    "unable": {
        "title": "UNABLE TO CONNECT",
        "meaning": "The adapter tried and failed to find any working protocol on the selected pins.",
        "fixes": ["Same as 'ECU never answered': ignition, cable pinout, K-line support in the adapter."]},
    "ecu_refused": {
        "title": "The ECU answered, but refused this request",
        "meaning": "Communication works. This particular read just isn't supported by the Gixxer's ECU.",
        "fixes": ["Nothing to fix. The app skips unsupported reads."]},
    "bad_frames": {
        "title": "Got bytes, but not a valid Suzuki reply",
        "meaning": "Something answered, but not in the expected 'F1 12' KWP2000 format.",
        "fixes": ["Check that headers are on (ATH1) and spaces on (ATS1).", "Send me the doctor report so I can see the raw bytes."]},
    "low_voltage": {
        "title": "Low voltage at the OBD port",
        "meaning": "The adapter measures bike voltage on OBD pin 16. Below about 11.5 V usually means ignition OFF or a weak battery.",
        "fixes": ["Turn the ignition ON.", "If it's ON and still low, charge or test the battery."]},
    "lib_error": {
        "title": "The app itself hit an error",
        "meaning": "A bug or unexpected reply inside the app. The full traceback is in logs/app.log.",
        "fixes": ["Send me logs/app.log and the doctor report."]},
}

PATTERNS = [
    (r"BUS INIT: ?\.*ERROR|BUS INIT:.*ERR", "bus_init_error"),
    (r"\bBUS ERROR\b", "bus_error"),
    (r"\bFB ERROR\b", "fb_error"),
    (r"DATA ERROR|<RX ERROR|RX ERROR|BUFFER FULL", "data_error"),
    (r"UNABLE TO CONNECT", "unable"),
    (r"\bNO DATA\b", "no_data"),
    (r"cannot open|could not open|PermissionError|FileNotFoundError|Access is denied|Connection refused", "port_open"),
    (r"refused|not supported|out of range", "ecu_refused"),       # after port_open: "Connection refused" is the adapter, not the ECU
    (r"no prompt from adapter", "adapter_silent"),
]


def classify(text):
    """Match an error message or adapter reply against PATTERNS and return the EXPLAIN key that
    describes it (e.g. 'no_data', 'bus_init').
    """
    t = text or ""
    for rx, key in PATTERNS:
        if re.search(rx, t, re.I):
            return key
    return None


def explain_failure(err, recent_rx=()):
    """Best explanation for a connection failure from the error text plus the latest adapter replies."""
    key = classify(err) or classify(" ".join(recent_rx)) or "lib_error"
    e = dict(EXPLAIN[key])
    e.update(key=key, error=err, evidence=list(recent_rx)[-6:])
    return e


# ----------------------------------------------------------------------------- the doctor
class Step:
    """One line of the Doctor report: number, name, status (running/pass/warn/fail/info/skip), detail,
    plain-English explanation, raw traffic and time taken.
    """
    def __init__(self, n, name):
        """n: step number shown to the user. name: what this step tests."""
        self.n, self.name = n, name
        self.status, self.detail, self.explain, self.traffic, self.ms, self.data = "skip", "", None, [], 0, {}

    def to_dict(self):
        """JSON-ready form for the dashboard and the saved report."""
        return {"n": self.n, "name": self.name, "status": self.status, "detail": self.detail,
                "explain": self.explain, "traffic": self.traffic, "ms": self.ms, "data": self.data}


class Doctor:
    """Runs the connection checks in order and stops at the first link in the chain that fails, with an
    explanation of why.

    REQUIRED are the AT commands a K-line ELM327 must support for Suzuki SDS; OPTIONAL ones are nice
    to have (clone adapters often lack some).
    """
    REQUIRED = ["ATSP5", "ATSH8012F1", "ATWM8112F13E"]
    OPTIONAL = ["ATE0", "ATL0", "ATS1", "ATH1", "ATAT1", "ATIB10", "ATKW0", "ATIIA12", "ATST64", "ATBD", "ATDP"]

    def __init__(self, port, bike, progress=lambda rep: None):
        """port: adapter address. bike: bike profile. progress(report): called after each step so the
        UI updates live.
        """
        self.port, self.bike, self.progress = port, bike, progress
        self.steps, self.cur, self.link = [], None, None
        self.started, self.verdict, self.summary = time.time(), "running", ""
        self.working_init = None

    # traffic for the current step
    def _traffic(self, tx, rx, ms):
        """Log every byte to the traffic log and attach it to the step currently running."""
        logsetup.traffic(tx, rx, ms, tag="DOC ")
        if self.cur:
            self.cur.traffic.append({"tx": tx, "rx": rx, "ms": ms})

    def step(self, name, fn):
        """Run one check fn(step), time it and turn any exception into a 'fail' with an explanation.
        Returns True if the step passed (or only warned).
        """
        s = Step(len(self.steps) + 1, name)
        self.steps.append(s)
        self.cur = s
        s.status = "running"
        self.progress(self.report())
        t0 = time.time()
        try:
            fn(s)
            if s.status == "running":
                s.status = "pass"
        except LinkError as e:
            s.status, s.detail = "fail", str(e)
            s.explain = s.explain or explain_failure(str(e))
        except SdsError as e:
            s.status, s.detail = "fail", str(e)
            s.explain = s.explain or explain_failure(str(e), [l for t in s.traffic for l in t["rx"]])
        except Exception as e:
            log.exception("doctor step %r crashed", name)
            s.status, s.detail = "fail", f"{type(e).__name__}: {e}"
            s.explain = explain_failure(s.detail)
            s.explain["key"] = "lib_error"
        s.ms = round((time.time() - t0) * 1000)
        log.info("doctor step %d %s: %s %s", s.n, name, s.status.upper(), s.detail)
        self.progress(self.report())
        return s.status == "pass" or s.status == "warn"

    def cmd(self, c, timeout=3.0):
        """Send one command to the adapter and return the reply as one string."""
        return " ".join(self.link.cmd(c, timeout))

    # ------------------------------------------------------------------ steps
    def run(self):
        """Run all steps, then always close the adapter (protocol reset ATPC) and save the report.
        Returns the report dict.
        """
        log.info("Connection Doctor started on %s", self.port)
        try:
            self._run()
        finally:
            if self.link:
                try:
                    self.link.cmd("ATPC", 2)
                except Exception:
                    pass
                self.link.close()
            self.save()
        return self.report()

    def _run(self):
        """The step order: open port -> adapter answers -> battery voltage -> adapter features -> wake
        the ECU (fast init, then alternatives) -> ECU id -> live data -> fault codes -> standard
        OBD-II check -> verdict.
        """
        if not self.step("Open the COM port", self.s_open):
            return self.finish("CANNOT REACH ADAPTER", self.steps[-1].explain)
        if not self.step("Adapter answers (ATZ / ATI)", self.s_adapter):
            return self.finish("CANNOT REACH ADAPTER", self.steps[-1].explain)
        self.step("Voltage at OBD pin 16 (ATRV)", self.s_voltage)
        feat_ok = self.step("Adapter supports the commands Suzuki K-line needs", self.s_features)
        woke = self.step("Wake up the ECU: fast init (ATFI)", self.s_fastinit)
        started = self.step("Start communication with ECU 0x12 (81)", self.s_startcomm)
        if not started:
            started = self.step("Alternative wake-up methods", self.s_alternatives)
        if not started:
            key = "missing_features" if not feat_ok else None
            first_fail = next((s for s in self.steps if s.status == "fail"), None)
            exp = EXPLAIN["missing_features"] | {"key": "missing_features"} if key else (first_fail.explain if first_fail else None)
            self.step("Standard OBD-II check (information only)", self.s_obd)
            if not feat_ok:
                return self.finish("ADAPTER CAN'T DO SUZUKI K-LINE", exp)
            keys = {(st.explain or {}).get("key") for st in self.steps}
            if keys & {"bus_error", "fb_error"}:
                return self.finish("WIRING PROBLEM ON THE K-LINE", next(st.explain for st in self.steps if (st.explain or {}).get("key") in ("bus_error", "fb_error")))
            if "low_voltage" in keys:
                return self.finish("IGNITION OFF? BIKE NOT ANSWERING", EXPLAIN["low_voltage"] | {"key": "low_voltage", "fixes": EXPLAIN["low_voltage"]["fixes"] + EXPLAIN["bus_init_error"]["fixes"]})
            return self.finish("ADAPTER OK, BIKE NOT ANSWERING", exp)
        self.step("Read ECU identity (1A 91)", self.s_ecuid)
        live = self.step("Read live data 10 times (21 08)", self.s_live)
        self.step("Read trouble codes (18)", self.s_dtcs)
        self.step("Standard OBD-II check (information only)", self.s_obd)
        if live:
            return self.finish("WORKING", None)
        return self.finish("CONNECTS, BUT LIVE DATA FAILS", next((s.explain for s in self.steps if s.status == "fail"), None))

    def s_open(self, s):
        """Step: open the COM port / socket."""
        self.link = ElmLink(self.port, on_traffic=self._traffic)
        s.detail = f"{self.port} opened"

    def s_adapter(self, s):
        """Step: reset the adapter (ATZ) and read its id (ATI / AT@1); warns about the fake 'v1.5'
        clones.
        """
        r = self.cmd("ATZ", 5)
        if not r.strip():
            raise LinkError("no prompt from adapter (empty reply to ATZ)")
        self.cmd("ATE0")
        ati, at1 = self.cmd("ATI"), self.cmd("AT@1")
        s.data = {"ati": ati, "at@1": at1}
        s.detail = f"{ati}  ({at1})"
        if "1.5" in ati:
            s.status = "warn"
            s.detail += ". 'v1.5' was never released by ELM Electronics: this is a clone. Some clones do K-line, many don't."
        elif "2.1" in ati or "2.2" in ati or "2.3" in ati:
            s.detail += ". The version string alone can't tell a clone from the real chip; the feature test below can."

    def s_voltage(self, s):
        """Step: read the battery voltage at the OBD plug (ATRV). Low voltage = ignition off or weak
        battery.
        """
        r = self.cmd("ATRV")
        m = re.search(r"(\d+(?:\.\d+)?)\s*V", r)
        v = float(m.group(1)) if m else None
        s.data = {"volts": v}
        if v is None:
            s.status, s.detail = "warn", f"adapter did not report voltage ({r!r})"
        elif v < 11.5:
            s.status, s.detail, s.explain = "warn", f"{v} V", EXPLAIN["low_voltage"] | {"key": "low_voltage"}
        elif v < 13.2:
            s.detail = f"{v} V: ignition ON, engine off. Good for testing."
        elif v <= 15.0:
            s.detail = f"{v} V: engine running, charging system working."
        else:
            s.status, s.detail = "warn", f"{v} V: higher than normal. Possible regulator/rectifier fault."

    def s_features(self, s):
        """Step: try each REQUIRED and OPTIONAL AT command and list which ones the adapter rejects
        ('?').
        """
        res = {}
        for c in self.REQUIRED + self.OPTIONAL:
            res[c] = self.cmd(c)
        bad_req = [c for c in self.REQUIRED if "?" in res[c]]
        bad_opt = [c for c in self.OPTIONAL if "?" in res[c]]
        s.data = {"replies": res, "rejected_required": bad_req, "rejected_optional": bad_opt}
        if bad_req:
            s.status = "fail"
            s.detail = "rejected: " + ", ".join(bad_req)
            s.explain = EXPLAIN["missing_features"] | {"key": "missing_features", "evidence": [f"{c} -> {res[c]}" for c in bad_req]}
        elif bad_opt:
            s.status, s.detail = "warn", "all required commands OK; not supported (minor): " + ", ".join(bad_opt)
        else:
            s.detail = "all required and optional commands accepted"

    def _setup_kwp(self, proto="5", header="8012F1"):
        """Put the adapter into KWP2000 mode for the Suzuki ECU: protocol 5 (fast init, 10400 baud),
        header and wake-up message.
        """
        for c in ("ATPC", "ATE0", "ATL0", "ATS1", "ATH1", f"ATSP{proto}", "ATIB10", f"ATSH{header}", "ATWM8112F13E", "ATST96"):
            self.cmd(c)

    def _buffer_dump(self, s):
        """Read the adapter's raw receive buffer (ATBD) after a failed init, to see whether the ECU
        said anything at all.
        """
        r = self.cmd("ATBD")
        b = hexbytes([r])
        s.data["buffer_dump"] = r
        if not b or "?" in r:
            return "adapter has no buffer dump (ATBD)"
        n, rest = b[0], b[1:]
        heard = rest[:n] if 0 < n <= len(rest) else []
        s.data["buffer_bytes"] = " ".join(f"{x:02X}" for x in heard)
        return (f"adapter's receive buffer held {n} byte(s): {s.data['buffer_bytes']}" if heard
                else "adapter's receive buffer is EMPTY: nothing at all came back on the K-line")

    def s_fastinit(self, s):
        """Step: send the K-line fast-init wake-up (ATFI) and record the reply."""
        self._setup_kwp()
        r = self.cmd("ATFI", 10)
        s.data = {"reply": r}
        if "?" in r:
            s.status, s.detail = "warn", "adapter doesn't know ATFI; it will try the init itself on the first request (next step)"
            return
        if "OK" in r.upper() and "ERROR" not in r.upper():
            s.detail = r
            return
        s.status, s.detail = "fail", r or "(no reply)"
        s.explain = explain_failure(r)
        s.explain["evidence"] = [r, self._buffer_dump(s)]

    def _try_start(self, s, timeout=10):
        """Send StartCommunication (0x81) and return the ECU's key bytes as hex. Raises SdsError if it
        does not answer.
        """
        sess = SdsSession(self.link, ecu=0x12, tester=0xF1)
        try:
            d = sess.request([0x81], timeout=timeout, retries=1)
        except SdsError as e:
            raise SdsError(str(e))
        if d[:1] != b"\xC1":
            raise SdsError(f"unexpected reply to StartCommunication: {d.hex(' ')}")
        return d[1:3].hex(" ").upper()

    def s_startcomm(self, s):
        """Step: ask the ECU to start a diagnostic session with the default settings."""
        try:
            kb = self._try_start(s)
            s.detail = f"ECU answered. Key bytes {kb}"
            s.data = {"keybytes": kb}
            self.working_init = {"protocol": "5", "header": "8012F1", "fast_init": True}
        except SdsError as e:
            s.status, s.detail = "fail", str(e)
            rx = [l for t in s.traffic for l in t["rx"]]
            s.explain = explain_failure(str(e), rx)
            s.data = {}
            s.explain["evidence"] = rx[-4:] + [self._buffer_dump(s)]

    def s_alternatives(self, s):
        """Step: if the default wake-up failed, try other known header / init combinations and remember
        the first that works (working_init).
        """
        variants = [
            ("Ignore key bytes (ATKW0), fast init", "5", "8012F1", ["ATKW0"], True),
            ("Header 81 12 F1, fast init", "5", "8112F1", [], True),
            ("Longer timeouts (ATAT0, ATST FF), fast init", "5", "8012F1", ["ATAT0", "ATSTFF"], True),
            ("Slow 5-baud init, KWP (ATSP4, ATIIA12)", "4", "8012F1", ["ATIIA12", "ATKW0"], False),
            ("Slow 5-baud init, ISO 9141 (ATSP3, ATIIA12)", "3", "8012F1", ["ATIIA12", "ATKW0"], False),
        ]
        tried = []
        for label, proto, hdr, extra, fast in variants:
            try:
                self._setup_kwp(proto, hdr)
                for c in extra:
                    self.cmd(c)
                if fast:
                    fi = self.cmd("ATFI", 10)
                    if "ERROR" in fi.upper():
                        tried.append({"method": label, "result": f"fail: {fi}"})
                        continue
                kb = self._try_start(s, timeout=12)
                tried.append({"method": label, "result": f"WORKED, key bytes {kb}"})
                self.working_init = {"protocol": proto, "header": hdr, "extra": extra, "fast_init": fast, "label": label}
                s.data = {"tried": tried, "working": self.working_init}
                s.detail = f"'{label}' worked. The app can use this method."
                return
            except (SdsError, LinkError) as e:
                tried.append({"method": label, "result": f"fail: {e}"})
        s.data = {"tried": tried}
        s.status, s.detail = "fail", f"none of {len(variants)} methods got an answer from the ECU"
        s.explain = EXPLAIN["bus_init_error"] | {"key": "bus_init_error", "evidence": [f"{t['method']}: {t['result']}" for t in tried]}

    def s_ecuid(self, s):
        """Step: read the ECU part number and calibration id."""
        sess = SdsSession(self.link)
        ids = sess.ecu_id()
        s.data = ids
        if ids.get("part_number"):
            s.detail = f"ECU part number {ids['part_number']}"
        else:
            s.status, s.detail = "warn", "ECU doesn't report its part number (not a problem)"

    def s_live(self, s):
        """Step: read the live data block 10 times and report success rate, block length and reads per
        second.
        """
        sess = SdsSession(self.link)
        ok, fails, lens, times, blocks = 0, [], set(), [], []
        for _ in range(10):
            t = time.time()
            try:
                b = sess.read_block(0x08)
                ok += 1
                lens.add(len(b))
                blocks.append(b)
                times.append((time.time() - t) * 1000)
            except SdsError as e:
                fails.append(str(e))
        changing = sorted({i for i in range(min(lens) if lens else 0) if len({blk[i] for blk in blocks}) > 1})
        s.data = {"ok": ok, "failed": len(fails), "lengths": sorted(lens), "avg_ms": round(sum(times) / len(times)) if times else None,
                  "changing_bytes": changing, "errors": fails[:3],
                  "sample": " ".join(f"{x:02X}" for x in blocks[-1]) if blocks else ""}
        s.detail = (f"{ok}/10 reads OK, {sorted(lens)} data bytes, ~{s.data['avg_ms']} ms each"
                    f" (~{1000 / s.data['avg_ms']:.0f} reads/s), {len(changing)} byte(s) changing" if ok else "no successful reads")
        if ok == 0:
            s.status = "fail"
            s.explain = explain_failure(fails[0] if fails else "no data")
        elif ok < 8:
            s.status = "warn"
            s.explain = EXPLAIN["data_error"] | {"key": "data_error", "evidence": fails[:3]}

    def s_dtcs(self, s):
        """Step: list stored fault codes (read only, nothing is cleared)."""
        codes = SdsSession(self.link).read_dtcs()
        s.data = {"codes": codes}
        s.detail = f"{len(codes)} stored code(s): " + ", ".join(c["code"] for c in codes) if codes else "no stored trouble codes"

    def s_obd(self, s):
        """Step (information only): check whether the bike also answers standard OBD-II. A BS4 bike
        normally doesn't, which is not a problem.
        """
        self.cmd("ATPC")
        self.cmd("ATSP0")
        r = self.cmd("0100", 15)
        s.data = {"reply": r}
        if re.search(r"41 ?00", r):
            s.detail = "the bike ALSO answers standard OBD-II (unusual for BS4)"
        else:
            s.status = "info"
            s.detail = f"no standard OBD-II ({r.strip() or 'no reply'}). Expected on a BS4 bike, not a problem."
        self.cmd("ATPC")

    # ------------------------------------------------------------------ verdict
    def finish(self, verdict, explain):
        """Set the final verdict (e.g. 'WORKING', 'CANNOT REACH ADAPTER') with a summary line and
        explanation.
        """
        self.verdict = verdict
        self.summary = {
            "WORKING": "Everything works: adapter, cable and ECU are talking. Use start.bat.",
            "CANNOT REACH ADAPTER": "The laptop can't talk to the adapter. The bike isn't involved yet.",
            "ADAPTER CAN'T DO SUZUKI K-LINE": "The adapter answers the laptop but rejects K-line commands. Clone limitation; see fixes.",
            "ADAPTER OK, BIKE NOT ANSWERING": "Laptop and adapter are fine. The ECU did not answer on the K-line: ignition, cable pinout, or no K-line in the adapter.",
            "CONNECTS, BUT LIVE DATA FAILS": "The ECU answers but live reads fail. See the failed step.",
            "WIRING PROBLEM ON THE K-LINE": "The adapter reports the K-line as shorted or stuck. Check the cable before anything else.",
            "IGNITION OFF? BIKE NOT ANSWERING": "Voltage at the port is low and the ECU didn't answer. Most likely the ignition is OFF.",
        }[verdict]
        self.verdict_explain = explain
        log.info("Connection Doctor verdict: %s", verdict)

    def report(self):
        """The whole run as a dict: verdict, summary, the init that worked and every step."""
        return {"port": self.port, "started": self.started, "verdict": self.verdict, "summary": self.summary,
                "explain": getattr(self, "verdict_explain", None), "working_init": self.working_init,
                "steps": [s.to_dict() for s in self.steps], "finished": self.verdict != "running"}

    def save(self):
        """Write the report to logs/doctor/doctor-<time>.json and .txt; returns that path without the
        extension.
        """
        rep = self.report()
        base = os.path.join(paths.logs("doctor"), time.strftime("doctor-%Y%m%d-%H%M%S", time.localtime(self.started)))
        with open(base + ".json", "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=1)
        with open(base + ".txt", "w", encoding="utf-8") as f:
            f.write(to_text(rep))
        rep["file"] = base + ".txt"
        log.info("doctor report saved to %s.txt", base)
        return base


def to_text(rep):
    """Format a report as plain text for the .txt file / sharing over WhatsApp."""
    L = [f"GSX25R-diag Connection Doctor   {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(rep['started']))}",
         f"Port: {rep['port']}", f"VERDICT: {rep['verdict']}", rep["summary"] or "", ""]
    for s in rep["steps"]:
        L.append(f"[{s['status'].upper():4}] {s['n']}. {s['name']}  ({s['ms']} ms)")
        if s["detail"]:
            L.append(f"       {s['detail']}")
        e = s.get("explain")
        if e and s["status"] in ("fail", "warn"):
            L.append(f"       WHY: {e['title']}. {e['meaning']}")
            for fx in e.get("fixes", []):
                L.append(f"         - {fx}")
            for ev in e.get("evidence", []) or []:
                L.append(f"       evidence: {ev}")
        for t in s["traffic"]:
            L.append(f"         > {t['tx']:<16} < {' | '.join(t['rx']) or '(nothing)'}   [{t['ms']} ms]")
        L.append("")
    return "\n".join(L)
