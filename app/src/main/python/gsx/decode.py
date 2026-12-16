"""Bike profiles and the field decoder. Formulas are tiny expressions over A, B, C, D (the field's bytes)."""
import ast, json, operator, os, glob

HERE = os.path.dirname(os.path.abspath(__file__))
BIKES = os.path.join(HERE, "bikes")

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.BitAnd: operator.and_, ast.BitOr: operator.or_,
        ast.RShift: operator.rshift, ast.LShift: operator.lshift, ast.USub: operator.neg}


def compile_expr(expr):
    """Safe arithmetic only: numbers, A-D, + - * / // % & | >> <<, parentheses."""
    tree = ast.parse(expr, mode="eval").body

    def ev(n, env):
        """Recursively evaluate one AST node with the byte values in env; anything not whitelisted
        raises ValueError.
        """
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.Name) and n.id in "ABCD" and len(n.id) == 1:
            return env[n.id]
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left, env), ev(n.right, env))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand, env))
        raise ValueError(f"not allowed in formula: {ast.dump(n)[:40]}")

    ev(tree, {"A": 1, "B": 1, "C": 1, "D": 1})      # validate now, not mid-ride
    return lambda vals: ev(tree, dict(zip("ABCD", vals)))


def list_bikes():
    """Return the ids of all bike profiles in bikes/*.json (file name without .json)."""
    return sorted(os.path.splitext(os.path.basename(p))[0] for p in glob.glob(os.path.join(BIKES, "*.json")))


def load_bike(bid):
    """Load one bike profile and pre-compile each field's formula into fld['_fn']."""
    with open(os.path.join(BIKES, bid + ".json"), encoding="utf-8") as f:
        bike = json.load(f)
    for fld in bike["fields"]:
        fld["_fn"] = compile_expr(fld["expr"])
    return bike


def decode(bike, block):
    """Decode one raw SDS data block (bytes after '61 08') into {key: {value, unit, label, raw, plausible, ...}}.

    Fields whose bytes are missing from a short block are skipped. Values outside the field's
    min/max are kept but marked plausible=False so the dashboard can grey them out.
    """
    out = {}
    for f in bike["fields"]:
        raw = [block[i] for i in f["bytes"] if i < len(block)]
        if len(raw) != len(f["bytes"]):
            continue
        try:
            v = f["_fn"](raw)
        except ZeroDivisionError:
            continue
        plausible = f.get("min", -1e9) <= v <= f.get("max", 1e9)
        out[f["key"]] = {"value": round(v, 2), "unit": f["unit"], "label": f["label"], "group": f.get("group"),
                         "raw": " ".join(f"{x:02X}" for x in raw), "verified": f.get("verified", False),
                         "plausible": plausible, "bytes": f["bytes"]}
    return out


def dtc_name(bike, code):
    """Human-readable name for a fault code from the bike profile, e.g. 'P0335' -> 'C12 Crankshaft
    position sensor'.
    """
    return bike.get("dtc_names", {}).get(code, "Unknown code (check service manual)")
