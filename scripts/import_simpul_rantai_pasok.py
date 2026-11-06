"""Simpul rantai pasok komoditas (pilot Sumatera Utara) -> tabel simpul_rantai_pasok
+ overlay bucket "SIMPUL RANTAI PASOK".

Kajian: docs/VfM koridor/kajian_koridor_komoditas_cer_ruas.md, checklist di folder
yang sama. Simpul dipakai mesin rute rantai pasok (rantai_pasok.py): sentra ->
penggilingan -> gudang -> pasar, TPI -> cold storage -> pasar/pelabuhan, kebun ->
PKS -> pelabuhan, dst.

Sumber (digabung, dedup per jenis dalam RADIUS_DEDUP_M):
  1. OpenStreetMap via Overpass. Hasil mentah disimpan di
     docs/VfM koridor/sumber/osm_simpul_<kode>.json supaya bisa diulang tanpa
     Overpass (mis. di staging). --segarkan-osm memaksa unduh ulang.
     Uji 6 Nov 2026 (Sumut): pasar ±134, penggilingan 3, gudang Bulog 2, PKS ±9,
     TPI 1, cold storage 0 -> OSM TIDAK cukup untuk simpul antara.
  2. Layer map_layers yang sudah ada, bila ada di DB: Pasar & Pelabuhan Perikanan
     (LOGISTIK & EKONOMI), PELABUHAN RIPN, Pelabuhan Nasional.
  3. CSV data instansi (opsional, prioritas tertinggi):
     docs/VfM koridor/sumber/simpul_rantai_pasok_tambahan.csv
     kolom: jenis,nama,lat,lon,sumber,keterangan
     jenis harus salah satu kunci JENIS di bawah.

Tidak ada simpul != tidak ada fasilitas: cakupan OSM sangat tidak merata. Setiap
fitur membawa kolom "Sumber"; fitur OSM membawa atribusi ODbL.

Idempotent: DELETE + INSERT untuk provinsi yang diproses (tabel dan bucket).
Restart server / tunggu cache layer setelah rerun.

    python scripts/import_simpul_rantai_pasok.py                 # Sumut
    python scripts/import_simpul_rantai_pasok.py --segarkan-osm
"""
import argparse
import csv
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from psycopg.types.json import Json  # noqa: E402

from db import db_cursor  # noqa: E402

BUCKET = "SIMPUL RANTAI PASOK"
SUMBER_DIR = REPO_ROOT / "docs" / "VfM koridor" / "sumber"
RADIUS_DEDUP_M = 300
# sumber berbeda mencatat pelabuhan/TPI yang sama dgn koordinat yang bisa bergeser > 1 km
RADIUS_DEDUP_JENIS_M = {"pelabuhan": 1500, "tpi": 500}
ATRIBUSI_OSM = "© OpenStreetMap contributors (ODbL)"

# kunci -> (label layer, warna). Warna dipakai lewat properti _warna; legenda di
# maps-overlay.js (SIMPUL_RANTAI_PASOK_WARNA) harus sama.
JENIS = {
    "pasar":            ("Pasar", "#be185d"),
    "penggilingan_padi": ("Penggilingan Padi", "#a16207"),
    "gudang_pangan":    ("Gudang Pangan (Bulog/SRG)", "#7c2d12"),
    "pengering":        ("Pengering Jagung", "#ca8a04"),
    "pabrik_pakan":     ("Pabrik Pakan", "#65a30d"),
    "pks":              ("Pabrik Kelapa Sawit (PKS)", "#15803d"),
    "tpi":              ("TPI / Pelabuhan Perikanan", "#0369a1"),
    "cold_storage":     ("Cold Storage", "#0891b2"),
    "pelabuhan":        ("Pelabuhan Laut", "#1e3a8a"),
}

PROVINSI = {
    # nama provinsi (BATAS PROVINSI) -> kode ISO 3166-2 utk area Overpass
    "Sumatera Utara": "ID-SU",
}

OVERPASS_URL = ["https://overpass-api.de/api/interpreter",
                "https://overpass.kumi.systems/api/interpreter"]
