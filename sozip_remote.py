#!/usr/bin/env python3
"""Random access into a remote Seek-Optimized ZIP (SOZip) and a read-only SQLite/GPKG inside it.

Nothing is extracted: each read fetches only the compressed 32 KB chunk(s) it needs
via HTTP Range requests, using the hidden .sozip.idx chunk index.
Standard library only.

  ./sozip_remote.py info                 # ZIP + SOZip index + SQLite header
  ./sozip_remote.py schema               # list tables/indexes in the GPKG
  ./sozip_remote.py stats                # HTTP requests/bytes after a run (printed always)

Options: --url URL, --local FILE (a downloaded prefix of the zip, used before HTTP),
         --cache DIR (where the 27 MB chunk index is cached).
"""

import argparse
import os
import struct
import sys
import urllib.request
import zlib
from collections import OrderedDict

URL = "https://3dbag.fsn1.your-objectstorage.com/v20250903/3dbag_nl.gpkg.zip"
UA = "sozip-remote/1.0 (python-urllib)"


class RangeSource:
    """Byte-range reader over HTTP, optionally serving a local prefix copy first."""

    def __init__(self, url, local=None):
        self.url, self.requests, self.bytes = url, 0, 0
        self.local = open(local, "rb") if local else None
        self.local_size = os.path.getsize(local) if local else 0
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            self.size = int(r.headers["Content-Length"])

    def read(self, off, n):
        if off + n <= self.local_size:
            self.local.seek(off)
            return self.local.read(n)
        req = urllib.request.Request(self.url, headers={
            "User-Agent": UA, "Range": f"bytes={off}-{off + n - 1}"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
        self.requests += 1
        self.bytes += len(data)
        if len(data) != n:
            raise IOError(f"short read at {off}: {len(data)} of {n}")
        return data


def _zip64_extra(extra, usize, csize, lho):
    q = 0
    while q + 4 <= len(extra):
        tag, ln = struct.unpack("<HH", extra[q:q + 4])
        if tag == 1:
            vals = list(struct.unpack("<" + "Q" * (ln // 8), extra[q + 4:q + 4 + ln]))
            if usize == 0xFFFFFFFF: usize = vals.pop(0)
            if csize == 0xFFFFFFFF: csize = vals.pop(0)
            if lho == 0xFFFFFFFF and vals: lho = vals.pop(0)
        q += 4 + ln
    return usize, csize, lho


class SozipFile:
    """File-like random access to the first (SOZip-indexed) member of a ZIP."""

    def __init__(self, src, cache_dir=None, cache_chunks=4096):
        self.src = src
        tail = src.read(src.size - 65536, 65536)
        base = src.size - len(tail)
        k = tail.rfind(b"PK\x06\x06")                      # zip64 end of central dir
        if k < 0:
            raise ValueError("no zip64 EOCD; not handled")
        cd_off = struct.unpack("<Q", tail[k + 48:k + 56])[0]
        cd = tail[cd_off - base:]
        h = struct.unpack("<IHHHHHHIIIHHHHHII", cd[:46])
        fnl, exl = h[10], h[11]
        self.name = cd[46:46 + fnl].decode()
        self.method = h[4]
        self.usize, self.csize, lho = _zip64_extra(cd[46 + fnl:46 + fnl + exl], h[9], h[8], h[16])
        lh = src.read(lho, 30)
        lfnl, lexl = struct.unpack("<HH", lh[26:30])
        self.data_off = lho + 30 + lfnl + lexl

        # hidden index member follows right after the compressed data
        ih = src.read(self.data_off + self.csize, 30)
        if ih[:4] != b"PK\x03\x04":
            raise ValueError("no SOZip index found after member data")
        ifnl, iexl = struct.unpack("<HH", ih[26:30])
        iname = src.read(self.data_off + self.csize + 30, ifnl).decode()
        if not iname.endswith(".sozip.idx"):
            raise ValueError(f"unexpected member after data: {iname}")
        isize = struct.unpack("<I", ih[22:26])[0]
        idx_off = self.data_off + self.csize + 30 + ifnl + iexl
        hdr = src.read(idx_off, 32)
        ver, skip, self.chunk, offsz, iu, ic = struct.unpack("<IIIIQQ", hdr)
        assert ver == 1 and offsz == 8 and iu == self.usize and ic == self.csize, hdr
        self.nchunks = -(-self.usize // self.chunk)
        cache = os.path.join(cache_dir, iname.lstrip(".") + f".{self.csize}") if cache_dir else None
        if cache and os.path.exists(cache):
            raw = open(cache, "rb").read()
        else:
            raw = src.read(idx_off + 32 + skip, isize - 32 - skip)
            if cache:
                os.makedirs(cache_dir, exist_ok=True)
                open(cache, "wb").write(raw)
        self.offsets = (0,) + struct.unpack(f"<{self.nchunks - 1}Q", raw) + (self.csize,)
        self.idx_name, self.idx_size = iname, isize
        self._cache, self._cache_max = OrderedDict(), cache_chunks

    def _chunks(self, first, last):
        """Return decompressed chunks first..last, fetching missing runs in one request each."""
        out, c = {}, first
        while c <= last:
            if c in self._cache:
                self._cache.move_to_end(c)
                out[c] = self._cache[c]; c += 1; continue
            e = c
            while e + 1 <= last and e + 1 not in self._cache:
                e += 1
            a, b = self.offsets[c], self.offsets[e + 1]
            blob = self.src.read(self.data_off + a, b - a)
            for i in range(c, e + 1):
                piece = blob[self.offsets[i] - a:self.offsets[i + 1] - a]
                d = zlib.decompressobj(-15).decompress(piece)
                out[i] = d
                self._cache[i] = d
                if len(self._cache) > self._cache_max:
                    self._cache.popitem(last=False)
            c = e + 1
        return out

    def read(self, off, n):
        n = min(n, self.usize - off)
        first, last = off // self.chunk, (off + n - 1) // self.chunk
        ch = self._chunks(first, last)
        buf = b"".join(ch[i] for i in range(first, last + 1))
        s = off - first * self.chunk
        return buf[s:s + n]


# ---------------------------------------------------------------- minimal SQLite reader

def varint(b, p):
    v = 0
    for i in range(8):
        c = b[p + i]
        v = (v << 7) | (c & 0x7F)
        if c < 0x80:
            return v, p + i + 1
    return (v << 8) | b[p + 8], p + 9


def decode_record(payload):
    hlen, p = varint(payload, 0)
    types = []
    while p < hlen:
        t, p = varint(payload, p)
        types.append(t)
    vals, q = [], hlen
    for t in types:
        if t == 0: vals.append(None)
        elif 1 <= t <= 6:
            ln = (1, 2, 3, 4, 6, 8)[t - 1]
            vals.append(int.from_bytes(payload[q:q + ln], "big", signed=True)); q += ln
        elif t == 7: vals.append(struct.unpack(">d", payload[q:q + 8])[0]); q += 8
        elif t in (8, 9): vals.append(t - 8)
        elif t >= 12:
            ln = (t - 12) // 2 if t % 2 == 0 else (t - 13) // 2
            raw = payload[q:q + ln]; q += ln
            vals.append(raw if t % 2 == 0 else raw.decode("utf-8", "replace"))
    return vals


class SQLiteReader:
    def __init__(self, f):
        self.f = f
        h = f.read(0, 100)
        if h[:16] != b"SQLite format 3\x00":
            raise ValueError("not an SQLite database")
        ps = struct.unpack(">H", h[16:18])[0]
        self.page_size = 65536 if ps == 1 else ps
        self.reserved = h[20]
        self.usable = self.page_size - self.reserved
        self.npages = struct.unpack(">I", h[28:32])[0]
        self.header = h

    def page(self, n):
        return self.f.read((n - 1) * self.page_size, self.page_size)

    def _payload(self, pg, p, plen):
        U = self.usable
        X = U - 35
        if plen <= X:
            return pg[p:p + plen]
        M = ((U - 12) * 32 // 255) - 23
        K = M + ((plen - M) % (U - 4))
        local = K if K <= X else M
        data = bytearray(pg[p:p + local])
        nxt = struct.unpack(">I", pg[p + local:p + local + 4])[0]
        while nxt and len(data) < plen:
            op = self.page(nxt)
            nxt = struct.unpack(">I", op[:4])[0]
            data += op[4:4 + min(U - 4, plen - len(data))]
        return bytes(data)

    def table_rows(self, root):
        """Yield (rowid, values) for a table b-tree (full scan)."""
        stack = [root]
        while stack:
            n = stack.pop()
            pg = self.page(n)
            o = 100 if n == 1 else 0
            kind = pg[o]
            ncell = struct.unpack(">H", pg[o + 3:o + 5])[0]
            hdr = 8 if kind in (10, 13) else 12
            ptrs = [struct.unpack(">H", pg[o + hdr + 2 * i:o + hdr + 2 * i + 2])[0] for i in range(ncell)]
            if kind == 5:                                   # interior table
                right = struct.unpack(">I", pg[o + 8:o + 12])[0]
                kids = [struct.unpack(">I", pg[c:c + 4])[0] for c in ptrs] + [right]
                stack.extend(reversed(kids))
            elif kind == 13:                                # leaf table
                for c in ptrs:
                    plen, p = varint(pg, c)
                    rowid, p = varint(pg, p)
                    yield rowid, decode_record(self._payload(pg, p, plen))
            else:
                raise ValueError(f"page {n}: not a table b-tree page (type {kind})")

    def row_by_id(self, root, rowid):
        """Binary-search a table b-tree for one rowid; return values or None."""
        n = root
        while True:
            pg = self.page(n)
            o = 100 if n == 1 else 0
            kind = pg[o]
            ncell = struct.unpack(">H", pg[o + 3:o + 5])[0]
            hdr = 8 if kind in (10, 13) else 12
            ptrs = [struct.unpack(">H", pg[o + hdr + 2 * i:o + hdr + 2 * i + 2])[0] for i in range(ncell)]
            if kind == 5:
                nxt = struct.unpack(">I", pg[o + 8:o + 12])[0]
                lo, hi = 0, ncell                       # first cell with key >= rowid
                while lo < hi:
                    mid = (lo + hi) // 2
                    key, _ = varint(pg, ptrs[mid] + 4)
                    if key < rowid: lo = mid + 1
                    else: hi = mid
                if lo < ncell:
                    nxt = struct.unpack(">I", pg[ptrs[lo]:ptrs[lo] + 4])[0]
                n = nxt
            elif kind == 13:
                for c in ptrs:
                    plen, p = varint(pg, c)
                    rid, p = varint(pg, p)
                    if rid == rowid:
                        return decode_record(self._payload(pg, p, plen))
                return None
            else:
                raise ValueError(f"page {n}: not a table b-tree page (type {kind})")

    def rtree_search(self, node_root, minx, miny, maxx, maxy):
        """Yield (id, (minx,maxx,miny,maxy)) from an SQLite R*Tree whose _node table root is given."""
        def node(no):
            v = self.row_by_id(node_root, no)
            return v[1]
        blob = node(1)
        depth = struct.unpack(">H", blob[:2])[0]
        stack = [(blob, depth)]
        while stack:
            blob, d = stack.pop()
            n = struct.unpack(">H", blob[2:4])[0]
            for i in range(n):
                c = blob[4 + 24 * i:4 + 24 * (i + 1)]
                cid = struct.unpack(">q", c[:8])[0]
                x0, x1, y0, y1 = struct.unpack(">4f", c[8:])
                if x1 < minx or x0 > maxx or y1 < miny or y0 > maxy:
                    continue
                if d == 0:
                    yield cid, (x0, x1, y0, y1)
                else:
                    stack.append((node(cid), d - 1))

    def schema(self):
        return [dict(zip(("type", "name", "tbl_name", "rootpage", "sql"), v))
                for _, v in self.table_rows(1)]


SHORT_COLS = {"fid", "identificatie", "b3_bouwlagen", "b3_dak_type", "b3_h_maaiveld",
              "b3_h_nok", "b3_h_dak_max", "b3_opp_grond", "b3_volume_lod22",
              "oorspronkelijkbouwjaar", "b3_kwaliteitsindicator", "geom"}


def table_columns(sql):
    """Column names from a simple CREATE TABLE statement (as written by GDAL)."""
    body = sql[sql.index("(") + 1:sql.rindex(")")]
    cols, depth, cur = [], 0, ""
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            cols.append(cur); cur = ""
        else:
            cur += ch
    cols.append(cur)
    out = []
    for c in cols:
        c = c.strip()
        if not c or c.split()[0].upper() in ("CONSTRAINT", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK"):
            continue
        out.append(c.split()[0].strip('"`[]'))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["info", "schema", "bbox"])
    ap.add_argument("bbox", nargs="*", type=float,
                    help="for bbox: MINX MINY MAXX MAXY in RD New (EPSG:28992)")
    ap.add_argument("--table", default="pand", help="feature table for bbox (default pand)")
    ap.add_argument("--all", action="store_true", help="bbox: print all columns")
    ap.add_argument("--url", default=URL)
    ap.add_argument("--local", help="downloaded prefix of the zip file")
    ap.add_argument("--cache", default=os.path.expanduser("~/.cache/sozip_remote"))
    a = ap.parse_args()
    if a.cmd == "bbox" and len(a.bbox) != 4:
        ap.error("bbox needs MINX MINY MAXX MAXY")

    src = RangeSource(a.url, a.local)
    z = SozipFile(src, a.cache)
    db = SQLiteReader(z)
    if a.cmd == "info":
        print(f"zip size        : {src.size:,} bytes")
        print(f"member          : {z.name}  method={z.method}  "
              f"compressed={z.csize:,}  uncompressed={z.usize:,}")
        print(f"sozip index     : {z.idx_name}  {z.idx_size:,} bytes, "
              f"chunk={z.chunk} B, {z.nchunks:,} chunks")
        print(f"sqlite          : page size {db.page_size}, {db.npages:,} pages, "
              f"app id {db.header[68:72]!r}")
    elif a.cmd == "bbox":
        sch = {r["name"]: r for r in db.schema()}
        node_root = sch[f"rtree_{a.table}_geom_node"]["rootpage"]
        cols = table_columns(sch[a.table]["sql"])
        x0, y0, x1, y1 = a.bbox
        hits = list(db.rtree_search(node_root, x0, y0, x1, y1))
        print(f"{len(hits)} feature(s) in {a.table} intersect bbox")
        for fid, box in hits:
            vals = db.row_by_id(sch[a.table]["rootpage"], fid)
            rec = dict(zip(cols, vals))
            rec["fid"] = fid                                 # INTEGER PRIMARY KEY is stored as NULL
            if isinstance(rec.get("geom"), bytes):
                rec["geom"] = f"<GPKG geometry, {len(rec['geom'])} bytes>"
            print(f"\nfid {fid}  bbox x {box[0]:.1f}-{box[1]:.1f}  y {box[2]:.1f}-{box[3]:.1f}")
            for k, v in rec.items():
                if a.all or k in SHORT_COLS:
                    print(f"  {k:<28} {v}")
    elif a.cmd == "schema":
        for r in db.schema():
            print(f"{r['type']:<8} {r['name']:<45} root={r['rootpage']}")
            if r["sql"] and r["type"] in ("table",):
                print("         " + " ".join(r["sql"].split())[:400])
    print(f"[http: {src.requests} range requests, {src.bytes:,} bytes]", file=sys.stderr)


if __name__ == "__main__":
    main()
