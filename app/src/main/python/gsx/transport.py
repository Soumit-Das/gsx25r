"""
Link to the ELM327: a Windows COM port (Bluetooth SPP pairs as one) or a TCP socket
(socket://127.0.0.1:35000, used by the built-in emulator and by Wi-Fi adapters).

Later a KKL (FTDI K-line) cable can be added as another class with the same cmd() shape.
"""
import time
import serial


class LinkError(RuntimeError):
    """The adapter could not be opened or stopped answering (port missing, Bluetooth dropped, timeout).
    """
    pass


class ElmLink:
    """Line-based link to an ELM327: send one command, collect the reply lines up to the '>' prompt.

    url is either a COM port name ("COM5") or "socket://host:port". on_traffic(tx, rx, ms) is called
    for every exchange so it can be logged.
    """
    def __init__(self, url, baud=38400, on_traffic=None):
        """Open the serial port or TCP socket. Raises LinkError if it can't be opened."""
        self.url = url
        self.on_traffic = on_traffic or (lambda tx, rx, ms: None)
        try:
            if url.startswith("socket://"):
                self.s = serial.serial_for_url(url, timeout=0.1)
            else:
                self.s = serial.Serial(url, baud, timeout=0.1)
        except Exception as e:
            raise LinkError(f"cannot open {url}: {e}") from e

    def cmd(self, c, timeout=3.0):
        """Send one line, return the reply lines (prompt and echo removed)."""
        t0 = time.time()
        try:
            self.s.reset_input_buffer()
            self.s.write((c + "\r").encode())
            buf = b""
            while time.time() - t0 < timeout:
                chunk = self.s.read(self.s.in_waiting or 1)
                if chunk:
                    buf += chunk
                    if buf.rstrip().endswith(b">"):
                        break
            else:
                raise LinkError(f"no prompt from adapter after {timeout}s for {c!r}")
        except (serial.SerialException, OSError) as e:
            raise LinkError(f"link lost: {e}") from e
        text = buf.decode(errors="replace").replace(">", "")
        lines = [l.strip() for l in text.replace("\r", "\n").split("\n")]
        lines = [l for l in lines if l and l.replace(" ", "").upper() != c.replace(" ", "").upper()]
        self.on_traffic(c, lines, round((time.time() - t0) * 1000))
        return lines

    def close(self):
        """Close the port; never raises (used during shutdown and reconnects)."""
        try:
            self.s.close()
        except Exception:
            pass
