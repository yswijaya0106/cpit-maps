"""Lampiran chat: pengguna mengunggah SHP / Excel / CSV / PDF agar asisten AI
membaca dan menganalisisnya.

Desain:
- Data tabel (Excel/CSV) dan spasial (SHP zip, GeoJSON, KML/KMZ, GPKG) dimuat ke
  tabel sementara di skema PostgreSQL ``unggahan_chat`` (``u_<id>[_<n>]``,
  kolom ``geom geometry(Geometry,4326)`` utk data spasial). Dengan begitu model
  memakai tool ``jalankan_query_sql`` yg sudah ada -- termasuk JOIN spasial
  dgn ``map_layers`` / ``usulan_inpres`` -- dan hasilnya otomatis jadi dataset
  (tabel/grafik/peta/unduhan Excel). Tidak ada mesin analisis kedua.
- PDF: teks per halaman disimpan di disk (.cache/chat_unggahan/<id>.json.gz,
  disk bersama antar worker uvicorn), dibaca model lewat tool
  ``baca_dokumen_lampiran``.
- Registri ``unggahan_chat.daftar``: pemilik, nama berkas, jenis, metadata
  (kolom, contoh baris, jumlah halaman). Lampiran hanya bisa dipakai pemiliknya;
  chat_providers memblokir SQL ke tabel unggahan yg bukan lampiran percakapan itu.
- Kedaluwarsa UMUR_HARI hari: tabel di-DROP, berkas PDF dihapus.
"""
import gzip
import io
import json
import re
import shutil
import tempfile
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fastapi.encoders import jsonable_encoder

from db import db_cursor

SKEMA = "unggahan_chat"
ROOT = Path(__file__).resolve().parent
DIR_PDF = ROOT / ".cache" / "chat_unggahan"
UMUR_HARI = 7
MAKS_BYTE_TOTAL = 50 * 1024 * 1024
MAKS_BYTE_ZIP_TERURAI = 300 * 1024 * 1024
MAKS_BARIS = 200_000
MAKS_KOLOM = 300
MAKS_HALAMAN_PDF = 1500

EXT_TABEL = {".xlsx", ".xlsm", ".xls", ".csv"}
EXT_SPASIAL = {".zip", ".shp", ".geojson", ".json", ".kml", ".kmz", ".gpkg"}
EXT_PDF = {".pdf"}
EXT_SIDECAR = {".dbf", ".shx", ".prj", ".cpg", ".sbn", ".sbx", ".qix", ".fix", ".xml", ".qmd"}
EXT_DITERIMA = EXT_TABEL | EXT_SPASIAL | EXT_PDF | EXT_SIDECAR

_ID_RE = re.compile(r"^[a-f0-9]{12}$")
_NAMA_LAT = ("lat", "latitude", "lintang", "y", "koordinat_lat", "lat_dd")
_NAMA_LON = ("lon", "lng", "long", "longitude", "bujur", "x", "koordinat_lon", "lon_dd")
# kata kunci SQL yg sering jadi nama kolom -> diberi akhiran "_" spy model tak perlu mengutip
_RESERVED = {"order", "group", "user", "desc", "asc", "select", "from", "where", "table", "limit", "offset",
             "end", "case", "when", "default", "check", "column", "primary", "references", "to", "in", "is",
             "and", "or", "not", "null", "all", "any", "as", "on", "by", "having", "union", "geom", "_baris"}

_skema_siap = False


class GalatUnggahan(Exception):
    pass


def id_valid(file_id: str) -> bool:
    return bool(file_id) and bool(_ID_RE.match(str(file_id)))


# ---------------------------------------------------------------------------
# Skema, registri, pembersihan
# ---------------------------------------------------------------------------

