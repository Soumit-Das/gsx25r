"""
Suzuki SDS over K-line (KWP2000 / ISO 14230, 10400 baud) through an ELM327.

  tester 0xF1  ->  engine ECU 0x12
  81        StartCommunication          -> C1 EA 8F
  21 08     ReadDataByLocalIdentifier   -> 61 08 + ~50 bytes of live sensor data
  1A 91     ReadEcuIdentification       -> 5A 91 + ASCII part number (e.g. 32920-17G2)
  18 00 FF 00  ReadDTCByStatus          -> 58 N + N x (DTC hi, DTC lo, status)

Reference frames (real SV650, from github.com/synfinatic/sv650sds, GPL-3.0, used as test data only):
  -> 81 12 F1 81 05            <- 80 F1 12 03 C1 EA 8F C0
  -> 80 12 F1 02 21 08 AE      <- 80 F1 12 34 61 08 <50 data bytes> CS

READ-ONLY: send() refuses every service except the ones in ALLOWED.
Never: 14 (clear codes), 10 (session), 27 (security), 2E/3B (write), 30/31 (I/O, routines), 34-37 (flash).
"""
import time

ALLOWED = {0x81, 0x3E, 0x1A, 0x21, 0x18, 0x82}   # 82 = StopCommunication (polite goodbye)
NRC = {0x10: "general reject", 0x11: "service not supported", 0x12: "sub-function not supported",
       0x21: "busy, repeat request", 0x22: "conditions not correct", 0x31: "request out of range",
       0x33: "security access denied", 0x78: "response pending"}
ELM_ERRORS = ("NO DATA", "ERROR", "UNABLE", "STOPPED", "?", "BUS BUSY", "FB ERROR", "DATA ERROR", "<RX ERROR")


class SdsError(RuntimeError):
    """The ECU refused a request, replied with something unexpected, or a frame failed its checksum.
    """
    pass


def hexbytes(lines):
    """All hex byte tokens in the reply lines, ignoring words like 'BUS INIT: ...OK'."""
    out = []
    for line in lines:
        compact = line.replace(" ", "")
        if not compact or any(ch not in "0123456789abcdefABCDEF" for ch in compact) or len(compact) % 2:
            continue
        out += [int(compact[i:i + 2], 16) for i in range(0, len(compact), 2)]
    return out


def split_frames(b):
    """Split a byte stream of KWP frames (headers on) into (target, source, data, checksum_ok)."""
    frames, i = [], 0
    while i < len(b):
        fmt = b[i]
        if not fmt & 0x80 or i + 3 > len(b):          # not an addressed KWP header: stop
            break
        tgt, src = b[i + 1], b[i + 2]
        n, j = fmt & 0x3F, i + 3
        if n == 0:                                     # length in an extra byte
            if j >= len(b):
                break
            n, j = b[j], j + 1
        data = b[j:j + n]
        cs_idx = j + n
        ok = cs_idx < len(b) and (sum(b[i:cs_idx]) & 0xFF) == b[cs_idx]
        if len(data) < n:
            break
        frames.append((tgt, src, bytes(data), ok))
        i = cs_idx + 1
    return frames


