"""Where things live. data/ = your settings, trips, fuel, service records. logs/ = app log, raw traffic, doctor reports, ride CSVs."""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("GSX_DATA") or os.path.join(ROOT, "data")
LOGS = os.environ.get("GSX_LOGS") or os.path.join(ROOT, "logs")


def data(*p):
    """Return (and create if needed) a folder under data/, e.g. data('fuel_photos')."""
    d = os.path.join(DATA, *p)
    os.makedirs(d, exist_ok=True)
    return d


def logs(*p):
    """Return (and create if needed) a folder under logs/, e.g. logs('traffic')."""
    d = os.path.join(LOGS, *p)
    os.makedirs(d, exist_ok=True)
    return d