def siapkan():
    global _skema_siap
    if _skema_siap:
        return
    with db_cursor() as cur:
        cur.execute(f"CREATE SCHEMA IF NOT EXISTS {SKEMA}")
        cur.execute(
            f"""CREATE TABLE IF NOT EXISTS {SKEMA}.daftar (
                id TEXT PRIMARY KEY,
                pengguna TEXT,
                nama_file TEXT NOT NULL,
                jenis TEXT NOT NULL,          -- tabel | spasial | pdf
                ukuran_byte BIGINT,
                dibuat TIMESTAMPTZ NOT NULL DEFAULT now(),
                meta JSONB NOT NULL DEFAULT '{{}}'::jsonb
            )"""
        )
    _skema_siap = True
    bersihkan_kedaluwarsa()


def _hapus_record(cur, rec: dict):
    for t in (rec.get("meta") or {}).get("tabel", []):
        nama = t.get("nama_tabel")
        if nama and re.fullmatch(r"u_[a-f0-9]{12}(_\d+)?", nama):
            cur.execute(f'DROP TABLE IF EXISTS {SKEMA}."{nama}"')
    p = DIR_PDF / f"{rec['id']}.json.gz"
    try:
        p.unlink()
    except OSError:
        pass
    cur.execute(f"DELETE FROM {SKEMA}.daftar WHERE id = %s", (rec["id"],))


def bersihkan_kedaluwarsa():
    try:
        with db_cursor() as cur:
            cur.execute(f"SELECT id, meta FROM {SKEMA}.daftar WHERE dibuat < now() - interval '{UMUR_HARI} days'")
            for rec in cur.fetchall():
                _hapus_record(cur, rec)
    except Exception as e:  # pembersihan tidak boleh menggagalkan unggahan
        print(f"  [unggahan] pembersihan gagal: {e}")


def hapus(file_id: str, pengguna: Optional[str]) -> bool:
    if not id_valid(file_id):
        return False
    siapkan()
    with db_cursor() as cur:
        cur.execute(f"SELECT id, meta FROM {SKEMA}.daftar WHERE id = %s AND pengguna IS NOT DISTINCT FROM %s",
                    (file_id, pengguna))
        rec = cur.fetchone()
        if not rec:
            return False
        _hapus_record(cur, rec)
    return True


# ---------------------------------------------------------------------------
# Penamaan & tipe kolom
# ---------------------------------------------------------------------------

def _nama_kolom_aman(nama_asli: List[str]) -> List[str]:
    hasil, dipakai = [], set()
    for i, n in enumerate(nama_asli):
        s = str(n if n is not None else "").strip().lower()
        s = re.sub(r"[^0-9a-z]+", "_", s).strip("_")[:50] or f"kolom_{i + 1}"
        if s[0].isdigit():
            s = "k_" + s
        if s in _RESERVED:
            s += "_"
        dasar, k = s, 2
        while s in dipakai:
            s = f"{dasar}_{k}"
            k += 1
        dipakai.add(s)
        hasil.append(s)
    return hasil


def _siapkan_dataframe(df, buang_baris_kosong=True):
    """Buang baris/kolom kosong, ubah kolom teks yg seluruhnya angka jadi numerik,
    tentukan tipe SQL tiap kolom. Return (df, kolom_info). Data spasial: baris
    TIDAK dibuang (urutannya harus tetap sejajar dgn daftar geometri)."""
    import pandas as pd

    if buang_baris_kosong:
        df = df.dropna(how="all")
    df = df.dropna(axis=1, how="all")
    if df.shape[1] > MAKS_KOLOM:
        df = df.iloc[:, :MAKS_KOLOM]
    asli = [str(c) for c in df.columns]
    aman = _nama_kolom_aman(asli)
    df.columns = aman
    info = []
    for a, c in zip(asli, aman):
        s = df[c]
        if s.dtype == object:
            terisi = s.dropna()
            terisi = terisi[terisi.astype(str).str.strip() != ""]
            if len(terisi):
                angka = pd.to_numeric(terisi.astype(str).str.replace(",", ".", regex=False).str.strip(), errors="coerce")
                # hanya kalau SEMUA nilai terisi berupa angka (mis. kolom kode "007" tetap teks: nol di depan)
                nol_depan = terisi.astype(str).str.match(r"^0\d").any()
                if angka.notna().all() and not nol_depan:
                    df[c] = pd.to_numeric(s.astype(str).str.replace(",", ".", regex=False).str.strip()
                                          .replace({"": None, "nan": None, "None": None}), errors="coerce")
                    s = df[c]
        if pd.api.types.is_bool_dtype(s):
            tipe = "boolean"
        elif pd.api.types.is_integer_dtype(s):
            tipe = "bigint"
        elif pd.api.types.is_numeric_dtype(s):
            tipe = "double precision"
        elif pd.api.types.is_datetime64_any_dtype(s):
            tipe = "timestamp"
        else:
            tipe = "text"
        info.append({"nama": c, "asli": a, "tipe": tipe})
    return df, info


