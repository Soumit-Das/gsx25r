"""
Logging, like a normal backend app:

  logs/app.log                     everything the app does, WARNING/ERROR with full tracebacks (rotates at 2 MB x 5)
  logs/traffic/traffic-<date>.log  every byte sent to / received from the adapter, with timings
  logs/doctor/doctor-<time>.txt    Connection Doctor reports (also .json)

Uncaught exceptions in any thread are logged with tracebacks instead of disappearing.
Recent warnings/errors are also kept in memory for the dashboard's Doctor tab.
"""
import logging, logging.handlers, os, sys, threading, time, traceback
from collections import deque

import paths

FMT = "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s: %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"


class MemoryHandler(logging.Handler):
    """Keeps the last N warnings/errors in memory so the Doctor tab can show them without reading log
    files.
    """
    def __init__(self, n=200):
        """n: how many recent entries to keep (oldest are dropped)."""
        super().__init__(logging.WARNING)
        self.items = deque(maxlen=n)

    def emit(self, r):
        """Store one log record; identical repeats (e.g. a retry loop) are collapsed into one entry
        with a count.
        """
        tb = "".join(traceback.format_exception(*r.exc_info)) if r.exc_info else None
        msg = r.getMessage()
        last = self.items[-1] if self.items else None
        if last and last["msg"] == msg and last["where"] == r.name and not tb:     # collapse repeats (retry loops)
            last["count"] = last.get("count", 1) + 1
            last["t"] = r.created
            return
        self.items.append({"t": r.created, "level": r.levelname, "where": r.name, "msg": msg, "traceback": tb, "count": 1})


MEMORY = MemoryHandler()
_traffic = logging.getLogger("traffic")


def setup(verbose=False):
    """Configure logging once for the whole process: rotating app.log, daily traffic log, console,
    memory handler and crash hooks.

    verbose=True also prints DEBUG lines to the console. Safe to call more than once.
    """
    root = logging.getLogger()
    if getattr(root, "_gsx", False):
        return
    root._gsx = True
    root.setLevel(logging.DEBUG)
    fh = logging.handlers.RotatingFileHandler(os.path.join(paths.logs(), "app.log"), maxBytes=2_000_000,
                                              backupCount=5, encoding="utf-8")
    fh.setFormatter(logging.Formatter(FMT, DATEFMT))
    fh.setLevel(logging.DEBUG)
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    ch.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in (fh, ch, MEMORY):
        root.addHandler(h)

    tf = logging.FileHandler(os.path.join(paths.logs("traffic"), time.strftime("traffic-%Y%m%d.log")), encoding="utf-8")
    tf.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(message)s", DATEFMT))
    _traffic.addHandler(tf)
    _traffic.setLevel(logging.DEBUG)
    _traffic.propagate = False

    def hook(t, v, tb):
        """Log any uncaught exception (main thread or worker threads) with its traceback instead of
        losing it.
        """
        logging.getLogger("crash").critical("uncaught exception", exc_info=(t, v, tb))
    sys.excepthook = hook
    threading.excepthook = lambda a: logging.getLogger(f"crash.{a.thread.name if a.thread else '?'}").critical(
        "uncaught exception in thread", exc_info=(a.exc_type, a.exc_value, a.exc_traceback))


def traffic(tx, rx, ms, tag=""):
    """Write one adapter exchange to the traffic log: what was sent (tx), what came back (rx lines) and
    how long it took (ms).
    """
    _traffic.debug(f"{tag}TX {tx!r:<18} RX {' | '.join(rx) if rx else '(nothing)'}  [{ms} ms]")