OVERPASS_QUERY = """[out:json][timeout:240];
area["ISO3166-2"="{iso}"]->.a;
(
 nwr["amenity"="marketplace"](area.a);
 nwr["craft"="miller"](area.a);
 nwr["industrial"~"rice_mill|cold_storage|oil_mill|fishing|feed"](area.a);
 nwr["product"~"rice|palm|beras|sawit|feed",i](area.a);
 nwr["building"="cold_storage"](area.a);
 nwr["seamark:type"="harbour"]["harbour:category"="fishing"](area.a);
 nwr["name"~"penggilingan|kilang padi|huller|heller|rice mill|cold storage|pabrik es|gudang bulog|bulog|resi gudang|pabrik kelapa sawit|^(PKS|PMKS) |palm oil mill|pelelangan ikan|pendaratan ikan|^(TPI|PPI|PPN|PPS) |pabrik pakan|feed ?mill|pengering",i](area.a);
);
out center tags;
"""

RE = {k: re.compile(v, re.I) for k, v in {
    "padi": r"penggilingan|kilang padi|huller|heller|rice ?mill|\bRMU\b",
    "bulog": r"(gudang|pergudangan|depot|komplek).*bulog|bulog.*(gudang|depot)|resi gudang",
    "pks": r"^(PKS|PMKS)\b|pabrik kelapa sawit|palm oil (mill|production)|pabrik minyak sawit",
    "bukan": r"loading station|truck scale|timbangan|\bram\b|pom bensin|spbu|nasi|warung|\bTK\b|sekolah",
    "tpi": r"pelelangan ikan|pendaratan ikan|^(TPI|PPI|PPN|PPS)\b|pelabuhan perikanan",
    "cold": r"cold ?storage|pabrik es\b|es balok",
    "pakan": r"pabrik pakan|feed ?mill",
    "pengering": r"pengering",
}.items()}


def klasifikasi_osm(t):
    """tags OSM -> kunci JENIS, atau None. Urutan: yang paling spesifik dulu."""
    nama = t.get("name", "") or ""
    if RE["bukan"].search(nama):
        return None
    ind, prod = t.get("industrial", ""), (t.get("product", "") or "").lower()
    if RE["cold"].search(nama) or ind == "cold_storage" or t.get("building") == "cold_storage":
        return "cold_storage"
    if RE["tpi"].search(nama) or ind == "fishing" or t.get("harbour:category") == "fishing":
        return "tpi"
    if RE["pks"].search(nama) or "palm" in prod or "sawit" in prod:
        return "pks"
    if ind == "oil_mill" and not re.search(r"refin|kilang minyak bumi", nama, re.I):
        return "pks"   # di Sumut oil_mill praktis = pabrik minyak sawit
    if RE["padi"].search(nama) or ind == "rice_mill" or t.get("craft") == "miller" or "rice" in prod or "beras" in prod:
        return "penggilingan_padi"
    if RE["bulog"].search(nama):
        return "gudang_pangan"
    if RE["pakan"].search(nama) or "feed" in ind or "feed" in prod:
        return "pabrik_pakan"
    if RE["pengering"].search(nama):
        return "pengering"
    if t.get("amenity") == "marketplace":
        return "pasar"
    return None


def ambil_osm(iso, segarkan):
    SUMBER_DIR.mkdir(parents=True, exist_ok=True)
    path = SUMBER_DIR / f"osm_simpul_{iso}.json"
    if path.exists() and not segarkan:
        return json.loads(path.read_text(encoding="utf-8")), path
    data = urllib.parse.urlencode({"data": OVERPASS_QUERY.format(iso=iso)}).encode()
    galat = None
    for url in OVERPASS_URL:
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": "cpit-maps-simpul-rantai-pasok"})
            with urllib.request.urlopen(req, timeout=300) as r:
                js = json.loads(r.read().decode("utf-8"))
            path.write_text(json.dumps(js, ensure_ascii=False, indent=0), encoding="utf-8")
            return js, path
        except Exception as e:  # noqa: BLE001 - coba mirror berikutnya
            galat = e
            time.sleep(2)
    raise SystemExit(f"Overpass gagal di semua mirror: {galat}")