def _nilai_sql(v, tipe):
    import math
    if v is None:
        return None
    try:
        import pandas as pd
        if v is pd.NaT or (isinstance(v, float) and math.isnan(v)):
            return None
    except Exception:
        pass
    if tipe == "text":
        s = str(v)
        return s if s.strip() != "" else None
    if tipe == "timestamp":
        return v.to_pydatetime() if hasattr(v, "to_pydatetime") else v
    if tipe == "bigint":
        return int(v)
    if tipe == "double precision":
        return float(v)
    if tipe == "boolean":
        return bool(v)
    return v


def _contoh_baris(df, info, n=3):
    out = []
    for _, r in df.head(n).iterrows():
        baris = {}
        for k in info:
            v = _nilai_sql(r[k["nama"]], k["tipe"])
            if isinstance(v, str) and len(v) > 120:
                v = v[:120] + "…"
            baris[k["nama"]] = v
        out.append(jsonable_encoder(baris))
    return out


def _tulis_tabel(cur, nama_tabel: str, df, info, geom_wkb: Optional[list] = None) -> int:
    kol_def = ", ".join(f'"{k["nama"]}" {k["tipe"]}' for k in info)
    geom_def = ", geom geometry(Geometry, 4326)" if geom_wkb is not None else ""
    cur.execute(f'CREATE TABLE {SKEMA}."{nama_tabel}" (_baris integer{", " + kol_def if kol_def else ""}{geom_def})')
    kolom = ["_baris"] + [k["nama"] for k in info] + (["geom"] if geom_wkb is not None else [])
    kol_sql = ", ".join(f'"{c}"' for c in kolom)
    n = 0
    with cur.copy(f'COPY {SKEMA}."{nama_tabel}" ({kol_sql}) FROM STDIN') as cp:
        for i, row in enumerate(df.itertuples(index=False, name=None)):
            vals = [i + 1] + [_nilai_sql(v, k["tipe"]) for v, k in zip(row, info)]
            if geom_wkb is not None:
                vals.append(geom_wkb[i])
            cp.write_row(vals)
            n += 1
    if geom_wkb is not None:
        cur.execute(f'CREATE INDEX ON {SKEMA}."{nama_tabel}" USING gist (geom)')
    cur.execute(f'ANALYZE {SKEMA}."{nama_tabel}"')
    return n


def _ringkas_geom(cur, nama_tabel: str) -> Optional[dict]:
    cur.execute(
        f'SELECT GeometryType(geom) AS t, count(*) AS n FROM {SKEMA}."{nama_tabel}" '
        "WHERE geom IS NOT NULL GROUP BY 1 ORDER BY 2 DESC"
    )
    jenis = {r["t"]: r["n"] for r in cur.fetchall()}
    if not jenis:
        return None
    cur.execute(f'SELECT ST_XMin(e) x0, ST_YMin(e) y0, ST_XMax(e) x1, ST_YMax(e) y1 '
                f'FROM (SELECT ST_Extent(geom) e FROM {SKEMA}."{nama_tabel}") s')
    b = cur.fetchone()
    return {"jenis": jenis, "bbox_barat_selatan_timur_utara": [round(b["x0"], 5), round(b["y0"], 5),
                                                                round(b["x1"], 5), round(b["y1"], 5)]}


# ---------------------------------------------------------------------------
# Pembaca per jenis
# ---------------------------------------------------------------------------

