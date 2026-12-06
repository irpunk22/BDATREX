#!/usr/bin/env python3
"""Ambil Actual dan Previous AS dari FRED (gratis), gabung dengan Forecast manual
dari forecast.json, hitung bias emas, tulis data.json.

Butuh variabel lingkungan FRED_API_KEY.
Forecast diambil dari: catatan tebakan (history.json) > forecast.json (manual) > feed kalender.
Tanpa Forecast -> pembanding memakai Previous (hasil lebih kasar).
Juga membuat tebakan sebelum rilis dan papan skor (history.json).
"""
import json, os, re, sys, urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

FRED = "https://api.stlouisfed.org/fred/"

# (nama event, kode seri FRED, cara hitung, impact)
# diff = selisih bulanan (NFP, ribuan) | mom = perubahan % bulanan | level = nilai apa adanya
SERIES = [
    ("Non Farm Payrolls", "PAYEMS", "diff", "High"),
    ("Unemployment Rate", "UNRATE", "level", "Medium"),
    ("Average Hourly Earnings MoM", "CES0500000003", "mom", "Medium"),
    ("Initial Jobless Claims", "ICSA", "level", "Medium"),
    ("CPI MoM", "CPIAUCSL", "mom", "High"),
    ("Core CPI MoM", "CPILFESL", "mom", "High"),
    ("PPI MoM", "PPIFIS", "mom", "Medium"),
    ("PCE Price Index MoM", "PCEPI", "mom", "High"),
    ("Core PCE Price Index MoM", "PCEPILFE", "mom", "High"),
    ("GDP Growth Rate QoQ", "A191RL1Q225SBEA", "level", "High"),
    ("Retail Sales MoM", "RSAFS", "mom", "High"),
]
NEED = {"diff": 3, "mom": 3, "level": 2}
NY = ZoneInfo("America/New_York")
FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
# nama event -> (pola judul di feed, pembagi satuan). NFP di feed "175K" -> 175 (ribuan, sama dengan FRED).
FEED_MAP = {
    "Non Farm Payrolls": (r"^non-farm employment change", 1000),
    "Unemployment Rate": (r"^unemployment rate", 1),
    "Average Hourly Earnings MoM": (r"^average hourly earnings m/m", 1),
    "Initial Jobless Claims": (r"^unemployment claims", 1),
    "CPI MoM": (r"^cpi m/m", 1),
    "Core CPI MoM": (r"^core cpi m/m", 1),
    "PPI MoM": (r"^ppi m/m", 1),
    "PCE Price Index MoM": (r"^pce price index m/m", 1),
    "Core PCE Price Index MoM": (r"^core pce price index m/m", 1),
    "GDP Growth Rate QoQ": (r"^(advance|prelim|second|final) gdp q/q", 1),
    "Retail Sales MoM": (r"^retail sales m/m", 1),
}


def rel_dt(d):
    """Tanggal rilis FRED -> ISO UTC, jam 08:30 New York (ikut jam musim panas/dingin)."""
    y, m, dd = map(int, d.split("-"))
    return datetime(y, m, dd, 8, 30, tzinfo=NY).astimezone(timezone.utc).isoformat()

# (pola nama event, jenis, kuat_bila_naik, peran m=utama s=pendukung, grup)
RULES = [
    (r"non.?farm", "tenaga kerja", True, "m", "nfp"),
    (r"unemployment rate", "tenaga kerja", False, "s", "nfp"),
    (r"average hourly earnings", "upah", True, "s", "nfp"),
    (r"jobless claims|unemployment claims", "tenaga kerja", False, "m", "claims"),
    (r"\bcpi\b|consumer price", "inflasi", True, "m", "cpi"),
    (r"\bppi\b|producer price", "inflasi", True, "m", "ppi"),
    (r"\bpce\b", "inflasi", True, "m", "pce"),
    (r"\bgdp\b", "tumbuh", True, "m", "gdp"),
    (r"retail sales", "tumbuh", True, "m", "retail"),
]
NAMES = {"nfp": "NFP", "claims": "Jobless Claims", "cpi": "CPI", "ppi": "PPI",
         "pce": "PCE", "gdp": "GDP", "retail": "Retail Sales"}
