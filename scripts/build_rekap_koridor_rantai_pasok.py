"""Rekap massal Koridor Komoditas: koridor SITIA mana yang dilalui / TIDAK dilalui rantai
pasok mana pun (pilot Sumut) -> tabel rantai_pasok_rekap_koridor.

Kajian & checklist: docs/VfM koridor/. Untuk tiap komoditas di rantai_pasok.TEMPLAT,
rute dijalankan dari titik wakil (ST_PointOnSurface) SETIAP kecamatan provinsi:
  - komoditas dgn data produksi kecamatan (rantai_pasok.SUMBER_VOLUME: sawit, perikanan):
    hanya kecamatan berproduksi > 0, volume = produksinya (ton/th);
  - komoditas lain (padi): semua kecamatan, TANPA bobot volume (kolom bobot_volume = false).
    Ini batas data, bukan pilihan metode.
  - templat yang belum siap (rantai_pasok.templat_siap: jagung, bawang merah selama simpul antaranya
    kosong) dilewati dan rekap lamanya dihapus.
Per koridor SITIA (ID_KORIDOR): jumlah kecamatan asal yang rutenya melintas, km dilalui
(maks per asal), volume melintas (bila ada bobot). Koridor yang tidak pernah dilalui tetap
ditulis dgn status 'tidak dilalui'.

Idempotent: DELETE + INSERT per (provinsi, komoditas). Waktu: beberapa menit per komoditas.

    python scripts/build_rekap_koridor_rantai_pasok.py                 # semua komoditas
    python scripts/build_rekap_koridor_rantai_pasok.py --komoditas padi
"""
import argparse
import sys
import time
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import rantai_pasok as rp  # noqa: E402
from db import db_cursor  # noqa: E402

DDL = """CREATE TABLE IF NOT EXISTS rantai_pasok_rekap_koridor (
    provinsi TEXT NOT NULL,
    komoditas TEXT NOT NULL,
    id_koridor TEXT NOT NULL,
    no_koridor TEXT,
    nama_koridor TEXT,
    kabupaten TEXT,
    jenis_produksi_koridor TEXT,
    panjang_koridor_km DOUBLE PRECISION,
    status TEXT NOT NULL,
    jumlah_kecamatan_asal INTEGER NOT NULL,
    km_dilalui_maks DOUBLE PRECISION,
    persen_koridor_dipakai_maks DOUBLE PRECISION,
    volume_melintas_ton DOUBLE PRECISION,
    bobot_volume BOOLEAN NOT NULL,
    kecamatan_asal_contoh TEXT,
    asal_dihitung INTEGER NOT NULL,
    dihitung_pada TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (provinsi, komoditas, id_koridor)
);
COMMENT ON TABLE rantai_pasok_rekap_koridor IS 'Rekap Koridor Komoditas (eksperimental): koridor SITIA dilalui/tidak dilalui rute rantai pasok dari tiap kecamatan. scripts/build_rekap_koridor_rantai_pasok.py';
"""


def titik_kecamatan(provinsi):
    with db_cursor() as cur:
        cur.execute("""SELECT attrs->>'KECAMATAN' AS kec, layer AS kab,
                              NULLIF(attrs->>'KODE_KECAMATAN','')::numeric::bigint AS kode,
                              ST_X(ST_PointOnSurface(geom)) AS lon, ST_Y(ST_PointOnSurface(geom)) AS lat
                       FROM map_layers WHERE provinsi='BATAS KECAMATAN' AND kabupaten ILIKE %s""", (provinsi,))
        return cur.fetchall()


def volume_per_kecamatan(komoditas, kode_list):
    src = rp.SUMBER_VOLUME.get(komoditas)
    if not src:
        return None
    out = {}
    with db_cursor() as cur:
        for kode in kode_list:
            if not kode:
                continue
            cur.execute(src[1], (kode,))
            r = cur.fetchone()
            if r and 0 < float(r["v"]) <= rp.VOLUME_OUTLIER_TON:
                out[kode] = float(r["v"])
    return out