def _baca_excel(path: Path) -> List[Tuple[str, "object", int]]:
    """Return [(nama_sheet, df, baris_header_1based)]. Header = baris pertama (dari 30 teratas)
    yg isinya paling banyak teks; baris di atasnya (judul laporan) dilewati."""
    import pandas as pd

    ext = path.suffix.lower()
    if ext == ".xls":
        try:
            import xlrd  # noqa: F401
        except ImportError:
            raise GalatUnggahan("Format .xls lama belum didukung server; simpan ulang sebagai .xlsx")
    lembar = pd.read_excel(path, sheet_name=None, header=None, dtype=object)
    hasil = []
    for nama, mentah in lembar.items():
        mentah = mentah.dropna(how="all").dropna(axis=1, how="all")
        if mentah.empty:
            continue
        atas = mentah.head(30)
        maks_isi = atas.notna().sum(axis=1).max()
        baris_header = atas.index[0]
        for idx, r in atas.iterrows():
            isi = r.dropna()
            teks = sum(1 for v in isi if isinstance(v, str))
            if len(isi) >= max(1, 0.5 * maks_isi) and teks >= 0.6 * len(isi):
                baris_header = idx
                break
        kepala = [str(v).strip() if v is not None and str(v) != "nan" else "" for v in mentah.loc[baris_header]]
        df = mentah.loc[mentah.index > baris_header].copy()
        df.columns = kepala
        df = df.infer_objects()
        hasil.append((str(nama), df, int(baris_header) + 1))
    return hasil


def _baca_csv(path: Path):
    import pandas as pd
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return pd.read_csv(path, sep=None, engine="python", encoding=enc, dtype=object)
        except UnicodeDecodeError:
            continue
    raise GalatUnggahan("Encoding CSV tidak dikenali")


def _sumber_spasial(direktori: Path) -> List[Tuple[Path, Optional[str]]]:
    """Semua (berkas, layer) spasial di direktori (rekursif)."""
    import pyogrio
    hasil = []
    for p in sorted(direktori.rglob("*")):
        if not p.is_file() or p.name.startswith(".") or "__MACOSX" in p.parts:
            continue
        ext = p.suffix.lower()
        if ext in (".shp", ".geojson", ".json", ".kml"):
            hasil.append((p, None))
        elif ext == ".gpkg":
            for lyr in pyogrio.list_layers(str(p)):
                hasil.append((p, str(lyr[0])))
    return hasil


def _ekstrak_zip(path: Path, tujuan: Path):
    with zipfile.ZipFile(path) as z:
        total = sum(i.file_size for i in z.infolist())
        if total > MAKS_BYTE_ZIP_TERURAI:
            raise GalatUnggahan("Isi ZIP terlalu besar setelah diekstrak (> 300 MB)")
        for info in z.infolist():
            nama = Path(info.filename)
            if info.is_dir() or nama.is_absolute() or ".." in nama.parts:
                continue
            target = tujuan / nama
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            if target.suffix.lower() in (".zip", ".kmz"):  # ZIP/KMZ bersarang (umum di SITIA)
                sub = target.with_suffix("")
                sub.mkdir(exist_ok=True)
                _ekstrak_zip(target, sub)


def _baca_spasial(path: Path, layer: Optional[str]):
    import geopandas as gpd
    import shapely

    kw = {"engine": "pyogrio"}
    if layer:
        kw["layer"] = layer
    gdf = gpd.read_file(path, **kw)
    catatan = []
    if gdf.crs is None:
        catatan.append("Berkas tanpa sistem koordinat (.prj); diasumsikan WGS84 (EPSG:4326).")
        gdf = gdf.set_crs(4326, allow_override=True)
    elif gdf.crs.to_epsg() != 4326:
        catatan.append(f"Diproyeksikan ulang dari {gdf.crs.to_string()} ke EPSG:4326.")
        gdf = gdf.to_crs(4326)
    geoms = []
    tidak_valid = 0
    for g in gdf.geometry:
        if g is None or g.is_empty:
            geoms.append(None)
            continue
        g = shapely.force_2d(g)
        if not g.is_valid:
            tidak_valid += 1
            g = shapely.make_valid(g)
        geoms.append(shapely.to_wkb(shapely.set_srid(g, 4326), hex=True, include_srid=True))
    if tidak_valid:
        catatan.append(f"{tidak_valid} geometri tidak valid diperbaiki (make_valid).")
    df = gdf.drop(columns=gdf.geometry.name)
    return df, geoms, catatan