def jarak_m(a, b):
    (lon1, lat1), (lon2, lat2) = a, b
    p = math.pi / 180
    h = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742000 * math.asin(math.sqrt(h))


def dari_osm(js):
    out = []
    for e in js.get("elements", []):
        t = e.get("tags", {})
        jenis = klasifikasi_osm(t)
        if not jenis:
            continue
        if e["type"] == "node":
            lon, lat = e.get("lon"), e.get("lat")
        else:
            c = e.get("center") or {}
            lon, lat = c.get("lon"), c.get("lat")
        if lon is None or lat is None:
            continue
        out.append({
            "jenis": jenis, "nama": t.get("name") or None, "lon": lon, "lat": lat,
            "sumber": "OpenStreetMap", "sumber_id": f"{e['type']}/{e['id']}",
            "keterangan": ", ".join(f"{k}={t[k]}" for k in ("amenity", "industrial", "craft", "product", "building")
                                    if k in t) or None,
        })
    return out


# (provinsi bucket, kabupaten bucket atau None = semua, layer atau None = semua, jenis, kolom nama)
LAYER_DB = [
    ("LOGISTIK & EKONOMI", "", "Pasar", "pasar", ("Nama", "NAMOBJ", "Name")),
    ("LOGISTIK & EKONOMI", "", "Pelabuhan Perikanan", "tpi", ("Nama", "NAMOBJ", "Name")),
    ("PELABUHAN RIPN", "", "Pelabuhan Umum (RIPN)", "pelabuhan", ("Nama Pelabuhan", "Nama", "Name")),  # bukan TERSUS/TUKS
    ("PELABUHAN", "", "Pelabuhan Nasional", "pelabuhan", ("Name", "Nama")),
]


def dari_layer_db(cur, provinsi):
    out = []
    for prov_b, kab_b, layer, jenis, kolom in LAYER_DB:
        syarat, par = ["m.provinsi=%s"], [prov_b]
        if kab_b is not None:
            syarat.append("m.kabupaten=%s"); par.append(kab_b)
        if layer is not None:
            syarat.append("m.layer=%s"); par.append(layer)
        nama_expr = "COALESCE(" + ",".join(f"m.attrs->>'{k}'" for k in kolom) + ")"
        cur.execute(
            f"""SELECT {nama_expr} AS nama, m.layer, ST_X(ST_PointOnSurface(m.geom)) AS lon,
                       ST_Y(ST_PointOnSurface(m.geom)) AS lat
                FROM map_layers m
                JOIN map_layers b ON b.provinsi='BATAS PROVINSI' AND b.attrs->>'PROVINSI'=%s
                WHERE {' AND '.join(syarat)} AND GeometryType(m.geom) LIKE '%%POINT%%'
                  AND ST_DWithin(m.geom, b.geom, 0.02)""",
            [provinsi] + par)
        for r in cur.fetchall():
            out.append({"jenis": jenis, "nama": r["nama"], "lon": r["lon"], "lat": r["lat"],
                        "sumber": f"Layer {prov_b} / {r['layer']}", "sumber_id": None, "keterangan": None})
    return out


def dari_csv():
    path = SUMBER_DIR / "simpul_rantai_pasok_tambahan.csv"
    if not path.exists():
        return [], path
    out = []
    with path.open(encoding="utf-8-sig") as f:
        for i, r in enumerate(csv.DictReader(f), start=2):
            if not (r.get("jenis") or "").strip():
                continue
            jenis = r["jenis"].strip()
            if jenis not in JENIS:
                raise SystemExit(f"{path.name} baris {i}: jenis '{jenis}' tidak dikenal ({', '.join(JENIS)})")
            try:
                lat, lon = float(r["lat"]), float(r["lon"])
            except (TypeError, ValueError):
                raise SystemExit(f"{path.name} baris {i}: lat/lon tidak valid")
            out.append({"jenis": jenis, "nama": (r.get("nama") or "").strip() or None, "lon": lon, "lat": lat,
                        "sumber": (r.get("sumber") or "").strip() or "Data instansi (CSV)", "sumber_id": None,
                        "keterangan": (r.get("keterangan") or "").strip() or None})
    return out, path


