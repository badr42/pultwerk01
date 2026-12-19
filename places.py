"""Pultwerk01 places: where the display is, picked on the control page.

Countries and their main cities (with coordinates and time zone) come from the time zone database that is
already on the Pi (/usr/share/zoneinfo, package tzdata), so the list works with no network. Any other town is
found with the Open-Meteo geocoder, the same service the weather comes from.
"""
import json
import re
import urllib.parse
import urllib.request

ZONEINFO = "/usr/share/zoneinfo"
GEOCODER = "https://geocoding-api.open-meteo.com/v1/search"
UA = {"User-Agent": "Pultwerk01/1.0"}

# Prayer times: the calculation method used where the display is (api.aladhan.com method ids).
# Countries not listed use the Muslim World League.
PRAYER_METHODS = {
    1: "Karachi", 2: "ISNA (North America)", 3: "Muslim World League", 4: "Umm al-Qura", 5: "Egyptian",
    7: "Tehran", 8: "Gulf region", 9: "Kuwait", 10: "Qatar", 11: "Singapore", 12: "France", 13: "Diyanet (Türkiye)",
    14: "Russia", 16: "Dubai", 17: "JAKIM (Malaysia)", 18: "Tunisia", 19: "Algeria", 20: "Kemenag (Indonesia)",
    21: "Morocco", 22: "Portugal", 23: "Jordan",
}
COUNTRY_METHOD = {
    "SA": 4, "YE": 4, "AE": 16, "KW": 9, "QA": 10, "BH": 8, "OM": 8, "EG": 5, "SD": 5, "LY": 5, "JO": 23, "TR": 13,
    "MY": 17, "ID": 20, "SG": 11, "BN": 11, "PK": 1, "IN": 1, "BD": 1, "AF": 1, "US": 2, "CA": 2, "FR": 12,
    "RU": 14, "TN": 18, "DZ": 19, "MA": 21, "PT": 22, "IR": 7,
}
DEFAULT_METHOD = 3

_countries = None
_zones = None


def prayer_method(country):
    return COUNTRY_METHOD.get(str(country or "").upper(), DEFAULT_METHOD)


def method_name(method):
    try:
        return PRAYER_METHODS.get(int(method), f"Method {method}")
    except (TypeError, ValueError):
        return ""


def _rows(name):
    try:
        with open(f"{ZONEINFO}/{name}", encoding="utf-8") as f:
            return [ln.rstrip("\n").split("\t") for ln in f if ln.strip() and not ln.startswith("#")]
    except OSError:
        return []


def countries():
    """[(code, name)] sorted by name; empty when tzdata is missing."""
    global _countries
    if _countries is None:
        out = [(r[0], r[1].replace(" & ", " and ")) for r in _rows("iso3166.tab") if len(r) >= 2 and len(r[0]) == 2]
        _countries = sorted(out, key=lambda c: c[1])
    return _countries


def country_name(code):
    return dict(countries()).get(str(code or "").upper(), "")


def _coord(s):
    """+DDMM[SS]+DDDMM[SS] (ISO 6709, as in zone.tab) -> (lat, lon)."""
    m = re.match(r"^([+-]\d{4,6})([+-]\d{5,7})$", s)
    if not m:
        return None

    def part(v, deg):
        sign = -1 if v[0] == "-" else 1
        v = v[1:]
        d, mm, ss = int(v[:deg]), int(v[deg:deg + 2]), int(v[deg + 2:] or 0)
        return sign * round(d + mm / 60 + ss / 3600, 4)

    return part(m.group(1), 2), part(m.group(2), 3)


def cities(code):
    """The main cities of a country, one per time zone: [{"name", "region", "lat", "lon", "timezone"}]."""
    global _zones
    if _zones is None:
        _zones = {}
        for r in _rows("zone.tab"):
            if len(r) < 3 or not (c := _coord(r[1])):
                continue
            _zones.setdefault(r[0], []).append({
                "name": r[2].rsplit("/", 1)[-1].replace("_", " "), "region": r[3] if len(r) > 3 else "",
                "lat": c[0], "lon": c[1], "timezone": r[2]})
    return _zones.get(str(code or "").upper(), [])


def search(query, country=None, limit=10):
    """Towns matching the name, in the country if one is given: [{"name", "region", "lat", "lon", "timezone"}]."""
    q = " ".join(str(query or "").split())[:60]
    if len(q) < 2:
        return []
    params = {"name": q, "count": limit, "language": "en", "format": "json"}
    if country and re.match(r"^[A-Za-z]{2}$", str(country)):
        params["countryCode"] = str(country).upper()
    req = urllib.request.Request(f"{GEOCODER}?{urllib.parse.urlencode(params)}", headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            j = json.load(r)
    except Exception as e:
        raise RuntimeError(f"City search is not reachable ({e.__class__.__name__}).") from e
    out = []
    for p in j.get("results") or []:
        if p.get("latitude") is None or p.get("longitude") is None or not p.get("timezone"):
            continue
        region = ", ".join(x for x in (p.get("admin1"), None if country else p.get("country")) if x)
        out.append({"name": str(p.get("name", ""))[:40], "region": region[:60], "country": p.get("country_code", ""),
                    "lat": round(float(p["latitude"]), 4), "lon": round(float(p["longitude"]), 4),
                    "timezone": p["timezone"]})
    return out