def _baca_pdf(data: bytes) -> List[str]:
    try:
        import fitz  # PyMuPDF (lebih baik utk tata letak) bila terpasang
        doc = fitz.open(stream=data, filetype="pdf")
        if doc.page_count > MAKS_HALAMAN_PDF:
            raise GalatUnggahan(f"PDF terlalu panjang (> {MAKS_HALAMAN_PDF} halaman)")
        return [p.get_text() or "" for p in doc]
    except ImportError:
        pass
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            raise GalatUnggahan("PDF terkunci kata sandi")
    if len(reader.pages) > MAKS_HALAMAN_PDF:
        raise GalatUnggahan(f"PDF terlalu panjang (> {MAKS_HALAMAN_PDF} halaman)")
    halaman = []
    for p in reader.pages:
        try:
            halaman.append(p.extract_text() or "")
        except Exception:
            halaman.append("")
    return halaman


# ---------------------------------------------------------------------------
# Proses unggahan
# ---------------------------------------------------------------------------

def _rekam(cur, file_id, pengguna, nama_file, jenis, ukuran, meta):
    cur.execute(
        f"INSERT INTO {SKEMA}.daftar (id, pengguna, nama_file, jenis, ukuran_byte, meta) VALUES (%s,%s,%s,%s,%s,%s)",
        (file_id, pengguna, nama_file, jenis, ukuran, json.dumps(jsonable_encoder(meta), ensure_ascii=False)),
    )


def _tabel_dari_df(cur, file_id, n, df, label, geom=None, catatan=None, baris_header=None) -> dict:
    nama_tabel = f"u_{file_id}" if n == 0 else f"u_{file_id}_{n}"
    if len(df) > MAKS_BARIS:
        raise GalatUnggahan(f"'{label}' punya {len(df):,} baris (maks {MAKS_BARIS:,})")
    df, info = _siapkan_dataframe(df, buang_baris_kosong=geom is None)
    jumlah = _tulis_tabel(cur, nama_tabel, df, info, geom)
    # titik dari kolom lat/lon (Excel/CSV)
    lat_lon = None
    if geom is None:
        nama = {k["nama"]: k for k in info}
        lat = next((c for c in _NAMA_LAT if c in nama and nama[c]["tipe"] in ("double precision", "bigint")), None)
        lon = next((c for c in _NAMA_LON if c in nama and nama[c]["tipe"] in ("double precision", "bigint")), None)
        if lat and lon:
            cur.execute(f'ALTER TABLE {SKEMA}."{nama_tabel}" ADD COLUMN geom geometry(Point, 4326)')
            cur.execute(f'UPDATE {SKEMA}."{nama_tabel}" SET geom = ST_SetSRID(ST_MakePoint("{lon}", "{lat}"), 4326) '
                        f'WHERE "{lat}" BETWEEN -90 AND 90 AND "{lon}" BETWEEN -180 AND 180 '
                        f'AND NOT ("{lat}" = 0 AND "{lon}" = 0)')
            cur.execute(f'CREATE INDEX ON {SKEMA}."{nama_tabel}" USING gist (geom)')
            lat_lon = [lat, lon]
    punya_geom = geom is not None or lat_lon is not None
    t = {
        "nama_tabel": nama_tabel,
        "tabel_sql": f"{SKEMA}.{nama_tabel}",
        "label": label,
        "jumlah_baris": jumlah,
        "kolom": info,
        "contoh_baris": _contoh_baris(df, info),
        "geometri": _ringkas_geom(cur, nama_tabel) if punya_geom else None,
    }
    if lat_lon:
        t["geometri_dari_kolom"] = lat_lon
    if baris_header and baris_header > 1:
        t["baris_header_excel"] = baris_header
    if catatan:
        t["catatan"] = catatan
    return t


