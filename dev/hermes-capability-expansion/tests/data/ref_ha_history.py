import json
from datetime import datetime, timezone
F = "%Y-%m-%dT%H:%M:%SZ"
def _p(t):
    try: return datetime.strptime(t, F).replace(tzinfo=timezone.utc)
    except Exception: return None
def _n(v):
    if isinstance(v, bool): return None
    if isinstance(v, (int, float)): return float(v)
    if isinstance(v, str):
        try: return float(v.strip())
        except ValueError: return None
    return None
def _r(x): return None if x is None else round(x, 3)
def run(input_text, params):
    try: data = json.loads(input_text)
    except Exception: return {"error": "kein JSON"}
    if not isinstance(data, dict) or not isinstance(data.get("sensors"), list): return {"error": "sensors fehlt"}
    bucket = params.get("bucket", "none")
    if bucket not in ("none", "hour", "day"): return {"error": "bucket"}
    start = end = None
    if params.get("start") is not None:
        start = _p(params["start"])
        if start is None: return {"error": "start"}
    if params.get("end") is not None:
        end = _p(params["end"])
        if end is None: return {"error": "end"}
    if start and end and start >= end: return {"error": "start >= end"}
    out, svg = [], []
    for s in data["sensors"]:
        ign, pts = 0, []
        for r in s.get("readings", []):
            dt, v = (_p(r[0]), _n(r[1])) if isinstance(r, list) and len(r) == 2 else (None, None)
            if dt is None or v is None: ign += 1; continue
            if (start is None or dt >= start) and (end is None or dt < end): pts.append((dt, v))
        pts.sort(key=lambda p: p[0])
        kind = s.get("kind")
        e = {"entity_id": s.get("entity_id"), "kind": kind, "unit": s.get("unit"), "count": len(pts), "ignored": ign,
             "min": None, "max": None, "mean": None, "first": None, "last": None, "change": None, "buckets": []}
        svg.append("<text>%s</text>" % str(s.get("name")).replace("&", "&amp;").replace("<", "&lt;"))
        if pts:
            vals = [v for _, v in pts]; incs = [0.0] + [b - a if b >= a else b for a, b in zip(vals, vals[1:])]
            e["first"], e["last"] = _r(vals[0]), _r(vals[-1])
            if kind == "measurement":
                e.update(min=_r(min(vals)), max=_r(max(vals)), mean=_r(sum(vals) / len(vals)), change=_r(vals[-1] - vals[0]))
            else: e["change"] = _r(sum(incs))
            if bucket != "none":
                g = {}
                for (dt, v), i in zip(pts, incs):
                    k = dt.replace(minute=0, second=0) if bucket == "hour" else dt.replace(hour=0, minute=0, second=0)
                    g.setdefault(k, []).append((v, i))
                for k in sorted(g):
                    vs = [v for v, _ in g[k]]
                    b = {"start": k.strftime(F), "count": len(vs), "min": None, "max": None, "mean": None}
                    if kind == "measurement": b.update(min=_r(min(vs)), max=_r(max(vs)), mean=_r(sum(vs) / len(vs)), change=_r(vs[-1] - vs[0]))
                    else: b["change"] = _r(sum(i for _, i in g[k]))
                    e["buckets"].append(b)
            if kind == "measurement" and len(pts) >= 2:
                svg.append('<polyline data-entity="%s" points="%s"/>' % (e["entity_id"], " ".join("%d,%.2f" % (i, v) for i, (_, v) in enumerate(pts))))
            if kind == "counter":
                svg += ['<rect data-entity="%s" x="%d" y="0" width="5" height="%.2f"/>' % (e["entity_id"], i, max(b["change"], 0)) for i, b in enumerate(e["buckets"])]
        out.append(e)
    res = {"sensors": out}
    if params.get("chart", True): res["chart_svg"] = '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="400">%s</svg>' % "".join(svg)
    return res