def dedup(rows):
    """Prioritas: CSV instansi > layer DB > OSM (urutan masuk). Buang titik sejenis dalam radius dedup."""
    hasil = []
    for r in rows:
        rad = RADIUS_DEDUP_JENIS_M.get(r["jenis"], RADIUS_DEDUP_M)
        dup = next((h for h in hasil if h["jenis"] == r["jenis"]
                    and jarak_m((h["lon"], h["lat"]), (r["lon"], r["lat"])) <= rad), None)
        if dup:
            if not dup["nama"] and r["nama"]:
                dup["nama"] = r["nama"]
            dup.setdefault("sumber_lain", []).append(r["sumber"])
            continue
        hasil.append(dict(r))
    return hasil


DDL = """CREATE TABLE IF NOT EXISTS simpul_rantai_pasok (
    id SERIAL PRIMARY KEY,
    provinsi TEXT NOT NULL,
    kode_kabupaten INTEGER,
    kabupaten TEXT,
    jenis TEXT NOT NULL,
    nama TEXT,
    sumber TEXT NOT NULL,
    sumber_id TEXT,
    keterangan TEXT,
    lon DOUBLE PRECISION NOT NULL,
    lat DOUBLE PRECISION NOT NULL,
    geom geometry(Point, 4326) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_simpul_rantai_pasok_geom ON simpul_rantai_pasok USING gist (geom);
CREATE INDEX IF NOT EXISTS idx_simpul_rantai_pasok_prov ON simpul_rantai_pasok (provinsi, jenis);
COMMENT ON TABLE simpul_rantai_pasok IS 'Simpul rantai pasok komoditas (pasar, penggilingan, gudang, PKS, TPI, cold storage, pelabuhan). Diisi scripts/import_simpul_rantai_pasok.py dari OSM + layer DB + CSV instansi. Indikatif: tidak ada titik != tidak ada fasilitas.';
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--provinsi", default="Sumatera Utara", choices=sorted(PROVINSI))
    ap.add_argument("--segarkan-osm", action="store_true", help="unduh ulang dari Overpass")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    js, osm_path = ambil_osm(PROVINSI[a.provinsi], a.segarkan_osm)
    osm = dari_osm(js)
    csv_rows, csv_path = dari_csv()
    with db_cursor() as cur:
        db_rows = dari_layer_db(cur, a.provinsi)
        rows = dedup(csv_rows + db_rows + osm)

        # kab/kota dari poligon BATAS KABUPATEN (kunci BPS, bukan kode sumber)
        cur.execute("""SELECT attrs->>'KABUPATEN_KOTA' AS nama, NULLIF(attrs->>'KODE_KABUPATEN','')::numeric::int AS kode,
                              ST_AsBinary(geom) AS wkb
                       FROM map_layers WHERE provinsi='BATAS KABUPATEN' AND kabupaten=%s""", (a.provinsi,))
        from shapely import wkb as _wkb
        from shapely.geometry import Point
        from shapely.strtree import STRtree
        kab = cur.fetchall()
        geoms = [_wkb.loads(bytes(k["wkb"])) for k in kab]
        tree = STRtree(geoms)
        for r in rows:
            p = Point(r["lon"], r["lat"])
            idx = [i for i in tree.query(p) if geoms[i].covers(p)]
            if not idx:
                i = tree.nearest(p)
                idx = [i] if geoms[i].distance(p) < 0.03 else []
            r["kabupaten"] = kab[idx[0]]["nama"] if idx else None
            r["kode_kabupaten"] = kab[idx[0]]["kode"] if idx else None

        luar = [r for r in rows if r["kabupaten"] is None]
        rows = [r for r in rows if r["kabupaten"] is not None]

        print(f"OSM: {len(osm)} titik terklasifikasi dari {osm_path.relative_to(REPO_ROOT)}")
        print(f"Layer DB: {len(db_rows)} · CSV instansi: {len(csv_rows)}"
              + ("" if csv_path.exists() else f" (tidak ada {csv_path.name})"))
        print(f"Setelah dedup: {len(rows)} simpul di {a.provinsi}"
              f" ({len(luar)} di luar provinsi dibuang)")
        for k, (label, _) in JENIS.items():
            n = sum(1 for r in rows if r["jenis"] == k)
            print(f"  {label:<32} {n:>5}")
        if a.dry_run:
            return

        cur.execute(DDL)
        cur.execute("DELETE FROM simpul_rantai_pasok WHERE provinsi=%s", (a.provinsi,))
        cur.executemany(
            """INSERT INTO simpul_rantai_pasok (provinsi, kode_kabupaten, kabupaten, jenis, nama, sumber,
                   sumber_id, keterangan, lon, lat, geom)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, ST_SetSRID(ST_MakePoint(%s,%s),4326))""",
            [(a.provinsi, r["kode_kabupaten"], r["kabupaten"], r["jenis"], r["nama"], r["sumber"], r["sumber_id"],
              r["keterangan"], r["lon"], r["lat"], r["lon"], r["lat"]) for r in rows])

        cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='map_layers' AND column_name='wilayah_provinsi'")
        ada_wilayah = cur.fetchone() is not None
        cur.execute("DELETE FROM map_layers WHERE provinsi=%s AND kabupaten=%s", (BUCKET, a.provinsi))
        cur.execute("DELETE FROM map_layer_meta WHERE provinsi=%s AND kabupaten=%s", (BUCKET, a.provinsi))
        for k, (label, warna) in JENIS.items():
            sub = [r for r in rows if r["jenis"] == k]
            if not sub:
                continue
            layer = f"{label} (rantai pasok)"   # unik: legenda dipetakan per nama layer (mis. "Pasar" sudah ada)
            nilai = []
            for r in sub:
                attrs = {
                    "Nama": r["nama"] or f"({label}, tanpa nama)", "Jenis simpul": label,
                    "Kabupaten/Kota": r["kabupaten"], "Sumber": r["sumber"],
                    "Sumber lain (duplikat)": "; ".join(r.get("sumber_lain", [])) or None,
                    "ID sumber": r["sumber_id"], "Tag OSM": r["keterangan"] if r["sumber"] == "OpenStreetMap" else None,
                    "Keterangan": None if r["sumber"] == "OpenStreetMap" else r["keterangan"],
                    "Atribusi": ATRIBUSI_OSM if r["sumber"] == "OpenStreetMap" else None,
                    "_warna": warna,
                }
                nilai.append((BUCKET, a.provinsi, layer, Json({x: y for x, y in attrs.items() if y is not None}),
                              r["lon"], r["lat"]))
            kol_w, val_w = (", wilayah_provinsi", ", %s") if ada_wilayah else ("", "")
            cur.executemany(
                f"INSERT INTO map_layers (provinsi, kabupaten, layer, attrs, geom{kol_w}) "
                f"VALUES (%s,%s,%s,%s, ST_SetSRID(ST_MakePoint(%s,%s),4326){val_w})",
                [v + ([a.provinsi],) if ada_wilayah else v for v in nilai])
            cur.execute(
                """INSERT INTO map_layer_meta (provinsi, kabupaten, layer, label, feature_count, size_mb, source_shp)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (provinsi, kabupaten, layer) DO UPDATE SET label=EXCLUDED.label,
                     feature_count=EXCLUDED.feature_count, size_mb=EXCLUDED.size_mb,
                     source_shp=EXCLUDED.source_shp, imported_at=now()""",
                (BUCKET, a.provinsi, layer, label, len(sub), round(len(sub) * 0.0005, 2),
                 "scripts/import_simpul_rantai_pasok.py"))
        print(f"Tertulis: tabel simpul_rantai_pasok + bucket '{BUCKET}' / {a.provinsi}")


if __name__ == "__main__":
    main()
