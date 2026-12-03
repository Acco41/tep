"""Smoke check for the journey planner: python test_plan.py"""
import datetime

import server

# first and last stop of a line 1 trip running on a weekday, planned 10 min before it leaves
date = next(d for d in sorted(server.SERVICES) if datetime.datetime.strptime(d, "%Y%m%d").weekday() == 2)
tid, (route, _, _, seq) = next((k, v) for k, v in server.SEQS.items()
                               if v[0] == "1" and v[2] in server.SERVICES[date] and 480 <= v[3][0][0] <= 600)
o, d = server.STOPS[seq[0][1]][1:], server.STOPS[seq[-1][1]][1:]
when = datetime.datetime.strptime(date, "%Y%m%d") + datetime.timedelta(minutes=seq[0][0] - 10)

journeys = server.plan(o, d, when)
assert journeys, "no journey found"
for j in journeys:
    assert any(l["type"] == "bus" for l in j["legs"]), j
    t = j["dep"]
    assert t >= when.hour * 60 + when.minute
    for leg in j["legs"]:
        assert leg["dep"] >= t and leg["arr"] >= leg["dep"], leg
        t = leg["arr"]
assert min(j["arr"] for j in journeys) <= seq[-1][0], "best option no slower than riding line 1 end to end"
print("ok:", [(j["dep"], j["arr"], [l.get("route", "walk") for l in j["legs"]]) for j in journeys])

# train board stop names are abbreviated; matching must use position and travel time, not just the name
if server.STATIONS:
    def at(name):
        return server.STOPS["R:" + server.station_key(name)][1:]
    def match(abbr, after, minutes):
        s = server.match_station(abbr, at(after), minutes)
        return s and server.STOPS[s][0]
    assert match("S.BENED. T.", "Porto San Giorgio-Fermo", 12) == "San Benedetto del Tronto"
    assert match("REGGIO EMIL.", "Sant'Ilario d'Enza", 12) == "Reggio Emilia"
    assert match("MILANO C.LE", "Milano Lambrate", 8) == "Milano Centrale"
    assert match("S.GIULIANO", "Villanova d'Arda", 5) != "San Giuliano Milanese"
    print("ok: station matching")

# A next to a stop the route uses, B next to another: no walking to a different stop
o2, d2 = server.STOPS[seq[3][1]][1:], server.STOPS[seq[-3][1]][1:]
when2 = datetime.datetime.strptime(date, "%Y%m%d") + datetime.timedelta(minutes=seq[3][0] - 5)
for j in server.plan(o2, d2, when2):
    if any(l["type"] != "walk" for l in j["legs"]):
        assert j["legs"][0]["m"] <= 30 and j["legs"][-1]["m"] <= 30, [(l["type"], l["from"]["name"], l["to"]["name"], l.get("m")) for l in j["legs"]]
print("ok: no walking away from a close stop")