def _proses_satu(cur, pengguna, nama_tampil: str, path: Path, ukuran: int, kerja: Path) -> dict:
    file_id = uuid.uuid4().hex[:12]
    ext = path.suffix.lower()
    if ext in EXT_PDF:
        halaman = _baca_pdf(path.read_bytes())
        total = sum(len(h.strip()) for h in halaman)
        DIR_PDF.mkdir(parents=True, exist_ok=True)
        with gzip.open(DIR_PDF / f"{file_id}.json.gz", "wt", encoding="utf-8") as f:
            json.dump({"nama_file": nama_tampil, "halaman": halaman}, f, ensure_ascii=False)
        meta = {"jumlah_halaman": len(halaman), "jumlah_karakter": total,
                "tanpa_teks": total < 40 * max(1, len(halaman)),
                "cuplikan_awal": re.sub(r"\s+", " ", " ".join(halaman[:3]))[:1500]}
        _rekam(cur, file_id, pengguna, nama_tampil, "pdf", ukuran, meta)
        return {"file_id": file_id, "nama_file": nama_tampil, "jenis": "pdf", "meta": meta}

    tabel = []
    if ext in (".xlsx", ".xlsm", ".xls"):
        jenis = "tabel"
        for nama_sheet, df, baris_header in _baca_excel(path):
            tabel.append(_tabel_dari_df(cur, file_id, len(tabel), df, f"sheet '{nama_sheet}'",
                                        baris_header=baris_header))
    elif ext == ".csv":
        jenis = "tabel"
        tabel.append(_tabel_dari_df(cur, file_id, 0, _baca_csv(path), "CSV"))
    else:
        jenis = "spasial"
        if ext in (".zip", ".kmz"):
            dir_zip = kerja / f"zip_{file_id}"
            dir_zip.mkdir()
            _ekstrak_zip(path, dir_zip)
            sumber = _sumber_spasial(dir_zip)
            if not sumber:
                raise GalatUnggahan("ZIP tidak berisi .shp / .geojson / .kml / .gpkg")
        elif ext == ".gpkg":
            import pyogrio
            sumber = [(path, str(l[0])) for l in pyogrio.list_layers(str(path))]
        else:
            sumber = [(path, None)]
        for p, lyr in sumber[:20]:
            df, geom, catatan = _baca_spasial(p, lyr)
            label = f"layer '{lyr}'" if lyr else f"berkas '{p.name}'"
            tabel.append(_tabel_dari_df(cur, file_id, len(tabel), df, label, geom=geom, catatan=catatan))
    if not tabel:
        raise GalatUnggahan("Tidak ada data yang bisa dibaca (sheet/berkas kosong)")
    meta = {"tabel": tabel}
    _rekam(cur, file_id, pengguna, nama_tampil, jenis, ukuran, meta)
    return {"file_id": file_id, "nama_file": nama_tampil, "jenis": jenis, "meta": meta}


