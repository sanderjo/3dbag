#!/usr/bin/env python3
"""Look up 3DBAG building data for a Dutch address (postcode + house number).

Steps:
  1. PDOK Locatieserver  -> address (verblijfsobject) id
  2. PDOK BAG WFS        -> pand (building) id(s) the address lies in
  3. 3DBAG 3D API        -> CityJSON feature with attributes and LoD 1.2/1.3/2.2 geometry

Uses only the Python standard library.

Examples:
  ./bag3d_lookup.py 3707GK 7
  ./bag3d_lookup.py "2635 GK" 47 --save out/
  ./bag3d_lookup.py 1234AB 10 --letter A --addition 2 --json
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

LOCATIESERVER = "https://api.pdok.nl/bzk/locatieserver/search/v3_1/free"
BAG_WFS = "https://service.pdok.nl/lv/bag/wfs/v2_0"
BAG3D_API = "https://api.3dbag.nl/collections/pand/items/"
USER_AGENT = "bag3d-lookup/1.0 (python-urllib)"
TIMEOUT = 30

# Common val3dity error codes (https://val3dity.readthedocs.io/en/latest/errors/)
VAL3DITY = {
    101: "too few points", 102: "consecutive points same", 103: "ring not closed",
    104: "ring self-intersection", 201: "intersection rings", 202: "duplicated rings",
    203: "non-planar polygon (distance)", 204: "non-planar polygon (normals)",
    205: "interior disconnected", 206: "inner ring outside", 207: "inner rings nested",
    208: "orientation rings same", 301: "too few polygons", 302: "shell not closed",
    303: "non-manifold case", 305: "multiple connected components",
    306: "shell self-intersection", 307: "polygon wrong orientation",
    401: "intersection shells", 402: "duplicated shells", 403: "inner shell outside",
    404: "solid interior disconnected", 405: "wrong orientation shell",
}


class LookupError_(Exception):
    pass


def get_json(url, params=None):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise LookupError_(f"HTTP {e.code} from {url}") from e
    except urllib.error.URLError as e:
        raise LookupError_(f"cannot reach {url}: {e.reason}") from e


def normalize_postcode(pc):
    pc = re.sub(r"\s+", "", pc).upper()
    if not re.fullmatch(r"\d{4}[A-Z]{2}", pc):
        raise LookupError_(f"invalid postcode: {pc!r} (expected e.g. 1234AB)")
    return pc


def find_addresses(postcode, number, letter=None, addition=None):
    """Return Locatieserver address docs matching postcode + house number."""
    fq = [f"postcode:{postcode}", f"huisnummer:{number}", "type:adres"]
    if letter:
        fq.append(f"huisletter:{letter.upper()}")
    if addition:
        fq.append(f"huisnummertoevoeging:{addition}")
    data = get_json(LOCATIESERVER, [
        ("q", "*:*"), *[("fq", f) for f in fq], ("rows", "50"),
        ("fl", "weergavenaam,adresseerbaarobject_id,centroide_rd,centroide_ll,"
               "huisletter,huisnummertoevoeging,woonplaatsnaam,gemeentenaam"),
    ])
    return data["response"]["docs"] if data else []


def bag_object(vbo_id):
    """Return BAG WFS verblijfsobject properties for an address object id."""
    flt = ("<Filter><PropertyIsEqualTo><PropertyName>identificatie</PropertyName>"
           f"<Literal>{vbo_id}</Literal></PropertyIsEqualTo></Filter>")
    data = get_json(BAG_WFS, {
        "service": "WFS", "version": "2.0.0", "request": "GetFeature",
        "typeNames": "bag:verblijfsobject", "outputFormat": "application/json",
        "filter": flt,
    })
    feats = (data or {}).get("features") or []
    if not feats:
        raise LookupError_(f"address object {vbo_id} not found in BAG WFS "
                           "(it may be a ligplaats/standplaats, which has no building)")
    return feats[0]["properties"]


def pand_ids(props):
    raw = str(props.get("pandidentificatie") or "")
    return [p for p in re.split(r"[,\s]+", raw) if p]


def fetch_3dbag(pand_id):
    return get_json(BAG3D_API + urllib.parse.quote(f"NL.IMBAG.Pand.{pand_id}"))


def building_object(feature_doc):
    for oid, obj in feature_doc["feature"]["CityObjects"].items():
        if obj["type"] == "Building":
            return oid, obj
    raise LookupError_("no Building object in 3DBAG response")


def lods(feature_doc):
    out = set()
    for obj in feature_doc["feature"]["CityObjects"].values():
        for g in obj.get("geometry", []):
            out.add(str(g.get("lod")))
    return sorted(out)


def fmt(v, unit="", nd=2):
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.{nd}f}{unit}"
    return f"{v}{unit}"


def val3dity_text(raw):
    try:
        codes = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except ValueError:
        return str(raw)
    if not codes:
        return "valid"
    return ", ".join(f"{c} ({VAL3DITY.get(int(c), 'see val3dity docs')})" for c in codes)


def print_report(addr, vbo, pand_id, doc):
    print(f"\n{addr['weergavenaam']}  (gemeente {addr.get('gemeentenaam', '-')})")
    print(f"  address object : {addr['adresseerbaarobject_id']}   "
          f"RD {addr.get('centroide_rd', '-')}")
    print(f"  BAG            : {vbo.get('gebruiksdoel', '-')}, {vbo.get('status', '-')}")
    print(f"  pand           : NL.IMBAG.Pand.{pand_id}")
    if doc is None:
        print(f"  floor area     : {fmt(vbo.get('oppervlakte'), ' m2 usable, this address')}")
        print("  3DBAG          : NOT FOUND (building may not be reconstructed)")
        return
    _, b = building_object(doc)
    a = b["attributes"]
    mv, nok, hmax = a.get("b3_h_maaiveld"), a.get("b3_h_nok"), a.get("b3_h_dak_max")
    top = nok if nok is not None else hmax
    rows = [
        ("built / status", f"{a.get('oorspronkelijkbouwjaar')} / {a.get('status')}"),
        ("floor area (BAG)", fmt(vbo.get("oppervlakte"), " m2 usable, this address")),
        ("storeys (est.)", fmt(a.get("b3_bouwlagen"))),
        ("roof type", fmt(a.get("b3_dak_type"))),
        ("ground level", fmt(mv, " m NAP")),
        ("ridge height", fmt(nok, " m NAP")),
        ("roof 50p/70p/max", f"{fmt(a.get('b3_h_dak_50p'))} / {fmt(a.get('b3_h_dak_70p'))}"
                             f" / {fmt(hmax)} m NAP (min {fmt(a.get('b3_h_dak_min'))})"),
        ("building height", fmt(top - mv if None not in (top, mv) else None, " m")),
        ("footprint", fmt(a.get("b3_opp_grond"), " m2")),
        ("roof flat/slanted", f"{fmt(a.get('b3_opp_dak_plat'))} / "
                              f"{fmt(a.get('b3_opp_dak_schuin'))} m2"),
        ("walls outer/shared", f"{fmt(a.get('b3_opp_buitenmuur'))} / "
                               f"{fmt(a.get('b3_opp_scheidingsmuur'))} m2"),
        ("volume LoD1.2/1.3/2.2", f"{fmt(a.get('b3_volume_lod12'), nd=0)} / "
                                  f"{fmt(a.get('b3_volume_lod13'), nd=0)} / "
                                  f"{fmt(a.get('b3_volume_lod22'), nd=0)} m3"),
        ("point cloud", f"{a.get('b3_pw_bron')} ({a.get('b3_pw_datum')})"),
        ("RMSE LoD2.2", fmt(a.get("b3_rmse_lod22"), " m")),
        ("quality flag", fmt(a.get("b3_kwaliteitsindicator"))),
        ("val3dity LoD2.2", val3dity_text(a.get("b3_val3dity_lod22"))),
        ("geometry LoDs", ", ".join(lods(doc))),
    ]
    for k, v in rows:
        print(f"  {k:<21}: {v}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("postcode", help="e.g. 3707GK or '3707 GK'")
    ap.add_argument("number", type=int, help="house number")
    ap.add_argument("--letter", help="huisletter, e.g. A")
    ap.add_argument("--addition", help="huisnummertoevoeging, e.g. 2 or bis")
    ap.add_argument("--save", metavar="DIR",
                    help="save each building's CityJSON feature to DIR")
    ap.add_argument("--json", action="store_true",
                    help="print raw JSON (address, BAG, 3DBAG attributes) instead of a report")
    args = ap.parse_args()

    try:
        pc = normalize_postcode(args.postcode)
        addrs = find_addresses(pc, args.number, args.letter, args.addition)
        if not addrs:
            raise LookupError_(f"no address found for {pc} {args.number}"
                               f"{args.letter or ''}{' ' + args.addition if args.addition else ''}")
        if len(addrs) > 1 and not (args.letter or args.addition):
            print(f"note: {len(addrs)} addresses match; use --letter/--addition to narrow down",
                  file=sys.stderr)

        results = []
        for addr in addrs:
            vbo = bag_object(addr["adresseerbaarobject_id"])
            for pid in pand_ids(vbo):
                doc = fetch_3dbag(pid)
                results.append((addr, vbo, pid, doc))
                if doc is not None and args.save:
                    os.makedirs(args.save, exist_ok=True)
                    path = os.path.join(args.save, f"pand_{pid}.city.json")
                    with open(path, "w") as f:
                        json.dump(doc, f)
                    print(f"saved {path}", file=sys.stderr)

        if args.json:
            out = [{"address": a, "bag": v, "pand_id": p,
                    "bag3d": building_object(d)[1]["attributes"] if d else None}
                   for a, v, p, d in results]
            json.dump(out, sys.stdout, indent=1)
            print()
        else:
            for r in results:
                print_report(*r)
        return 0 if all(d is not None for *_, d in results) else 2
    except LookupError_ as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