class SdsSession:
    """One diagnostic session with the engine ECU over K-line, through an ElmLink.

    READ-ONLY BY DESIGN: request() refuses any service id that is not in ALLOWED, so the app can
    never clear codes, change settings or write to the ECU.
    """
    def __init__(self, link, ecu=0x12, tester=0xF1, log=lambda m: None):
        """link: an open ElmLink. ecu/tester: K-line addresses (0x12 = engine ECU, 0xF1 = diagnostic
        tester). log: callback for progress messages.
        """
        self.link, self.ecu, self.tester, self.log = link, ecu, tester, log
        self.adapter = {}
        self.ready = False

    # ---------- setup ----------
    def at(self, c, timeout=3.0):
        """Send one ELM327 'AT' setup command and return its reply as a single string."""
        r = " ".join(self.link.cmd(c, timeout))
        return r

    def init(self, method=None):
        """method: None = default (fast init, ATSP5, header 80 12 F1), or what the Connection Doctor found to work."""
        m = {"protocol": "5", "header": f"80{self.ecu:02X}{self.tester:02X}", "extra": [], "fast_init": True} | (method or {})
        self.ready = False
        self.at("ATZ", 4)
        for c in ("ATE0", "ATL0", "ATS1", "ATH1", "ATAT1"):
            self.at(c)
        self.adapter["version"] = self.at("ATI")
        self.adapter["voltage"] = self.at("ATRV")
        self.at(f"ATSP{m['protocol']}")                          # 5 = ISO 14230-4 KWP, fast init
        self.at("ATIB10")                                        # 10400 baud
        self.at(f"ATSH{m['header']}")                            # ELM fills in the length
        self.at(f"ATWM81{self.ecu:02X}{self.tester:02X}3E")      # keep-alive = TesterPresent to the ECU
        for c in m.get("extra", []):
            self.at(c)
        if m.get("fast_init", True):
            fi = self.at("ATFI", 8)
            self.adapter["fast_init"] = fi
            if "?" in fi:
                self.log("adapter does not know ATFI; the first request will trigger the init instead")
            elif "ERROR" in fi.upper() or "UNABLE" in fi.upper():
                raise SdsError(f"bus init failed: {fi}")
        d = self.request([0x81], timeout=8)
        if d[:1] != b"\xC1":
            raise SdsError(f"ECU did not accept StartCommunication: {d.hex(' ')}")
        self.adapter["keybytes"] = d[1:3].hex(" ").upper()
        self.adapter["protocol"] = self.at("ATDP")
        self.ready = True
        return self.adapter

    # ---------- requests ----------
    def request(self, payload, timeout=3.0, retries=2):
        """Send one KWP2000 request (payload = service id + parameters) and return the positive reply
        bytes.

        Refuses services not on the read-only ALLOWED list. Retries when the ECU says busy (NRC 0x21)
        or response-pending (0x78) or nothing valid came back; raises SdsError on any other negative
        reply (7F ...) or after the last retry.
        """
        svc = payload[0]
        if svc not in ALLOWED:
            raise SdsError(f"refusing service 0x{svc:02X}: not on the read-only list")
        c = "".join(f"{x:02X}" for x in payload)
        for attempt in range(retries + 1):
            lines = self.link.cmd(c, timeout)
            text = " ".join(lines).upper()
            frames = [f for f in split_frames(hexbytes(lines)) if f[0] == self.tester and f[1] == self.ecu]
            for _, _, data, ok in frames:
                if data[:1] == bytes([svc + 0x40]):
                    return data
                if data[:2] == bytes([0x7F, svc]):
                    code = data[2] if len(data) > 2 else 0
                    if code in (0x21, 0x78) and attempt < retries:
                        time.sleep(0.05)
                        break
                    raise SdsError(f"ECU refused {c}: {NRC.get(code, hex(code))}")
            else:
                if any(e in text for e in ELM_ERRORS) or not frames:
                    if attempt < retries:
                        continue
                    raise SdsError(f"no valid reply to {c}: {text or 'nothing'}")
        raise SdsError(f"no valid reply to {c}")

    def read_block(self, lid=0x08):
        """Read live data block lid (0x08 = the ~50-byte sensor block) and return just its data bytes.
        """
        d = self.request([0x21, lid])
        if d[1:2] != bytes([lid]):
            raise SdsError(f"reply was for block {d[1:2].hex()}, wanted {lid:02x}")
        return d[2:]

    def ecu_id(self):
        """Read the ECU part number and calibration id as text; missing items are simply left out.
        """
        out = {}
        for lid, name in ((0x91, "part_number"), (0x9A, "calibration")):
            try:
                d = self.request([0x1A, lid])
                out[name] = "".join(chr(x) for x in d[2:] if 32 <= x < 127).strip("* ")
            except SdsError as e:
                out[name] = None
                self.log(f"1A {lid:02X}: {e}")
        return out

    def read_dtcs(self):
        """Read stored fault codes. Returns a list of {'code': 'P0115', 'status': int}. Reading never
        clears them.
        """
        d = self.request([0x18, 0x00, 0xFF, 0x00])
        n, codes = d[1] if len(d) > 1 else 0, []
        body = d[2:]
        for i in range(0, min(len(body), n * 3), 3):
            hi, lo, st = body[i:i + 3] if len(body) >= i + 3 else (*body[i:i + 2], 0)
            codes.append({"code": sae_code(hi, lo), "raw": f"{hi:02X}{lo:02X}", "status": st})
        return codes

    def stop(self):
        """Politely end the session (StopCommunication). Errors are ignored because the link may
        already be gone.
        """
        try:
            self.request([0x82], timeout=1, retries=0)
        except Exception:
            pass


def sae_code(hi, lo):
    """Convert the two DTC bytes into the standard 5-character code: top 2 bits pick P/C/B/U, e.g.
    (0x01, 0x15) -> 'P0115'.
    """
    return "PCBU"[hi >> 6] + f"{(hi >> 4) & 3}{hi & 0xF:X}{lo:02X}"