def proses(berkas: List[Tuple[str, bytes]], pengguna: Optional[str]) -> List[dict]:
    """berkas: [(nama_file, isi)]. Sidecar SHP (.dbf/.shx/.prj/...) yg diunggah
    bersama .shp digabung dgn .shp sebatang namanya. Return satu hasil per lampiran
    (sukses: file_id/jenis/meta; gagal: nama_file/galat)."""
    total = sum(len(b) for _, b in berkas)
    if total > MAKS_BYTE_TOTAL:
        raise GalatUnggahan(f"Total unggahan {total / 1e6:.1f} MB melebihi batas {MAKS_BYTE_TOTAL // (1024 * 1024)} MB")
    siapkan()
    hasil = []
    with tempfile.TemporaryDirectory(prefix="unggahan_chat_") as tmp:
        kerja = Path(tmp)
        disimpan = []
        for nama, isi in berkas:
            aman = Path(nama or "berkas").name
            ext = Path(aman).suffix.lower()
            if ext not in EXT_DITERIMA:
                hasil.append({"nama_file": aman, "galat": f"Jenis berkas {ext or '(tanpa ekstensi)'} tidak didukung"})
                continue
            p = kerja / aman
            p.write_bytes(isi)
            disimpan.append((aman, p, len(isi)))
        stem_shp = {p.stem.lower() for _, p, _ in disimpan if p.suffix.lower() == ".shp"}
        for aman, p, ukuran in disimpan:
            ext = p.suffix.lower()
            if ext in EXT_SIDECAR:
                if p.stem.lower() not in stem_shp and ext in (".dbf", ".shx", ".prj"):
                    hasil.append({"nama_file": aman, "galat": "Berkas pendamping SHP tanpa .shp-nya; unggah .shp "
                                                             "+ .dbf + .shx + .prj bersamaan, atau satu .zip"})
                continue
            if ext == ".shp" and not (p.with_suffix(".dbf").exists() or p.with_suffix(".DBF").exists()):
                hasil.append({"nama_file": aman, "galat": "SHP tanpa .dbf: unggah .shp/.dbf/.shx/.prj bersamaan atau dalam satu .zip"})
                continue
            try:
                with db_cursor() as cur:  # satu transaksi per lampiran: gagal -> tabelnya ikut batal
                    hasil.append(_proses_satu(cur, pengguna, aman, p, ukuran, kerja))
            except GalatUnggahan as e:
                hasil.append({"nama_file": aman, "galat": str(e)})
            except Exception as e:
                print(f"  [unggahan] gagal memproses {aman}: {e}")
                hasil.append({"nama_file": aman, "galat": f"Gagal membaca berkas: {str(e)[:300]}"})
    return [ringkas_untuk_klien(h) for h in hasil]


def ringkas_untuk_klien(h: dict) -> dict:
    if h.get("galat"):
        return h
    meta = h["meta"]
    if h["jenis"] == "pdf":
        teks = f"{meta['jumlah_halaman']} halaman"
        if meta.get("tanpa_teks"):
            teks += " (hampir tanpa teks: kemungkinan hasil scan)"
    else:
        bagian = []
        for t in meta["tabel"]:
            g = t.get("geometri")
            bagian.append(f"{t['label']}: {t['jumlah_baris']:,} baris, {len(t['kolom'])} kolom"
                          + (f", {'/'.join(g['jenis'])}" if g else ""))
        teks = "; ".join(bagian)
    return {"file_id": h["file_id"], "nama_file": h["nama_file"], "jenis": h["jenis"], "ringkasan": teks}


# ---------------------------------------------------------------------------
# Untuk chat: deskripsi lampiran & akses
# ---------------------------------------------------------------------------

CARA_PAKAI = (
    "Pengguna melampirkan berkas berikut di percakapan ini. Data tabel/spasial SUDAH dimuat ke PostgreSQL "
    "(skema unggahan_chat): analisis dengan jalankan_query_sql memakai nama 'tabel_sql' persis (mis. "
    "SELECT ... FROM unggahan_chat.u_xxx). Kolom geom (SRID 4326) bisa di-JOIN spasial dgn map_layers.geom atau "
    "tabel lain (ST_Intersects, ST_DWithin(geom::geography, ...), ST_Area(geom::geography)/1e6 utk km², "
    "ST_Length(geom::geography)/1000 utk km). Usulan IJD: geometri ada di usulan_inpres.geom_geojson (teks) -> "
    "ST_SetSRID(ST_GeomFromGeoJSON(geom_geojson),4326). Untuk menampilkan di peta pilih kolom "
    "ST_AsGeoJSON(geom) AS geom lalu panggil tampilkan_di_peta pada dataset hasilnya. Nama kolom sudah "
    "disederhanakan; 'asli' = judul kolom di berkas. PDF: baca isinya dengan baca_dokumen_lampiran (per "
    "halaman atau cari kata), kutip nomor halaman saat menyimpulkan. Jangan menebak isi yang belum dibaca."
)


