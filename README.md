# bag3d_lookup

Look up [3DBAG](https://3dbag.nl) building data for a Dutch address, by postcode and house number.

```
$ ./bag3d_lookup.py 3707GK 7

Socrateslaan 7, 3707GK Zeist  (gemeente Zeist)
  address object : 0355010000802344   RD POINT(146440 456381)
  BAG            : woonfunctie, Verblijfsobject in gebruik
  pand           : NL.IMBAG.Pand.0355100000721362
  built / status       : 1930 / Pand in gebruik
  floor area (BAG)     : 236 m2 usable, this address
  storeys (est.)       : 3
  roof type            : slanted
  ground level         : 8.75 m NAP
  ridge height         : 19.48 m NAP
  roof 50p/70p/max     : 16.07 / 17.31 / 19.39 m NAP (min 12.41)
  building height      : 10.73 m
  footprint            : 97.35 m2
  roof flat/slanted    : 0.00 / 189.99 m2
  walls outer/shared   : 230.55 / 0.00 m2
  volume LoD1.2/1.3/2.2: 822 / 800 / 710 m3
  point cloud          : ahn5 (2023)
  RMSE LoD2.2          : 0.13 m
  quality flag         : False
  val3dity LoD2.2      : 102 (consecutive points same)
  geometry LoDs        : 0, 1.2, 1.3, 2.2
```

## Requirements

Python 3.8 or later. It uses only the standard library and needs internet access.

## Usage

```
./bag3d_lookup.py POSTCODE NUMBER [--letter L] [--addition T] [--save DIR] [--json]
```

| Option | Meaning |
|---|---|
| `POSTCODE` | e.g. `3707GK`, `"3707 gk"` (spaces and case are ignored) |
| `NUMBER` | house number |
| `--letter` | house letter (*huisletter*), e.g. `A` for 10A |
| `--addition` | house number addition (*huisnummertoevoeging*), e.g. `2` or `bis` |
| `--save DIR` | save each building's CityJSON feature (attributes + 3D geometry) to `DIR/pand_<id>.city.json` |
| `--json` | print address, BAG and 3DBAG attributes as JSON instead of the report |

If a house number has several variants (10, 10A, 10-2, …) and you give no `--letter` or `--addition`, all of them are reported.

Exit codes: `0` OK, `1` lookup failed (bad postcode, address not found, network error), `2` at least one building is not in 3DBAG.

### Examples

```sh
./bag3d_lookup.py 2635GK 47 --save out/
./bag3d_lookup.py 3707GK 7 --json | jq '.[0].bag3d.b3_bouwlagen'
```

## How it works

1. **[PDOK Locatieserver](https://api.pdok.nl/bzk/locatieserver/search/v3_1/ui/)**: postcode + house number → address object id (*verblijfsobject*).
2. **[PDOK BAG WFS](https://service.pdok.nl/lv/bag/wfs/v2_0)**: address object → the building id(s) (*pand*) it lies in, plus usable floor area and use.
3. **[3DBAG 3D API](https://api.3dbag.nl/)**: `collections/pand/items/NL.IMBAG.Pand.<id>` → CityJSON feature with attributes and LoD 1.2 / 1.3 / 2.2 geometry.

Step 2 is needed because a coordinate search hits neighbouring buildings in rows of terraced houses. Only BAG says which building an address belongs to.

## Key fields

In the `--json` output, `bag` holds BAG fields and `bag3d` holds 3DBAG attributes.

| Field | Source | Meaning |
|---|---|---|
| `bag.oppervlakte` | BAG | usable floor area (*gebruiksoppervlakte*, NEN 2580) of **this address**, all floors, m² |
| `bag.gebruiksdoel` | BAG | use, e.g. `woonfunctie` (residential) |
| `bag3d.oorspronkelijkbouwjaar` | BAG | year built |
| `bag3d.b3_bouwlagen` | 3DBAG | number of floors, **estimated** from the building's shape |
| `bag3d.b3_dak_type` | 3DBAG | roof type: `horizontal`, `multiple horizontal`, `slanted` |
| `bag3d.b3_h_maaiveld` | 3DBAG | ground level, m NAP |
| `bag3d.b3_h_nok` | 3DBAG | ridge height, m NAP (null for flat roofs) |
| `bag3d.b3_h_dak_50p` / `_70p` / `_max` / `_min` | 3DBAG | roof height percentiles, m NAP |
| `bag3d.b3_opp_grond` | 3DBAG | ground footprint, m² |
| `bag3d.b3_opp_dak_plat` / `_schuin` | 3DBAG | flat / slanted roof area, m² |
| `bag3d.b3_opp_buitenmuur` / `_scheidingsmuur` | 3DBAG | exterior / shared wall area, m² |
| `bag3d.b3_volume_lod12` / `13` / `22` | 3DBAG | volume per level of detail, m³ |
| `bag3d.b3_pw_bron`, `b3_pw_datum` | 3DBAG | source height scan (AHN) and its year |
| `bag3d.b3_rmse_lod22` | 3DBAG | fit error of the LoD 2.2 model to the height scan, m |
| `bag3d.b3_kwaliteitsindicator` | 3DBAG | overall quality flag |
| `bag3d.b3_val3dity_lod22` | 3DBAG | [val3dity](https://val3dity.readthedocs.io/en/latest/errors/) geometry error codes, `[]` = valid |

Notes:
- Heights are in metres above NAP. The report's *building height* is the ridge (or highest roof point) minus ground level.
- The BAG floor area belongs to the address, not the building. In an apartment block each address has its own area.
- Footprint × floors is a rough gross area only. It is usually 20–30% above the BAG usable area.
- Houseboat and caravan-pitch addresses (*ligplaats*, *standplaats*) have no building and give an error.

## Data and license

- 3DBAG by the 3D geoinformation research group (TU Delft) and 3DGI, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Downloads and web services: <https://3dbag.nl/en/download>.
- BAG and Locatieserver by Kadaster / PDOK, open data (CC0).