def rekap(provinsi, komoditas, kec_rows):
    g = rp.graf(provinsi)
    fitur = g["fitur"]
    kor_info, kor_panjang = {}, defaultdict(float)
    for f in fitur:
        if f["sitia"] and f["id_koridor"]:
            kid = str(int(float(f["id_koridor"])))
            kor_panjang[kid] += f["panjang_km"]
            kor_info.setdefault(kid, f)

    vol = volume_per_kecamatan(komoditas, [k["kode"] for k in kec_rows])
    asal = [k for k in kec_rows if vol is None or k["kode"] in vol]
    agg = defaultdict(lambda: {"n": 0, "km": 0.0, "vol": 0.0, "kec": []})
    t0 = time.time()
    for i, k in enumerate(asal, start=1):
        v = vol.get(k["kode"]) if vol is not None else None
        try:
            h = rp.rute(provinsi, komoditas, k["lon"], k["lat"], volume_ton=v, volume_otomatis=False, ringkas=True)
        except Exception as e:  # noqa: BLE001 - satu kecamatan gagal tidak menggagalkan rekap
            print(f"  ! {k['kec']}: {e}")
            continue
        km_kor = defaultdict(float)
        vol_kor = {}
        for r in h["ruas"]:
            if r["id_koridor"]:
                kid = str(int(float(r["id_koridor"])))
                km_kor[kid] += r["km_dilalui"]
                if r["volume_melintas_ton"] is not None:
                    vol_kor[kid] = max(vol_kor.get(kid, 0.0), r["volume_melintas_ton"])
        for kid, km in km_kor.items():
            a = agg[kid]
            a["n"] += 1
            a["km"] = max(a["km"], km)
            a["vol"] += vol_kor.get(kid, 0.0)
            if len(a["kec"]) < 5:
                a["kec"].append(k["kec"])
        if i % 50 == 0:
            print(f"  {komoditas}: {i}/{len(asal)} asal ({time.time() - t0:.0f} dtk)")

    rows = []
    for kid, f in kor_info.items():
        a = agg.get(kid)
        L = kor_panjang[kid]
        rows.append((
            provinsi, komoditas, kid, f["no_koridor"], f["nama_koridor"], f["kabupaten"], f["jenis_prod"], round(L, 3),
            "dilalui" if a else "tidak dilalui", a["n"] if a else 0,
            round(a["km"], 3) if a else None,
            round(min(100.0, 100 * a["km"] / L), 1) if (a and L) else None,
            round(a["vol"], 2) if (a and vol is not None) else None,
            vol is not None, ", ".join(a["kec"]) if a else None, len(asal),
        ))
    with db_cursor() as cur:
        cur.execute(DDL)
        cur.execute("DELETE FROM rantai_pasok_rekap_koridor WHERE provinsi=%s AND komoditas=%s", (provinsi, komoditas))
        cur.executemany(
            """INSERT INTO rantai_pasok_rekap_koridor (provinsi, komoditas, id_koridor, no_koridor, nama_koridor,
                   kabupaten, jenis_produksi_koridor, panjang_koridor_km, status, jumlah_kecamatan_asal,
                   km_dilalui_maks, persen_koridor_dipakai_maks, volume_melintas_ton, bobot_volume,
                   kecamatan_asal_contoh, asal_dihitung)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", rows)
    n_dil = sum(1 for r in rows if r[8] == "dilalui")
    print(f"{komoditas}: {len(asal)} kecamatan asal{' (berbobot produksi)' if vol is not None else ' (tanpa bobot)'}, "
          f"{n_dil}/{len(rows)} koridor dilalui, {time.time() - t0:.0f} dtk")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--provinsi", default="Sumatera Utara", choices=sorted(rp.PROVINSI_PILOT))
    ap.add_argument("--komoditas", action="append", choices=sorted(rp.TEMPLAT))
    a = ap.parse_args()
    kec = titik_kecamatan(a.provinsi)
    print(f"{len(kec)} kecamatan di {a.provinsi}")
    g = rp.graf(a.provinsi)
    jenis_ada = {s["jenis"] for s in g["simpul"] if s["node"] is not None}
    for kom in a.komoditas or list(rp.TEMPLAT):
        siap, kosong = rp.templat_siap(jenis_ada, kom)
        if not siap:
            # templat nonaktif (kajian §7 S5): hapus rekap lama supaya angka menyesatkan tidak tertinggal
            with db_cursor() as cur:
                cur.execute("SELECT to_regclass('rantai_pasok_rekap_koridor') IS NOT NULL AS ada")
                if cur.fetchone()["ada"]:
                    cur.execute("DELETE FROM rantai_pasok_rekap_koridor WHERE provinsi=%s AND komoditas=%s",
                                (a.provinsi, kom))
            print(f"{kom}: dilewati, simpul belum ada ({', '.join(kosong)})")
            continue
        rekap(a.provinsi, kom, kec)


if __name__ == "__main__":
    main()