def deskripsi(file_ids: List[str], pengguna: Optional[str]) -> Tuple[List[dict], set, set]:
    """Return (deskripsi utk konteks model, set nama tabel yg boleh di-query, set id PDF)."""
    ids = [i for i in dict.fromkeys(file_ids or []) if id_valid(i)][:10]
    if not ids:
        return [], set(), set()
    siapkan()
    with db_cursor() as cur:
        cur.execute(f"SELECT id, nama_file, jenis, meta, dibuat FROM {SKEMA}.daftar "
                    "WHERE id = ANY(%s) AND pengguna IS NOT DISTINCT FROM %s", (ids, pengguna))
        rows = cur.fetchall()
    desk, tabel, pdf = [], set(), set()
    for r in rows:
        meta = r["meta"] or {}
        d = {"file_id": r["id"], "nama_file": r["nama_file"], "jenis": r["jenis"]}
        if r["jenis"] == "pdf":
            pdf.add(r["id"])
            d.update({k: meta.get(k) for k in ("jumlah_halaman", "tanpa_teks", "cuplikan_awal")})
        else:
            d["tabel"] = []
            for t in meta.get("tabel", []):
                tabel.add(t["nama_tabel"])
                d["tabel"].append({k: t.get(k) for k in ("tabel_sql", "label", "jumlah_baris", "geometri",
                                                         "geometri_dari_kolom", "baris_header_excel", "catatan",
                                                         "contoh_baris")}
                                  | {"kolom": [{"nama": k["nama"], "tipe": k["tipe"], **({"asli": k["asli"]} if k["asli"] != k["nama"] else {})}
                                               for k in t.get("kolom", [])]})
        desk.append(d)
    return desk, tabel, pdf


def baca_pdf(file_id: str, halaman_mulai=None, halaman_akhir=None, cari=None, maks_karakter=14000) -> dict:
    p = DIR_PDF / f"{file_id}.json.gz"
    if not id_valid(file_id) or not p.exists():
        return {"error": "Dokumen lampiran tidak ditemukan atau sudah kedaluwarsa (disimpan 7 hari)."}
    with gzip.open(p, "rt", encoding="utf-8") as f:
        isi = json.load(f)
    halaman = isi["halaman"]
    n = len(halaman)
    if cari:
        kata = [k for k in re.split(r"\s*[,;|]\s*", str(cari)) if k.strip()][:5]
        temuan, total = [], 0
        for i, h in enumerate(halaman, 1):
            for k in kata:
                for m in re.finditer(re.escape(k), h, re.IGNORECASE):
                    a, b = max(0, m.start() - 300), min(len(h), m.end() + 300)
                    potong = re.sub(r"\s+", " ", h[a:b])
                    temuan.append({"halaman": i, "kata": k, "cuplikan": potong})
                    total += len(potong)
                    if total > maks_karakter or len(temuan) >= 40:
                        break
                if total > maks_karakter or len(temuan) >= 40:
                    break
        return {"nama_file": isi["nama_file"], "jumlah_halaman": n, "cari": kata,
                "jumlah_temuan": len(temuan), "temuan": temuan,
                **({"petunjuk": "Tidak ada temuan; coba sinonim/ejaan lain atau baca per halaman."} if not temuan else {})}
    mulai = max(1, int(halaman_mulai or 1))
    akhir = min(n, int(halaman_akhir or mulai + 9))
    keluaran, total, sampai = [], 0, mulai - 1
    for i in range(mulai, akhir + 1):
        t = re.sub(r"[ \t]+", " ", halaman[i - 1]).strip()
        if total + len(t) > maks_karakter and keluaran:
            break
        keluaran.append({"halaman": i, "teks": t[: maks_karakter - total]})
        total += len(t)
        sampai = i
    hasil = {"nama_file": isi["nama_file"], "jumlah_halaman": n, "halaman_dibaca": f"{mulai}-{sampai}",
             "halaman": keluaran}
    if sampai < n:
        hasil["lanjutan"] = f"Masih ada halaman {sampai + 1}-{n}; panggil lagi dgn halaman_mulai={sampai + 1} bila perlu."
    if sum(len(k["teks"]) for k in keluaran) < 40 * len(keluaran):
        hasil["peringatan"] = "Halaman ini nyaris tanpa teks (kemungkinan hasil scan/gambar); isinya tidak bisa dibaca."
    return hasil