WHY = {
    "tenaga kerja": ("pasar kerja lebih kuat dari perkiraan, The Fed punya alasan menahan bunga tinggi, dolar cenderung menguat",
                     "pasar kerja lebih lemah dari perkiraan, peluang pemangkasan bunga naik, dolar cenderung melemah"),
    "upah": ("upah naik lebih cepat dari perkiraan, tekanan inflasi naik, dolar cenderung menguat",
             "upah naik lebih lambat dari perkiraan, tekanan inflasi turun, dolar cenderung melemah"),
    "inflasi": ("inflasi lebih panas dari perkiraan, The Fed sulit menurunkan bunga, dolar dan yield cenderung naik",
                "inflasi lebih dingin dari perkiraan, ruang pelonggaran bunga terbuka, dolar dan yield cenderung turun"),
    "tumbuh": ("ekonomi atau konsumsi lebih kuat dari perkiraan, mendukung dolar dan yield",
               "ekonomi atau konsumsi lebih lemah dari perkiraan, memperkuat ekspektasi pemangkasan bunga"),
}
LABELS = ["bearish kuat", "bearish moderat", "netral", "bullish moderat", "bullish kuat"]


def get(path, key, **p):
    p.update(api_key=key, file_type="json")
    req = urllib.request.Request(FRED + path + "?" + urllib.parse.urlencode(p),
                                 headers={"User-Agent": "gold-news-tool"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def num(x):
    try:
        return None if x is None or x == "" else float(x)
    except (TypeError, ValueError):
        return None


def vals(obs):
    out = []
    for o in obs:
        v = num(o.get("value"))
        if v is not None:
            out.append((o["date"], v))
    return sorted(out, reverse=True)  # terbaru dulu


def read_series(key, sid, mode, today):
    """Kembalikan (tanggal_rilis, actual, previous) atau None."""
    need = NEED[mode]
    start = (today - timedelta(days=600)).isoformat()
    a = vals(get("series/observations", key, series_id=sid, observation_start=start,
                 sort_order="desc", limit=8)["observations"])
    if len(a) < need:
        return None
    a0 = list(a)
    d0 = a[0][0]
    # tanggal rilis pertama untuk observasi terbaru
    v = get("series/observations", key, series_id=sid, observation_start=d0, observation_end=d0,
            realtime_start="1776-07-04", realtime_end="9999-12-31")["observations"]
    rel = min(o["realtime_start"] for o in v)
    if rel < d0:
        return None
    # angka seperti yang diketahui pasar pada hari rilis (Previous sudah termasuk revisi)
    b = vals(get("series/observations", key, series_id=sid, observation_start=a[need - 1][0],
                 observation_end=d0, realtime_start=rel, realtime_end=rel)["observations"])
    if len(b) >= need:
        a = b
    x = [t[1] for t in a]
    if mode == "diff":
        act, prev = x[0] - x[1], x[1] - x[2]
    elif mode == "mom":
        act, prev = (x[0] / x[1] - 1) * 100, (x[1] / x[2] - 1) * 100
    else:
        act, prev = x[0], x[1]
    return rel, round(act, 3), round(prev, 3), measures(a0, mode)


def measures(a, mode):
    """Deret ukuran data (terbaru dulu), dipakai untuk membaca tren."""
    x = [t[1] for t in a]
    if mode == "diff":
        return [x[i] - x[i + 1] for i in range(len(x) - 1)]
    if mode == "mom":
        return [(x[i] / x[i + 1] - 1) * 100 for i in range(len(x) - 1)]
    return x


def next_release(key, sid, today):
    try:
        rid = get("series/release", key, series_id=sid)["releases"][0]["id"]
        ds = get("release/dates", key, release_id=rid, include_release_dates_with_no_data="true",
                 realtime_start="1776-07-04", realtime_end="9999-12-31",
                 sort_order="desc", limit=30)["release_dates"]
        fut = [d["date"] for d in ds if d["date"] > today.isoformat()]
        return min(fut) if fut else None
    except Exception:
        return None


def load_forecasts():
    try:
        with open("forecast.json", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        print("forecast.json tidak terbaca, dilewati:", e)
        return {}


def pick_forecast(fc, name, rel):
    e = fc.get(name)
    if not isinstance(e, dict):
        return None
    n, t = num(e.get("nilai")), e.get("tanggal")
    if n is None or not t:
        return None
    try:
        # hanya dipakai kalau tanggalnya dekat dengan tanggal rilis (cegah Forecast basi)
        return n if abs((date.fromisoformat(t) - date.fromisoformat(rel)).days) <= 3 else None
    except ValueError:
        return None


def classify(name):
    low = name.lower()
    for pat, kind, strong_up, role, grp in RULES:
        if re.search(pat, low):
            return kind, strong_up, role, grp
    return None


def parse_date(s):
    return datetime.fromisoformat(str(s).replace(" ", "T")[:19]).replace(tzinfo=timezone.utc)


def score_row(strong_up, a, f):
    diff = a - f
    base = abs(f) if abs(f) > 1e-4 else 1.0
    pct = abs(diff) / base * 100
    lvl = 0 if pct < 3 else 1 if pct < 15 else 2
    strong = (diff > 0) == strong_up
    return lvl, (not strong), diff, pct


def to_v(s):
    return 2 if s >= 4 else 1 if s >= 1 else -2 if s <= -4 else -1 if s <= -1 else 0


def fmt(x):
    return ("%.3f" % x).rstrip("0").rstrip(".")


def build(events, now):
    by = {}
    for ev in events:
        c = classify(ev.get("event", ""))
        if not c or not ev.get("date"):
            continue
        by.setdefault(c[3], []).append((ev, c))
    groups = {}
    for g, items in by.items():
        done = [(e, c) for e, c in items if num(e.get("actual")) is not None and num(e.get("estimate")) is not None]
        nxt = [parse_date(e["date"]) for e, c in items if num(e.get("actual")) is None and parse_date(e["date"]) > now]
        if not done:
            continue
        d0 = max(parse_date(e["date"]) for e, c in done)
        rows, sums = [], {"m": 0, "s": 0}
        cnt = {"m": 0, "s": 0}
        for e, (kind, strong_up, role, _) in done:
            if abs((parse_date(e["date"]) - d0).days) > 1:
                continue
            a, f = num(e["actual"]), num(e["estimate"])
            prev_basis = e.get("basis") == "previous"
            lvl, gold_up, diff, pct = score_row(strong_up, a, f)
            w = 2 if str(e.get("impact", "")).lower() == "high" else 1
            cnt[role] += 1
            if lvl:
                sums[role] += (1 if gold_up else -1) * lvl * w
            strong = not gold_up
            why = ("sesuai perkiraan, reaksi biasanya terbatas" if not lvl else WHY[kind][0 if strong else 1])
            if prev_basis:
                why = why.replace("sesuai perkiraan", "sama dengan angka sebelumnya").replace("dari perkiraan", "dari angka sebelumnya")
            rows.append({"event": e["event"], "role": role, "impact": e.get("impact", ""),
                         "forecast": "-" if prev_basis else fmt(f),
                         "previous": fmt(num(e.get("previous")) or 0) if e.get("previous") is not None else "-",
                         "actual": fmt(a), "bias": "netral" if not lvl else ("bullish" if gold_up else "bearish"),
                         "lvl": lvl, "weight": w, "why": why, "basis": "previous" if prev_basis else "forecast"})
        mv, pv = to_v(sums["m"]), to_v(sums["s"])
        den = ((3 if cnt["m"] else 0) + (2 if cnt["s"] else 0)) * 2
        net = ((mv * 3 if cnt["m"] else 0) + (pv * 2 if cnt["s"] else 0)) / den * 100 if den else 0
        label = "campuran atau netral" if abs(net) < 20 else ("condong bullish" if net > 0 else "condong bearish") + (" kuat" if abs(net) >= 50 else " moderat")
        movers = sorted([r for r in rows if r["lvl"]], key=lambda r: -r["lvl"] * r["weight"])
        reasons = []
        for r in movers:
            if r["basis"] == "previous":
                reasons.append("%s: Actual %s vs Previous %s (Forecast belum diisi), artinya %s." % (r["event"], r["actual"], r["previous"], r["why"]))
            else:
                reasons.append("%s: Actual %s vs Forecast %s, artinya %s." % (r["event"], r["actual"], r["forecast"], r["why"]))
        if not reasons:
            reasons = ["Semua angka sesuai pembanding, jadi tidak ada pemicu arah yang jelas."]
        if any(r["basis"] == "previous" for r in rows):
            reasons.append("Catatan: sebagian data dibandingkan dengan angka Previous karena Forecast belum diisi di forecast.json, jadi hasilnya lebih kasar.")
        groups[g] = {"name": NAMES[g], "released": d0.isoformat(), "next": min(nxt).isoformat() if nxt else None,
                     "verdict": {"label": label, "score": round(net),
                                 "main": LABELS[mv + 2] if cnt["m"] else None, "support": LABELS[pv + 2] if cnt["s"] else None},
                     "rows": rows, "reasons": reasons,
                     "rough": any(r["basis"] == "previous" for r in rows)}
    return groups


def fnum(s):
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*([KMBT%]?)\s*", str(s or ""))
    if not m:
        return None
    return float(m.group(1)) * {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}.get(m.group(2), 1)


def load_feed():
    try:
        req = urllib.request.Request(FEED, headers={"User-Agent": "Mozilla/5.0 gold-news-tool"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return [e for e in json.load(r) if e.get("country") == "USD"]
    except Exception as e:
        print("Feed kalender gagal, pakai forecast.json saja:", e)
        return []


def feed_forecast(feed, name, rel):
    pat, div = FEED_MAP[name]
    for e in feed:
        if not re.search(pat, str(e.get("title", "")).lower()):
            continue
        try:
            d = datetime.fromisoformat(e["date"]).astimezone(NY).date()
        except Exception:
            continue
        if abs((d - date.fromisoformat(rel)).days) <= 1:
            v = fnum(e.get("forecast"))
            if v is not None:
                return v / div
    return None


def load_hist():
    try:
        with open("history.json", encoding="utf-8") as f:
            h = json.load(f)
        h.setdefault("preds", {})
        return h
    except Exception:
        return {"preds": {}}


def guess(ms, f):
    """Aturan tebakan: +1 = Actual di atas Forecast, -1 = di bawah, 0 = tidak menebak.
    Momentum: dua rilis terakhir naik (atau turun) terus, tapi Forecast tidak mengikuti tren."""
    if len(ms) < 3:
        return 0, "data tren belum cukup"
    if ms[0] > ms[1] > ms[2] and f <= ms[0]:
        return 1, "dua rilis terakhir naik terus, tapi Forecast (%s) tidak lebih tinggi dari data terakhir (%s)" % (fmt(f), fmt(ms[0]))
    if ms[0] < ms[1] < ms[2] and f >= ms[0]:
        return -1, "dua rilis terakhir turun terus, tapi Forecast (%s) tidak lebih rendah dari data terakhir (%s)" % (fmt(f), fmt(ms[0]))
    return 0, "tidak ada pola tren yang jelas, jadi tidak menebak"


def scenario(kind, strong_up, f):
    base = abs(f) if abs(f) > 1e-4 else 1.0
    def side(up):
        strong = up == strong_up
        return {"bias": "bearish" if strong else "bullish", "why": WHY[kind][0 if strong else 1]}
    return {"hi": fmt(f + 0.03 * base), "lo": fmt(f - 0.03 * base), "above": side(True), "below": side(False)}


def settle(p, act):
    """Cocokkan tebakan dengan hasil asli (sekali saja)."""
    if not p or p.get("actual") is not None or p.get("forecast") is None:
        return
    lvl, _, diff, _ = score_row(True, act, p["forecast"])
    out = 0 if not lvl else (1 if diff > 0 else -1)
    g = p.get("guess", 0)
    p.update(actual=act, outcome=out,
             result="tanpa tebakan" if not g else "netral" if not out else "benar" if out == g else "salah")


def scoreboard(hist):
    done = [p for p in hist["preds"].values() if p.get("result")]
    c = lambda r: sum(1 for p in done if p["result"] == r)
    b, s_ = c("benar"), c("salah")
    return {"benar": b, "salah": s_, "netral": c("netral"), "tanpa": c("tanpa tebakan"),
            "persen": round(b * 100 / (b + s_)) if b + s_ else None,
            "log": sorted(done, key=lambda p: p["date"], reverse=True)[:15]}


def extras(key, today):
    """Info tambahan NFP dari FRED. Hanya ditampilkan, tidak ikut skor."""
    out = []
    for label, sid, unit, div in (("Participation Rate", "CIVPART", "%", 1), ("JOLTS (lowongan kerja)", "JTSJOL", " juta", 1000)):
        try:
            a = vals(get("series/observations", key, series_id=sid, sort_order="desc", limit=4)["observations"])
            out.append({"label": label, "value": "%.2f%s" % (a[0][1] / div, unit),
                        "prev": "%.2f%s" % (a[1][1] / div, unit), "period": a[0][0][:7]})
        except Exception as e:
            print("Lewati", label, e)
    try:
        rows = get("series/observations", key, series_id="PAYEMS",
                   observation_start=(today - timedelta(days=150)).isoformat(),
                   realtime_start="1776-07-04", realtime_end="9999-12-31")["observations"]
        by = {}
        for o in rows:
            v = num(o.get("value"))
            if v is not None:
                by.setdefault(o["date"], []).append((o["realtime_start"], v))
        d0, d1, d2 = sorted(by, reverse=True)[:3]
        asof = lambda d, t: [v for rs, v in sorted(by[d]) if rs <= t][-1]
        r0, r1 = min(rs for rs, _ in by[d0]), min(rs for rs, _ in by[d1])
        rev = (asof(d1, r0) - asof(d2, r0)) - (asof(d1, r1) - asof(d2, r1))
        out.append({"label": "Revisi NFP bulan lalu", "value": "%+d ribu" % round(rev), "prev": "", "period": d1[:7]})
    except Exception as e:
        print("Lewati revisi NFP:", e)
    return out


def collect(key, now):
    fc, feed, hist = load_forecasts(), load_feed(), load_hist()
    preds = hist["preds"]
    today = now.date()
    events, upcoming = [], {}
    for name, sid, mode, impact in SERIES:
        try:
            r = read_series(key, sid, mode, today)
        except Exception as e:
            print("Lewati %s (%s): %s" % (name, sid, e))
            continue
        if not r:
            print("Lewati %s (%s): data belum cukup" % (name, sid))
            continue
        rel, act, prev, ms = r
        kind, strong_up, _, grp = classify(name)
        p = preds.get(name + "|" + rel)
        f = p.get("forecast") if p else None   # Forecast yang dikunci sebelum rilis
        if f is None:
            f = pick_forecast(fc, name, rel)
        if f is None:
            f = feed_forecast(feed, name, rel)
        events.append({"event": name, "date": rel_dt(rel), "actual": act,
                       "estimate": f if f is not None else prev, "previous": prev, "impact": impact,
                       "basis": "forecast" if f is not None else "previous"})
        settle(p, act)
        nr = next_release(key, sid, today)
        if not nr:
            continue
        events.append({"event": name, "date": rel_dt(nr), "actual": None, "estimate": None,
                       "previous": None, "impact": impact})
        fn = pick_forecast(fc, name, nr)
        if fn is None:
            fn = feed_forecast(feed, name, nr)
        up = {"event": name, "date": rel_dt(nr), "previous": fmt(ms[0]), "forecast": None, "lean": None}
        if fn is not None:
            g, why = guess(ms, fn)
            q = preds.setdefault(name + "|" + nr, {"event": name, "date": nr, "created": now.isoformat(), "actual": None})
            if q.get("actual") is None:
                q.update(forecast=fn, previous=ms[0], guess=g, why=why)
            gold_up = not ((g > 0) == strong_up)
            up.update(forecast=fmt(fn), why=why, scen=scenario(kind, strong_up, fn),
                      lean="netral" if not g else "bullish" if gold_up else "bearish")
        upcoming.setdefault(grp, []).append(up)
    return events, upcoming, hist


def main():
    key = os.environ.get("FRED_API_KEY")
    if not key:
        sys.exit("FRED_API_KEY belum diisi")
    now = datetime.now(timezone.utc)
    events, upcoming, hist = collect(key, now)
    groups = build(events, now)
    if not groups:
        sys.exit("Tidak ada data yang bisa dihitung. Cek log di atas untuk seri yang dilewati.")
    for g, ups in upcoming.items():
        if g in groups:
            groups[g]["upcoming"] = ups
    if "nfp" in groups:
        groups["nfp"]["extra"] = extras(key, now.date())
    with open("history.json", "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=1)
    out = {"updated": now.isoformat(), "source": "FRED (Actual, Previous) + Forecast dari feed kalender atau forecast.json",
           "groups": groups, "scoreboard": scoreboard(hist)}
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("OK:", ", ".join(groups))


if __name__ == "__main__":
    main()
