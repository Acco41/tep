"""Local TEP Parma bus map: serves index.html and proxies TEP's map data (no CORS on their side).

Run: python server.py  ->  open http://localhost:8000
"""
import bisect
import datetime
import functools
import heapq
import html
import json
import math
import os
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

TEP = "https://www.tep.pr.it/?mcr=maps"
HEADERS = {"X-Requested-With": "XMLHttpRequest", "User-Agent": "Mozilla/5.0",
           "Referer": "https://www.tep.pr.it/linee-e-orari/mappe-delle-linee/"}
UA = {"User-Agent": "tep-local-map/1.0 (personal use)"}
HERE = os.environ.get("TEP_HOME") or os.path.dirname(os.path.abspath(__file__))  # Android app sets a writable dir
RAW = os.path.join(HERE, "tep_raw.json")
MAX_AGE = 7 * 86400  # timetables change; re-download weekly (delete tep_raw.json to force)


def fetch(params, timeout=30):
    req = urllib.request.Request(TEP + "&" + params, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def rows(table):
    cols = table["_cols"]
    return (dict(zip(cols, v)) for k, v in table.items() if k != "_cols")


def load():
    if not os.path.exists(RAW) or time.time() - os.path.getmtime(RAW) > MAX_AGE:
        print("Downloading TEP static data (~90 MB)...")
        data = fetch("jmd=1", timeout=300)
        with open(RAW, "wb") as f:
            f.write(data)
    with open(RAW, encoding="utf8") as f:
        d = json.load(f)

    trips = {t["trip_id"]: t for t in rows(d["trips"])}
    info = d["route_info"]
    routes = []
    used_shapes = set()
    for r in rows(d["routes"]):
        ri = info.get(r["route_id"], {})
        shapes = sorted({trips[t]["shape_id"] for t in r["trips"] if t in trips and trips[t]["shape_id"]})
        used_shapes.update(shapes)
        routes.append({"id": r["route_id"], "name": r["route_short_name"],
                       "desc": ri.get("description") or r["route_long_name"],
                       "area": ri.get("area") or "", "color": ri.get("color") or "#0d2aba",
                       "shapes": shapes})
    shapes = {}
    for sid in used_shapes:
        pts = sorted(d["shapes"].get(sid, []), key=lambda p: int(p["shape_pt_sequence"]))
        shapes[sid] = [[round(float(p["shape_pt_lat"]), 5), round(float(p["shape_pt_lon"]), 5)] for p in pts]

    stops = {s["stop_id"]: [s["stop_name"], round(float(s["stop_lat"]), 5), round(float(s["stop_lon"]), 5)]
             for s in rows(d["stops"])}
    # departures per stop: (minutes since midnight, route_id, headsign, service_id)
    deps = {}
    seqs = {}  # trip_id -> (route_id, headsign, service_id, [(minutes, stop_id), ...])
    for tid, t in trips.items():
        seq = seqs.setdefault(tid, (t["route_id"], t["trip_headsign"], t["service_id"], []))[3]
        for st in t["stop_times_by_arrival_time"]:
            h, m = st["time"].split(":")[:2]
            seq.append((int(h) * 60 + int(m), st["stop_id"]))
            deps.setdefault(st["stop_id"], []).append((int(h) * 60 + int(m), t["route_id"], t["trip_headsign"], t["service_id"]))
    for v in deps.values():
        v.sort()
    services = {}
    for c in rows(d["calendar_dates"]):
        if c["exception_type"] == "1":
            services.setdefault(c["date"], set()).add(c["service_id"])
    static = json.dumps({"routes": routes, "shapes": shapes, "stops": stops}, separators=(",", ":")).encode()
    headsign = {k: t["trip_headsign"] for k, t in trips.items()}
    return static, deps, services, headsign, seqs, stops


STATIC, DEPS, SERVICES, HEADSIGN, SEQS, STOPS = load()  # STATIC is serialized before train stations join STOPS


# --- train stations: all of Italy from OpenStreetMap, so trains to Milano/Lecce/... have somewhere to arrive ---
STATIONS_FILE = os.path.join(HERE, "stations_it.json")
PROVINCE = (44.40, 45.05, 9.45, 10.55)  # lat min/max, lon min/max: stations shown on the map


def station_key(name):  # "Sant'Ilario d'Enza", "S.ILARIO D'ENZA" -> "SILARIODENZA"; "Forlì" -> "FORLI"
    n = unicodedata.normalize("NFKD", html.unescape(name)).encode("ascii", "ignore").decode().upper()
    n = re.sub(r"\bSANT'|\bSANTA\b|\bSANTO\b|\bSAN\b|\bS\.", "S", n)
    return re.sub(r"[^A-Z0-9]", "", n)


def load_stations():
    # cached forever; delete stations_it.json to refresh
    if not os.path.exists(STATIONS_FILE):
        print("Downloading Italian train stations from OpenStreetMap...")
        query = ('[out:json][timeout:170];area["ISO3166-1"="IT"][admin_level=2]->.it;'
                 'node["railway"~"^(station|halt)$"]["station"!~"subway|light_rail|monorail|funicular|miniature"](area.it);out;')
        req = urllib.request.Request("https://overpass-api.de/api/interpreter",
                                     data=urllib.parse.urlencode({"data": query}).encode(), headers=UA)
        with urllib.request.urlopen(req, timeout=180) as r:
            els = json.load(r)["elements"]
        out = [[e["tags"]["name"], round(e["lat"], 5), round(e["lon"], 5), e["tags"].get("operator", "")]
               for e in els if e["tags"].get("name")]
        with open(STATIONS_FILE, "w", encoding="utf8") as f:
            json.dump(out, f, ensure_ascii=False)
    with open(STATIONS_FILE, encoding="utf8") as f:
        return json.load(f)


try:
    STATIONS = load_stations()
except Exception as e:  # Overpass busy: buses still work, trains come back on next start
    print("Train stations unavailable:", e)
    STATIONS = []
for _name, _lat, _lon, _op in STATIONS:
    STOPS.setdefault("R:" + station_key(_name), [_name, _lat, _lon])


# --- journey planner: Connection Scan Algorithm (earliest arrival) ---
WALK = 75          # metres per minute (~4.5 km/h)
MAX_WALK = 1000    # metres from origin/to destination
STATION_WALK = 3000  # train stations may be further: "Milano" geocodes to the Duomo, 2.5 km from Centrale
TRANSFER = 300     # max metres walked between stops when changing bus/train
CLOSE = 300        # a stop this near A/B on the route beats walking to another stop


def dist(a, b):  # equirectangular, plenty accurate at city scale
    x = (b[1] - a[1]) * 111320 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(x, (b[0] - a[0]) * 110540) * 1.25  # 1.25: streets aren't straight lines


def walk_min(m):
    return math.ceil(m / WALK)


GRID = {}
for _sid, (_n, _lat, _lon) in STOPS.items():
    GRID.setdefault((int(_lat / 0.004), int(_lon / 0.005)), []).append(_sid)


def near(p, radius):
    ci, cj, k = int(p[0] / 0.004), int(p[1] / 0.005), math.ceil(radius / 350)
    out = []
    for i in range(ci - k, ci + k + 1):
        for j in range(cj - k, cj + k + 1):
            for s in GRID.get((i, j), ()):
                m = dist(p, STOPS[s][1:])
                if m <= radius:
                    out.append((s, m))
    return out


def access(p):  # stops reachable on foot from/to a point
    out = dict(near(p, MAX_WALK))
    out.update((s, m) for s, m in near(p, STATION_WALK) if s.startswith("R:"))
    return out


FOOT = {s: [(f, m) for f, m in near(v[1:], TRANSFER) if f != s] for s, v in STOPS.items()}


@functools.lru_cache(maxsize=4)
def connections(date):
    active = SERVICES.get(date, set())
    conns = [(t1, t2, s1, s2, tid) for tid, (_, _, sid, seq) in SEQS.items() if sid in active
             for (t1, s1), (t2, s2) in zip(seq, seq[1:])]
    conns.sort()
    return conns


# --- live trains from RFI "Arrivi e Partenze" boards (public monitor pages; ViaggiaTreno refuses non-browser clients) ---
RFI = "https://iechub.rfi.it/ArriviPartenze/ArrivalsDepartures/"
BOARD_CACHE = {}


@functools.lru_cache(maxsize=1)
def rfi_stations():  # [(display name, place id)] of every station with an RFI board
    with urllib.request.urlopen(urllib.request.Request(RFI + "Home", headers=UA), timeout=20) as r:
        page = r.read().decode("utf8")
    return [(html.unescape(n).strip(), v) for v, n in re.findall(r'<option value="(\d+)">([^<]*)</option>', page)]


@functools.lru_cache(maxsize=1)
def rfi_ids():
    return {station_key(n): v for n, v in rfi_stations()}


@functools.lru_cache(maxsize=1)
def rfi_station_list():
    # for the station search box; coordinates from OSM when the names line up ("MILANO PORTA GARIBALDI" -> "... (superficie)")
    osm = sorted(s for s in STOPS if s.startswith("R:"))
    out = []
    for n, v in rfi_stations():
        k = "R:" + station_key(n)
        i = bisect.bisect_left(osm, k)
        s = k if k in STOPS else osm[i] if i < len(osm) and osm[i].startswith(k) else None
        out.append({"name": n, "id": v, "lat": STOPS[s][1] if s else None, "lon": STOPS[s][2] if s else None})
    return json.dumps(out).encode()


def train_board(place_id, arrivals):
    key = (place_id, arrivals)
    if key in BOARD_CACHE and time.time() - BOARD_CACHE[key][0] < 60:  # be polite: one fetch per minute per board
        return BOARD_CACHE[key][1]
    url = RFI + "Monitor?" + urllib.parse.urlencode({"placeId": place_id, "arrivals": arrivals})
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        page = r.read().decode("utf8")
    out = []
    for row in re.findall(r'<tr id="\d+" name="treno".*?</tr>', page, re.S):
        cell = {}
        for k, v in re.findall(r'<td id="R(\w+)"[^>]*>(.*?)</td>', row, re.S):
            alt = re.search(r'alt="([^"]*)"', v)
            txt = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", v))).strip()
            cell[k] = txt or (html.unescape(alt.group(1)) if alt else "")
        stops = cell.get("Dettagli", "")
        out.append({"operator": cell.get("Vettore", ""), "cat": cell.get("Categoria", "").replace("Categoria ", ""),
                    "train": cell.get("Treno", ""), "station": cell.get("Stazione", ""), "time": cell.get("Orario", ""),
                    "delay": cell.get("Ritardo", ""), "platform": cell.get("Binario", ""),
                    "stops": stops.split(":", 1)[1].strip().replace("''''", "'") if ":" in stops else ""})
    BOARD_CACHE[key] = (time.time(), out)
    return out


ABBR = {"C.LE": "CENTRALE", "P.TA": "PORTA", "P.ZA": "PIAZZA", "P.LE": "PIAZZALE", "SMN": "S MARIA NOVELLA"}


@functools.lru_cache(maxsize=4096)
def station_candidates(abbr):
    # boards abbreviate stops ("MILANO LAMB.", "S.GIOVANNI C"): every word must start a part of the station name
    a = unicodedata.normalize("NFKD", abbr).encode("ascii", "ignore").decode().upper()
    for k, v in ABBR.items():
        a = re.sub(r"(?<![A-Z])" + re.escape(k) + r"(?![A-Z])", v, a)
    a = re.sub(r"\bSANT'|\bSANTA\b|\bSANTO\b|\bSAN\b|\bS\.", "S ", a)
    words = [w for w in re.split(r"[^A-Z0-9]+", a) if w]
    if not words:
        return ()
    rx = re.compile("^" + "[A-Z0-9]*".join(words) + "[A-Z0-9]*$")
    return tuple(s for s in STOPS if s.startswith("R:") and rx.match(s[2:]))


def match_station(abbr, prev, minutes):
    # a train covers at most ~4 km/min (240 km/h + slack): rules out namesakes ("S.GIULIANO" 5 min after
    # Villanova d'Arda is not San Giuliano Milanese)
    reach = max(10, minutes * 4) * 1250  # dist() includes the 1.25 street factor
    c = [s for s in station_candidates(abbr) if dist(prev, STOPS[s][1:]) <= reach]
    if not c:
        return None
    # near the previous stop, the shortest name wins ("REGGIO EMIL." = Reggio Emilia, not ... AV Mediopadana);
    # otherwise the nearest ("S.BENED. T." after Porto San Giorgio = San Benedetto del Tronto, not ... Po)
    # ponytail: name heuristics; a wrong pick only skews that stop's position, the ride stays valid
    close = [s for s in c if dist(prev, STOPS[s][1:]) < 100_000]
    if close:
        return min(close, key=lambda s: (len(s), dist(prev, STOPS[s][1:])))
    return min(c, key=lambda s: dist(prev, STOPS[s][1:]))


def hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def train_trips(origin=None):
    """Trains leaving the province's stations in the next few hours. For an origin outside the province
    (Milano...), also the boards near it, plus one round of nearby stations those trains reach, so a change
    like Milano Porta Venezia -> Rogoredo -> Parma is found (Milano Centrale has no RFI board)."""
    ids = rfi_ids()

    def rfi_id(k):  # OSM "Milano Porta Garibaldi (passante)" -> RFI "MILANO PORTA GARIBALDI"
        return ids.get(k) or next((v for r, v in ids.items() if len(r) >= 8 and k.startswith(r)), None)

    def get(k):
        try:
            return k, train_board(rfi_id(k), False) if rfi_id(k) else []
        except Exception:  # one board failing shouldn't sink the plan
            return k, []

    def fetch_boards(keys):
        with ThreadPoolExecutor(8) as ex:
            return list(ex.map(get, [k for k in keys if "R:" + k in STOPS]))

    trips = {}  # "T:<number>" -> (label, destination, delay, [(minutes, stop), ...]); longest sighting wins
    done = {station_key(n) for n, lat, lon, _ in STATIONS
            if PROVINCE[0] <= lat <= PROVINCE[1] and PROVINCE[2] <= lon <= PROVINCE[3]}
    if origin and not (PROVINCE[0] <= origin[0] <= PROVINCE[1] and PROVINCE[2] <= origin[1] <= PROVINCE[3]):
        first = {s[2:] for s in access(origin) if s.startswith("R:")} - done
        parse_boards(fetch_boards(first), trips)
        reached = {s for _, _, _, seq in trips.values() for _, s in seq}
        nearby = sorted((dist(origin, STOPS[s][1:]), s[2:]) for s in reached
                        if s[2:] not in first and dist(origin, STOPS[s][1:]) < 20_000)
        done |= first | {k for _, k in nearby[:12]}
    parse_boards(fetch_boards(done), trips)
    return trips


def parse_boards(boards, trips):
    now = datetime.datetime.now()
    now_min = now.hour * 60 + now.minute
    for k, board in boards:
        for t in board:
            if t["delay"] and not t["delay"].lstrip("+-").isdigit():  # e.g. cancelled
                continue
            delay = int(t["delay"] or 0)
            start = hm(t["time"]) + (1440 if hm(t["time"]) < now_min - 120 else 0)  # board wraps past midnight
            seq, prev = [(start, "R:" + k)], STOPS["R:" + k][1:]
            for name, tm in re.findall(r"([^()]+?)\s*\((\d{1,2}:\d\d)\)", t["stops"]):
                m = hm(tm) + seq[-1][0] // 1440 * 1440
                while m < seq[-1][0]:
                    m += 1440
                s = match_station(name.strip(" -`'"), prev, m - seq[-1][0])
                if not s or s == seq[-1][1]:
                    continue  # unknown stop: link the neighbours directly
                seq.append((m, s))
                prev = STOPS[s][1:]
            tid = "T:" + t["train"]
            if len(seq) > 1 and len(seq) > len(trips.get(tid, (0, 0, 0, ()))[3]):
                trips[tid] = (html.unescape(f"{t['cat']} {t['train']}").strip(), t["station"], delay, [(m + delay, s) for m, s in seq])


# --- walking along real streets: FOSSGIS OSRM foot router (OpenStreetMap data, fair-use public service) ---
FOOT_API = "https://routing.openstreetmap.de/routed-foot/"
_osrm_lock, _osrm_last = threading.Lock(), [0.0]


def osrm(path):
    with _osrm_lock:  # fair use: at most one request per second (it answers 429 to bursts)
        time.sleep(max(0.0, _osrm_last[0] + 1.0 - time.time()))
        try:
            with urllib.request.urlopen(urllib.request.Request(FOOT_API + path, headers=UA), timeout=15) as r:
                return json.load(r)
        finally:
            _osrm_last[0] = time.time()


@functools.lru_cache(maxsize=256)
def _table(p, stops, to_point, extra):
    coords = ";".join(f"{x[1]},{x[0]}" for x in [p, *[STOPS[s][1:] for s in stops], *extra])
    others = ";".join(str(k) for k in range(1, len(stops) + 1 + len(extra)))
    r = osrm(f"table/v1/foot/{coords}?annotations=distance&" +
             (f"destinations=0&sources={others}" if to_point else f"sources=0&destinations={others}"))
    return [x[0] for x in r["distances"]] if to_point else r["distances"][0]


def street_access(p, est, to_point, extra=()):
    """{stop: estimated metres} -> {stop: metres on foot}, one table request (cached per point).
    extra: more points measured in the same request (the origin, for the walk-all-the-way baseline).
    Returns (access, [metres for extra]); estimates if the router fails."""
    stops = tuple(sorted(est))[:300]  # ponytail: one request, fine for 1 km around a point
    try:
        row = _table(tuple(round(x, 5) for x in p), stops, to_point, tuple(tuple(x) for x in extra))
    except Exception as e:
        print("Foot routing unavailable, using estimates:", e)
        return est, [None] * len(extra)
    limit = lambda s: STATION_WALK if s.startswith("R:") else MAX_WALK
    return {s: m for s, m in zip(stops, row) if m is not None and m <= limit(s)}, row[len(stops):]


@functools.lru_cache(maxsize=2048)
def _route(a, b):
    r = osrm(f"route/v1/foot/{a[1]},{a[0]};{b[1]},{b[0]}?overview=full&geometries=geojson")["routes"][0]
    return {"m": round(r["distance"]), "path": [[round(y, 6), round(x, 6)] for x, y in r["geometry"]["coordinates"]]}


# ponytail: only trips of the chosen service day; after-midnight trips of the previous day are ignored
def csa(o, d, conns, t0, trains, banned, walk_o, walk_d, direct_m):
    """walk_o/walk_d: {stop: metres on foot} from the origin / to the destination; direct_m: origin to destination."""
    INF = 10 ** 9
    T, J, board = {}, {}, {}
    for s, m in walk_o.items():
        T[s], J[s] = t0 + walk_min(m), ("start",)
    dest = walk_d
    best, best_stop = t0 + walk_min(direct_m), None  # walking all the way is the baseline

    def reach(s, t, how):
        nonlocal best, best_stop
        if t < T.get(s, INF):
            T[s], J[s] = t, how
            if s in dest and t + walk_min(dest[s]) < best:
                best, best_stop = t + walk_min(dest[s]), s
            return True

    for c in conns[bisect.bisect_left(conns, (t0,)):]:
        t1, t2, s1, s2, tid = c
        if t1 >= best:
            break
        if tid in banned:
            continue
        # 1 minute to change; boarding after a walk needs none (walk time already rounded up)
        if tid in board or s1 in T and T[s1] + (J[s1][0] == "ride") <= t1:
            board.setdefault(tid, c)
            if reach(s2, t2, ("ride", board[tid], c)):
                for f, m in FOOT[s2]:
                    reach(f, t2 + walk_min(m), ("walk", s2, m))

    def pt(s):
        return {"name": STOPS[s][0], "lat": STOPS[s][1], "lon": STOPS[s][2], "id": s}

    def seq_of(tid):
        return trains[tid][3] if tid in trains else SEQS[tid][3]

    def ride_leg(tid, i, k):  # ride on trip tid from its i-th to its k-th stop
        if tid in trains:
            route, headsign, delay, seq = trains[tid]
            leg = {"type": "train", "delay": delay}
        else:
            route, headsign, _, seq = SEQS[tid]
            leg = {"type": "bus"}
        leg.update({"route": route, "headsign": headsign, "trip": tid, "from": pt(seq[i][1]), "to": pt(seq[k][1]),
                    "dep": seq[i][0], "arr": seq[k][0], "stops": k - i, "path": [STOPS[x][1:] for _, x in seq[i:k + 1]],
                    "_i": i, "_k": k})
        return leg

    def walk_leg(a, b, m):
        return {"type": "walk", "from": a, "to": b, "min": walk_min(m), "m": round(m)}
    here, there = {"name": "Partenza", "lat": o[0], "lon": o[1]}, {"name": "Arrivo", "lat": d[0], "lon": d[1]}
    if best_stop is None:
        return {"legs": [{"type": "walk", "from": here, "to": there, "min": best - t0, "m": round(direct_m)}]}
    legs, s = [walk_leg(pt(best_stop), there, dest[best_stop])], best_stop
    while True:
        how = J[s]
        if how[0] == "start":
            legs.append(walk_leg(here, pt(s), walk_o[s]))
            break
        if how[0] == "walk":
            legs.append(walk_leg(pt(how[1]), pt(s), how[2]))
            s = how[1]
        else:
            b, c = how[1], how[2]
            seq = seq_of(b[4])
            i = seq.index((b[0], b[2]))
            legs.append(ride_leg(b[4], i, seq.index((c[1], c[3]), i)))
            s = b[2]
    legs.reverse()
    # earliest arrival may board upstream, ride elsewhere to catch a bus that passes A anyway, or get off early and
    # walk: when A or B is within CLOSE of a stop one of the rides serves, use that stop and drop the detour
    # (for B even if it arrives a little later)
    def rides():
        return [x for x, l in enumerate(legs) if l["type"] != "walk"]
    for x in reversed(rides()):  # latest ride that passes near A in time
        leg, seq = legs[x], seq_of(legs[x]["trip"])
        near_o = [(walk_o[s], i) for i, (t, s) in enumerate(seq[:leg["_k"]])
                  if walk_o.get(s, CLOSE + 1) <= CLOSE and t0 + walk_min(walk_o[s]) <= t]
        if near_o and (x > rides()[0] or min(near_o)[0] < sum(l["m"] for l in legs[:x])):
            i = min(near_o)[1]
            legs[:x + 1] = [walk_leg(here, pt(seq[i][1]), walk_o[seq[i][1]]), ride_leg(leg["trip"], i, leg["_k"])]
            break
    for x in rides():  # earliest ride that passes near B
        leg, seq = legs[x], seq_of(legs[x]["trip"])
        near_d = [(walk_d[s], k) for k, (t, s) in enumerate(seq) if k > leg["_i"] and walk_d.get(s, CLOSE + 1) <= CLOSE]
        if near_d and (x < rides()[-1] or min(near_d)[0] < sum(l["m"] for l in legs[x + 1:])):
            k = min(near_d)[1]
            legs[x:] = [ride_leg(leg["trip"], leg["_i"], k), walk_leg(pt(seq[k][1]), there, walk_d[seq[k][1]])]
            break
    for leg in legs:
        leg.pop("_i", None), leg.pop("_k", None)
    # walking legs leave as late as possible before the next ride, or right after the previous leg
    for i, leg in enumerate(legs):
        if leg["type"] == "walk":
            leg["dep"] = legs[i - 1]["arr"] if i else legs[1]["dep"] - leg["min"]
            leg["arr"] = leg["dep"] + leg["min"]
    return {"legs": legs}


def plan(o, d, when, n=3):
    conns, t0, out = connections(when.strftime("%Y%m%d")), when.hour * 60 + when.minute, []
    trains = {}
    if when.date() == datetime.date.today() and STATIONS:  # boards only know the next few hours
        try:
            trains = train_trips(o)
        except Exception as e:  # RFI down: plan with buses only
            print("Trains unavailable:", e)
        conns = list(heapq.merge(conns, sorted((t1, t2, s1, s2, tid) for tid, (_, _, _, seq) in trains.items()
                                               for (t1, s1), (t2, s2) in zip(seq, seq[1:]))))
    # real street distances instead of straight-line estimates; the origin rides along in the destination's table
    walk_o, _ = street_access(o, access(o), False)
    walk_d, direct = street_access(d, access(d), True, [o] if dist(o, d) < 6000 else [])
    direct_m = (direct[0] if direct else None) or dist(o, d)
    banned = set()
    for _ in range(4 * n):
        j = csa(o, d, conns, t0, trains, banned, walk_o, walk_d, direct_m)
        if j["legs"][0].get("dep") is None:  # walk only
            if j["legs"][0]["min"] > 90:  # nobody walks to Milano
                break
            j["legs"][0]["dep"], j["legs"][0]["arr"] = t0, t0 + j["legs"][0]["min"]
        j["dep"], j["arr"] = j["legs"][0]["dep"], j["legs"][-1]["arr"]
        rides = sum(l["type"] != "walk" for l in j["legs"])
        sig = lambda j: (j["dep"], j["arr"], tuple(l.get("trip") for l in j["legs"]))
        if any(sig(j) == sig(x) for x in out):  # close-stop rewrite can turn two options into the same one
            pass
        elif out and j["arr"] == out[-1]["arr"]:
            # same arrival but leaving later: keep it unless it needs more changes
            if rides <= sum(l["type"] != "walk" for l in out[-1]["legs"]):
                out[-1] = j
        elif len(out) == n:
            break
        else:
            out.append(j)
        if not rides:
            break
        # next option: leave later and skip this option's longest ride, else it'd come back with a different bus to it
        t0 = j["dep"] + 1
        banned.add(max((l for l in j["legs"] if l["type"] != "walk"), key=lambda l: l["arr"] - l["dep"])["trip"])
    return out


def departures(stop_id, n=12):
    now = datetime.datetime.now()
    out = []
    # yesterday's after-midnight trips (GTFS times >= 24:00) plus today's
    for day, offset in ((now - datetime.timedelta(days=1), 1440), (now, 0)):
        active = SERVICES.get(day.strftime("%Y%m%d"), set())
        mins = now.hour * 60 + now.minute + offset
        out += [[m - offset, r, h] for m, r, h, s in DEPS.get(stop_id, []) if s in active and m >= mins]
    out.sort()
    return out[:n]


def train_stations():
    try:
        ids = rfi_ids()
    except Exception:  # RFI down: still show stations, without boards
        ids = {}
    # rfi None for FER-only stations (Parma-Suzzara, Reggio-Ciano)
    return json.dumps([{"name": n, "lat": lat, "lon": lon, "operator": op, "rfi": ids.get(station_key(n))}
                       for n, lat, lon, op in STATIONS
                       if PROVINCE[0] <= lat <= PROVINCE[1] and PROVINCE[2] <= lon <= PROVINCE[3]]).encode()


@functools.lru_cache(maxsize=256)
def geocode(q):
    # OpenStreetMap Nominatim, all of Italy but Parma first; their policy: max 1 request/s, real User-Agent
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": q, "format": "json", "limit": 6, "countrycodes": "it", "viewbox": "9.45,45.05,10.55,44.40"})
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=10) as r:
        return [{"name": x["display_name"], "lat": float(x["lat"]), "lon": float(x["lon"])} for x in json.load(r)]


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=HERE, **kw)

    def send_json(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path == "/api/static":
            return self.send_json(STATIC)
        if url.path == "/api/departures":
            return self.send_json(json.dumps(departures(q.get("stop", [""])[0])).encode())
        if url.path == "/api/trains":
            return self.send_json(train_stations())
        if url.path == "/api/rfistations":
            try:
                return self.send_json(rfi_station_list())
            except Exception:  # RFI down; not cached, so the next call retries
                return self.send_json(b"[]")
        if url.path == "/api/trainboard":
            place = q.get("id", [""])[0]
            if not place.isdigit():
                self.send_error(400, "need id=<RFI place id>")
                return
            try:
                board = train_board(place, q.get("arrivals", ["0"])[0] == "1")
            except Exception as e:
                return self.send_json(json.dumps({"error": str(e)}).encode())
            return self.send_json(json.dumps(board).encode())
        if url.path == "/api/geocode":
            try:
                return self.send_json(json.dumps(geocode(q.get("q", [""])[0].strip()[:200])).encode())
            except Exception:  # Nominatim down/rate-limited: stop-name matches still work client side
                return self.send_json(b"[]")
        if url.path == "/api/walk":  # street geometry of one walking leg, fetched when a journey is shown
            try:
                a = tuple(round(float(x), 5) for x in q["from"][0].split(","))
                b = tuple(round(float(x), 5) for x in q["to"][0].split(","))
            except (KeyError, ValueError):
                self.send_error(400, "need from=lat,lon&to=lat,lon")
                return
            try:
                return self.send_json(json.dumps(_route(a, b)).encode())
            except Exception as e:
                return self.send_json(json.dumps({"error": str(e)}).encode())
        if url.path == "/api/plan":
            try:
                o = [float(x) for x in q["from"][0].split(",")]
                d = [float(x) for x in q["to"][0].split(",")]
                when = datetime.datetime.fromisoformat(q["t"][0]) if q.get("t") else datetime.datetime.now()
            except (KeyError, ValueError):
                self.send_error(400, "need from=lat,lon&to=lat,lon[&t=YYYY-MM-DDTHH:MM]")
                return
            n = min(max(int(q.get("n", ["3"])[0]) if q.get("n", ["3"])[0].isdigit() else 3, 1), 10)
            return self.send_json(json.dumps(plan(o, d, when, n)).encode())
        if url.path == "/api/vehicles":
            try:
                data = json.loads(fetch("vehicles=1", timeout=10))
            except Exception as e:
                return self.send_json(json.dumps({"error": str(e), "vehicles": []}).encode())
            out = []
            for e in data.get("data", {}).get("entity", []) or []:
                v = (e or {}).get("vehicle") or {}
                if not v.get("trip") or not v.get("position"):
                    continue
                p, t = v["position"], v["trip"]
                out.append({"label": v.get("vehicle", {}).get("label"), "route": t.get("routeId"),
                            "headsign": HEADSIGN.get(t.get("tripId"), ""), "lat": p["latitude"],
                            "lon": p["longitude"], "bearing": p.get("bearing"), "speed": p.get("speed"),
                            "stop": v.get("stopId"), "ts": v.get("timestamp")})
            # feed header timestamp is epoch seconds; "head_timestamp" is a UTC string, so don't show that
            ts = (data.get("data", {}).get("header") or {}).get("timestamp")
            return self.send_json(json.dumps({"ts": int(ts) if ts else None, "vehicles": out}).encode())
        if url.path in ("/", "/index.html"):
            return super().do_GET()
        self.send_error(404)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000  # python server.py 8001
    print(f"TEP map on http://localhost:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
