"""Rute rantai pasok komoditas (koridor komoditas), pilot Sumatera Utara.

Kajian & checklist: docs/VfM koridor/. Alur: komoditas -> templat rantai pasok
(TEMPLAT) -> dari titik asal dicari simpul tiap tahap yang terdekat MENURUT
JARINGAN JALAN -> rute digambar -> tiap potongan rute ditandai:

  sitia       : ruas koridor SITIA (layer PETA KORIDOR, atau jalan lain yang
                berimpit <= SITIA_RADIUS_M dengan ruas PETA KORIDOR). Punya data
                kondisi B/S/RR/RB + biaya -> bisa dihitung CER per ruas.
  jalan_lain  : ada di data jalan (nasional/provinsi/tol/kab-kota) tapi BUKAN
                koridor SITIA. Kondisi hanya untuk jalan nasional (IRI) dan
                sebagian jalan kab (kolom KON_*).
  tanpa_data  : celah jaringan / akses dari titik ke jalan terdekat, digambar
                garis lurus. Ada jalan sungguhan atau tidak, data kita tidak punya.

Graf dibangun dari map_layers (tanpa pgRouting / scipy, supaya staging tidak
butuh dependensi baru): titik dibulatkan ke grid NODE_GRID, persimpangan tanpa
vertex bersama disambung bila <= SAMBUNG_SILANG_M, ujung ruas buntu disambung ke
jalan lain <= SAMBUNG_UJUNG_M, komponen yang terpisah disambung ke komponen
utama dengan penghubung "tanpa data" <= PENGHUBUNG_MAKS_KM. Model kecepatan
sederhana per kelas jalan (KECEPATAN_KMJ), bukan waktu tempuh terukur.
"""
import heapq
from array import array
import math
import re
import time
from collections import defaultdict

from shapely import wkb as _wkb
from shapely.geometry import Point
from shapely.strtree import STRtree

from db import db_cursor
from shared_cache import SharedCache

NODE_GRID = 5e-5               # ~5,5 m
SAMBUNG_SILANG_M = 20
SAMBUNG_UJUNG_M = 80
PENGHUBUNG_MAKS_KM = 15
SITIA_RADIUS_M = 30
KOMPONEN_MIN_SNAP = 100       # node; komponen lebih kecil tidak dipakai sbg titik snap
SNAP_SEL = 0.01               # derajat (~1,1 km); grid hash utk snap titik -> node terdekat
SNAP_TANPA_DATA_M = 100       # akses titik->jalan di atas ini dilaporkan "tanpa data"
KECEPATAN_KMJ = {"tol": 70, "nasional": 45, "provinsi": 35, "kabupaten": 25, "lain": 15, "tanpa_data": 10}
KELAS_LABEL = {"tol": "Jalan Tol", "nasional": "Jalan Nasional", "provinsi": "Jalan Provinsi",
               "kabupaten": "Jalan Kabupaten/Kota", "lain": "Jalan lain/desa", "tanpa_data": "Tanpa data jalan"}

PROVINSI_PILOT = {"Sumatera Utara": "SUMATERA UTARA"}   # nama BATAS PROVINSI -> bucket map_layers

# Layer non-jalan di bucket kabupaten (RBI menyimpan sungai/rel/dll di bucket yang sama).
_BUKAN_JALAN = re.compile(r"SUNGAI|RIVER|\bREL\b|KERETA|BATAS|PANTAI|KONTUR|CONTOUR|IRIGASI|SALURAN|LISTRIK|PIPA"
                          r"|ALUR|PELAYARAN|DANAU|KANAL", re.I)

# ---------------------------------------------------------------------------
# Templat rantai pasok. Data, bukan logika: ubah di sini tanpa menyentuh mesin.
# Deck 20261105 slide #3 (simpul bersifat ilustratif, perlu konfirmasi Kementan/KKP).
# jenis = kunci JENIS di scripts/import_simpul_rantai_pasok.py; k = jumlah cabang
# (OD multi-tujuan); maks_jam = batas waktu tempuh model per tahap.
# ---------------------------------------------------------------------------
TEMPLAT = {
    "padi": {
        "label": "Padi", "harga_rp_per_kg": 7500, "asal": "Sawah / sentra padi",
        "tahap": [
            {"label": "Penggilingan padi", "jenis": ["penggilingan_padi"], "k": 2, "maks_jam": 3},
            {"label": "Gudang pangan (Bulog)", "jenis": ["gudang_pangan"], "k": 1, "maks_jam": 5},
            {"label": "Pasar", "jenis": ["pasar"], "k": 2, "maks_jam": 3},
        ]},
    "perikanan": {
        "label": "Perikanan", "harga_rp_per_kg": 29189, "asal": "Sentra / kampung nelayan",
        "tahap": [
            {"label": "TPI / pelabuhan perikanan", "jenis": ["tpi"], "k": 1, "maks_jam": 3},
            {"label": "Cold storage", "jenis": ["cold_storage"], "k": 1, "maks_jam": 3},
            {"label": "Pasar / pelabuhan (kapal)", "jenis": ["pasar", "pelabuhan"], "k": 2, "maks_jam": 4},
        ]},
    "kelapa_sawit": {
        "label": "Kelapa sawit", "harga_rp_per_kg": 2359, "asal": "Kebun sawit",
        "tahap": [
            {"label": "Pabrik kelapa sawit (TBS <= 24 jam)", "jenis": ["pks"], "k": 2, "maks_jam": 4},
            {"label": "Pelabuhan (CPO)", "jenis": ["pelabuhan"], "k": 1, "maks_jam": 10},
        ]},
    "jagung": {
        "label": "Jagung", "harga_rp_per_kg": 6069, "asal": "Sentra jagung",
        "tahap": [
            {"label": "Pengering", "jenis": ["pengering"], "k": 1, "maks_jam": 3},
            {"label": "Pabrik pakan", "jenis": ["pabrik_pakan"], "k": 1, "maks_jam": 6},
            {"label": "Pasar", "jenis": ["pasar"], "k": 2, "maks_jam": 3},
        ]},
    "bawang_merah": {
        "label": "Bawang merah", "harga_rp_per_kg": 35142, "asal": "Sentra bawang merah",
        "tahap": [
            {"label": "Gudang dingin (cold storage)", "jenis": ["cold_storage"], "k": 1, "maks_jam": 4},
            {"label": "Pasar induk", "jenis": ["pasar"], "k": 2, "maks_jam": 4},
        ]},
}

# harga_rp_per_kg: sheet "price" VfM-koridor-kirim bappenas.xlsx (harga tingkat petani, sama dgn CER AWP-1).

# JENIS_PROD (PETA KORIDOR / VfM "Jenis Produksi") -> kunci TEMPLAT
_KOMODITAS_DARI_PROD = [
    (re.compile(r"padi|beras|sawah", re.I), "padi"),
    (re.compile(r"sawit", re.I), "kelapa_sawit"),
    (re.compile(r"ikan|perikanan|udang|tambak", re.I), "perikanan"),
    (re.compile(r"jagung", re.I), "jagung"),
    (re.compile(r"bawang", re.I), "bawang_merah"),
]


# Volume otomatis dari data produksi kecamatan tempat titik asal. Hanya komoditas yang datanya
# layak (6 Nov 2026): sawit per komoditas, perikanan per kecamatan. Padi TIDAK: kolom
# pertanian_produksi_ton bermedian ~106 ton/kec di Sumut, terlalu kecil utk padi -> isi manual.
SUMBER_VOLUME = {
    "kelapa_sawit": ("bps_kecamatan_produksi_komoditas (Kelapa Sawit)",
                     """SELECT tahun, MAX(produksi_ton) AS v FROM bps_kecamatan_produksi_komoditas
                        WHERE kode_kecamatan=%s AND jenis_tanaman ~* 'sawit|oil palm' AND produksi_ton > 0
                        GROUP BY tahun ORDER BY tahun DESC LIMIT 1"""),
    "perikanan": ("bps_kecamatan_potensi_tematik (perikanan_produksi_ton)",
                  """SELECT tahun, MAX(perikanan_produksi_ton) AS v FROM bps_kecamatan_potensi_tematik
                     WHERE kode_kecamatan=%s AND perikanan_produksi_ton > 0
                     GROUP BY tahun ORDER BY tahun DESC LIMIT 1"""),
}
VOLUME_OUTLIER_TON = 1_000_000   # = IJD_OUTLIER_PRODUKSI_AMBANG di app.py (bug skala parser Dalam Angka)


def volume_kecamatan(komoditas, lon, lat):
    """Kecamatan (poligon BATAS KECAMATAN) tempat titik asal + produksinya bila tersedia."""
    with db_cursor() as cur:
        cur.execute("""SELECT attrs->>'KECAMATAN' AS kec, attrs->>'KABUPATEN_KOTA' AS kab,
                              NULLIF(attrs->>'KODE_KECAMATAN','')::numeric::bigint AS kode
                       FROM map_layers WHERE provinsi='BATAS KECAMATAN'
                         AND ST_Intersects(geom, ST_SetSRID(ST_MakePoint(%s,%s),4326)) LIMIT 1""", (lon, lat))
        k = cur.fetchone()
        if not k:
            return None
        out = {"kecamatan": k["kec"], "kabupaten": k["kab"], "kode_kecamatan": k["kode"], "volume_ton": None,
               "tahun": None, "sumber": None, "catatan": None}
        src = SUMBER_VOLUME.get(komoditas)
        if not src:
            out["catatan"] = "Tidak ada data produksi kecamatan yang layak untuk komoditas ini; isi volume manual."
            return out
        if not k["kode"]:
            out["catatan"] = "Poligon kecamatan tanpa kode BPS; volume tidak bisa dicari."
            return out
        cur.execute(src[1], (k["kode"],))
        r = cur.fetchone()
        out["sumber"] = src[0]
        if not r:
            out["catatan"] = "Kecamatan ini tidak punya angka produksi di sumber (kosong, bukan berarti nol)."
        elif float(r["v"]) > VOLUME_OUTLIER_TON:
            out["catatan"] = f"Angka sumber {float(r['v']):,.0f} ton di atas ambang outlier; tidak dipakai."
        else:
            out["volume_ton"], out["tahun"] = float(r["v"]), r["tahun"]
        return out


def komoditas_dari_jenis_prod(teks):
    for rx, k in _KOMODITAS_DARI_PROD:
        if teks and rx.search(str(teks)):
            return k
    return None


def _m_per_derajat(lat):
    return 111320.0 * math.cos(math.radians(lat)), 110540.0


def _jarak_m(x1, y1, x2, y2):
    mx, my = _m_per_derajat((y1 + y2) / 2)
    return math.hypot((x2 - x1) * mx, (y2 - y1) * my)


def _kelas(bucket, layer, attrs):
    if bucket == "JALAN TOL":
        return "tol"
    if bucket == "JALAN NASIONAL":
        return "nasional"
    if bucket == "JALAN PROVINSI":
        return "provinsi"
    st = " ".join(str(attrs.get(k) or "") for k in ("STATUS_JAL", "STATUS", "Status", "STS_JALAN", "KLS_JALAN")).lower()
    if "tol" in st:
        return "tol"
    if "nasional" in st or st.strip() == "n":
        return "nasional"
    if "provinsi" in st or st.strip() == "p":
        return "provinsi"
    fungsi = " ".join(str(attrs.get(k) or "") for k in ("FUNGSI", "REMARK", "NAMOBJ")).lower()
    if re.search(r"setapak|lingkungan|jalan lain|jling|desa", fungsi):
        return "lain"
    return "kabupaten"


_KOLOM_NAMA = ("NAMA_RUAS", "LINK_NAME", "RUAS", "NM_RUAS", "NAMA_JALAN", "Nama_Ruas", "NAMRJL", "NAMOBJ",
               "Nama", "NAMA", "nama", "Name", "REMARK")


def _nama_ruas(attrs):
    for k in _KOLOM_NAMA:
        v = attrs.get(k)
        if v not in (None, "", "-", "---"):
            return str(v)
    return None


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _kondisi_km(attrs):
    """(baik, sedang, rusak ringan, rusak berat) km ruas PETA KORIDOR (SITIA), atau None.
    Hanya ruas SITIA: IRCIP mendanai ruas yang diusulkan, jadi CER per ruas hanya untuk mereka
    (kajian §7, S4). Ruas lain dilaporkan sebagai kandidat usulan baru."""
    v = [_f(attrs.get(k)) for k in ("BAIK", "SEDANG", "RUSAK_RING", "RUSAK_BERA")]
    if all(x is None for x in v):
        return None
    v = [max(x or 0.0, 0.0) for x in v]
    return tuple(v) if sum(v) > 0 else None


def _versi_data(cur, provinsi):
    cur.execute(
        """SELECT COALESCE(MAX(imported_at)::text,'-') AS v, COUNT(*) AS n FROM map_layer_meta
           WHERE provinsi IN ('JALAN NASIONAL','JALAN PROVINSI','JALAN TOL', %s)""",
        (PROVINSI_PILOT[provinsi],))
    r = cur.fetchone()
    cur.execute("SELECT COUNT(*) AS n, COALESCE(MAX(id),0) AS m FROM simpul_rantai_pasok WHERE provinsi=%s", (provinsi,))
    s = cur.fetchone()
    return f"{r['v']}|{r['n']}|{s['n']}|{s['m']}"


def _komponen(adj):
    komp, ukuran = [-1] * len(adj), []
    for s in range(len(adj)):
        if komp[s] != -1:
            continue
        c = len(ukuran); komp[s] = c; st = [s]; n = 0
        while st:
            x = st.pop(); n += 1
            for y, _ in adj[x]:
                if komp[y] == -1:
                    komp[y] = c; st.append(y)
        ukuran.append(n)
    return komp, ukuran


def _grid_snap(idx, nx_, ny_):
    """Grid hash sel SNAP_SEL -> array node. Pengganti STRtree Point (±286 rb objek GEOS per worker)."""
    sel = defaultdict(list)
    for i in idx:
        sel[(int(nx_[i] // SNAP_SEL), int(ny_[i] // SNAP_SEL))].append(i)
    return {k: array("i", v) for k, v in sel.items()}


def _cari_snap(grid, nx_, ny_, lon, lat, maks_sel=500):
    """Node terdekat (meter) dari grid; cincin sel diperluas sampai tak mungkin ada yang lebih dekat."""
    cx, cy = int(lon // SNAP_SEL), int(lat // SNAP_SEL)
    m_sel = SNAP_SEL * _m_per_derajat(lat)[0]      # lebar sel tersempit (arah bujur), meter
    best, bd = None, math.inf
    for r in range(maks_sel + 1):
        for dx in range(-r, r + 1):
            for dy in ((-r, r) if abs(dx) != r else range(-r, r + 1)):
                for j in grid.get((cx + dx, cy + dy), ()):
                    d = _jarak_m(lon, lat, nx_[j], ny_[j])
                    if d < bd:
                        best, bd = j, d
        if best is not None and bd <= r * m_sel:
            break
    return best, bd


def _csr(adj):
    """Daftar ketetanggaan -> CSR (offset, tetangga, id tepi) dalam array int: ±141 MB -> ±6 MB."""
    off, nbr, eid = array("i", [0]), array("i"), array("i")
    for a in adj:
        for v, e in a:
            nbr.append(v); eid.append(e)
        off.append(len(nbr))
    return off, nbr, eid


# ---------------------------------------------------------------------------
# Pembangunan graf
# ---------------------------------------------------------------------------
def _ambil_fitur(cur, provinsi):
    bucket = PROVINSI_PILOT[provinsi]
    cur.execute(
        """WITH b AS (SELECT ST_Buffer(geom, 0.05) AS g FROM map_layers
                      WHERE provinsi='BATAS PROVINSI' AND attrs->>'PROVINSI'=%s LIMIT 1)
           SELECT m.id, m.provinsi AS bucket, m.layer, m.attrs,
                  ST_AsBinary(ST_Segmentize(ST_SimplifyPreserveTopology(ST_Force2D(m.geom), 0.00008)::geography,
                                            120)::geometry) AS wkb
           FROM map_layers m, b
           WHERE GeometryType(m.geom) IN ('LINESTRING','MULTILINESTRING')
             AND m.geom && b.g AND ST_Intersects(m.geom, b.g)
             AND ((m.provinsi='JALAN NASIONAL' AND m.layer='Jalan Nasional')
                  OR m.provinsi IN ('JALAN PROVINSI','JALAN TOL')
                  OR m.provinsi=%s)""",
        (provinsi, bucket))
    out = []
    for r in cur.fetchall():
        if r["bucket"] == bucket and _BUKAN_JALAN.search(r["layer"] or ""):
            continue
        out.append(r)
    return out


def bangun_graf(provinsi):
    t0 = time.time()
    with db_cursor() as cur:
        fitur_rows = _ambil_fitur(cur, provinsi)
        cur.execute("""SELECT id, jenis, nama, kabupaten, sumber, lon, lat FROM simpul_rantai_pasok
                       WHERE provinsi=%s ORDER BY id""", (provinsi,))
        simpul = cur.fetchall()

    fitur = []          # info per fitur jalan
    koridor_geom, koridor_idx = [], []
    node_id, nx_, ny_, node_fitur = {}, [], [], []
    eu, ev, elen, efit = [], [], [], []

    def node(x, y, f):
        key = (round(x / NODE_GRID), round(y / NODE_GRID))
        i = node_id.get(key)
        if i is None:
            i = node_id[key] = len(nx_)
            nx_.append(key[0] * NODE_GRID); ny_.append(key[1] * NODE_GRID); node_fitur.append(f)
        return i

    for r in fitur_rows:
        a = r["attrs"] or {}
        g = _wkb.loads(bytes(r["wkb"]))
        lines = list(g.geoms) if g.geom_type == "MultiLineString" else [g]
        fi = len(fitur)
        sitia = r["layer"] == "PETA KORIDOR"
        fitur.append({
            "map_layer_id": r["id"], "bucket": r["bucket"], "layer": r["layer"],
            "kelas": _kelas(r["bucket"], r["layer"], a), "nama": _nama_ruas(a), "sitia": sitia,
            "id_koridor": a.get("ID_KORIDOR") if sitia else None,
            "no_koridor": a.get("NO_KORIDOR") if sitia else None,
            "nama_koridor": a.get("NAMA_KORID") if sitia else None,
            "id_ruas": a.get("ID_RUAS") if sitia else (a.get("LINKID") or a.get("KD_INF")),
            "status": a.get("STATUS_JAL") if sitia else None,
            "jenis_prod": a.get("JENIS_PROD") if sitia else None,
            "kabupaten": a.get("KABUPATEN_") if sitia else None,
            "kondisi_km": _kondisi_km(a) if sitia else None,
            "biaya_pemda_m": _f(a.get("BIAYA_RP_M")) if sitia else None,
        })
        if sitia:
            koridor_geom.append(g); koridor_idx.append(fi)
        for ln in lines:
            cs = list(ln.coords)
            prev = None
            for x, y in cs:
                n = node(x, y, fi)
                if prev is not None and n != prev:
                    eu.append(prev); ev.append(n)
                    elen.append(_jarak_m(nx_[prev], ny_[prev], nx_[n], ny_[n])); efit.append(fi)
                prev = n

    N = len(nx_)
    deg = [0] * N
    for u, v in zip(eu, ev):
        deg[u] += 1; deg[v] += 1

    # grid hash untuk sambungan persimpangan & ujung buntu
    def sambung(radius_m, hanya_ujung):
        sel = radius_m / 111000.0
        grid = defaultdict(list)
        for i in range(N):
            grid[(int(nx_[i] // sel), int(ny_[i] // sel))].append(i)
        tambah = 0
        for i in range(N):
            if hanya_ujung and deg[i] != 1:
                continue
            cx, cy = int(nx_[i] // sel), int(ny_[i] // sel)
            best, bd = None, radius_m
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j in grid.get((cx + dx, cy + dy), ()):
                        if j == i or node_fitur[j] == node_fitur[i]:
                            continue
                        d = _jarak_m(nx_[i], ny_[i], nx_[j], ny_[j])
                        if d <= bd:
                            if hanya_ujung:
                                best, bd = j, d
                            elif i < j:
                                eu.append(i); ev.append(j); elen.append(d); efit.append(node_fitur[i]); tambah += 1
            if hanya_ujung and best is not None:
                eu.append(i); ev.append(best); elen.append(bd); efit.append(node_fitur[i]); tambah += 1
        return tambah

    n_silang = sambung(SAMBUNG_SILANG_M, False)
    n_ujung = sambung(SAMBUNG_UJUNG_M, True)

    # komponen terhubung
    adj = [[] for _ in range(N)]
    for e, (u, v) in enumerate(zip(eu, ev)):
        adj[u].append((v, e)); adj[v].append((u, e))
    komp, ukuran = _komponen(adj)
    utama = max(range(len(ukuran)), key=ukuran.__getitem__) if ukuran else -1

    # penghubung "tanpa data": tiap komponen kecil -> titik terdekat komponen utama
    TANPA = -1
    idx_utama = [i for i in range(N) if komp[i] == utama]
    tree_utama = STRtree([Point(nx_[i], ny_[i]) for i in idx_utama]) if idx_utama else None
    per_komp = defaultdict(list)
    for i in range(N):
        if komp[i] != utama:
            per_komp[komp[i]].append(i)
    n_penghubung = 0
    if tree_utama is not None:
        for c, anggota in per_komp.items():
            sampel = anggota if len(anggota) <= 400 else anggota[::max(1, len(anggota) // 400)]
            pts = [Point(nx_[i], ny_[i]) for i in sampel]
            (qi, ti), _d = tree_utama.query_nearest(pts, return_distance=True)
            best = None
            for a_i, t_i in zip(qi, ti):
                i, j = sampel[a_i], idx_utama[t_i]
                d = _jarak_m(nx_[i], ny_[i], nx_[j], ny_[j])
                if best is None or d < best[0]:
                    best = (d, i, j)
            if best and best[0] <= PENGHUBUNG_MAKS_KM * 1000:
                d, i, j = best
                eu.append(i); ev.append(j); elen.append(d); efit.append(TANPA); n_penghubung += 1
                adj[i].append((j, len(eu) - 1)); adj[j].append((i, len(eu) - 1))
    n_komponen_awal = len(ukuran)
    # hitung ulang setelah penghubung; titik di-snap ke komponen besar terdekat (pulau mis. Nias
    # tidak tersambung ke daratan > PENGHUBUNG_MAKS_KM, jadi komponen sendiri, bukan snap ke daratan)
    komp, ukuran = _komponen(adj)
    utama = max(range(len(ukuran)), key=ukuran.__getitem__) if ukuran else -1
    idx_snap = [i for i in range(N) if ukuran[komp[i]] >= KOMPONEN_MIN_SNAP]
    grid_snap = _grid_snap(idx_snap, nx_, ny_)

    # tandai ruas SITIA: fitur PETA KORIDOR, atau tepi jalan lain yang berimpit dengan ruas PETA KORIDOR
    esitia = [-1] * len(eu)
    for e, f in enumerate(efit):
        if f >= 0 and fitur[f]["sitia"]:
            esitia[e] = f
    if koridor_geom:
        tree_k = STRtree(koridor_geom)
        kandidat = [e for e, f in enumerate(efit) if f >= 0 and not fitur[f]["sitia"]]
        mids = [Point((nx_[eu[e]] + nx_[ev[e]]) / 2, (ny_[eu[e]] + ny_[ev[e]]) / 2) for e in kandidat]
        if mids:
            qi, ti = tree_k.query(mids, predicate="dwithin", distance=SITIA_RADIUS_M / 111000.0)
            for a_i, t_i in zip(qi, ti):
                e = kandidat[a_i]
                if esitia[e] == -1:
                    esitia[e] = koridor_idx[t_i]

    # panjang per fitur (dari tepi asli, sebelum sambungan) + komponen CER per ruas berkondisi
    panjang = defaultdict(float)
    for e, f in enumerate(efit):
        if f >= 0 and fitur[f]["map_layer_id"] is not None:
            panjang[f] += elen[e] / 1000
    n_skala = 0
    for f, info in enumerate(fitur):
        info["panjang_km"] = round(panjang.get(f, 0.0), 3)
        # Kondisi yang totalnya menyimpang > 50% dari panjang geometri (mis. Serdang Bedagai dalam meter,
        # atau tiap potongan ruas membawa angka kondisi ruas utuh): proporsi B/S/RR/RB dipakai, diskalakan
        # ke panjang geometri. Ditandai supaya terlihat di hasil.
        info["kondisi_diskalakan"] = False
        kk = info["kondisi_km"]
        if kk and info["panjang_km"] > 0:
            rasio = sum(kk) / info["panjang_km"]
            if not 0.5 <= rasio <= 1.5:
                info["kondisi_km"] = tuple(x / rasio for x in kk)
                info["kondisi_diskalakan"] = True
                n_skala += 1
        info["cer"] = _komponen_ruas(info["kondisi_km"])

    # waktu tempuh per tepi (jam)
    ejam = []
    for e, f in enumerate(efit):
        kelas = "tanpa_data" if f < 0 else fitur[f]["kelas"]
        ejam.append(elen[e] / 1000.0 / KECEPATAN_KMJ[kelas])

    # snap simpul ke graf (komponen besar terdekat)
    simpul_out = []
    for s in simpul:
        n, d = _cari_snap(grid_snap, nx_, ny_, s["lon"], s["lat"]) if grid_snap else (None, None)
        simpul_out.append({**s, "node": n, "snap_m": d if n is not None else None})

    adj_off, adj_v, adj_e = _csr(adj)
    del adj
    return {
        # array numerik (bukan list objek Python): graf ±235 MB -> ±30 MB per worker (kajian §7.5)
        "provinsi": provinsi, "nx": array("d", nx_), "ny": array("d", ny_),
        "adj_off": adj_off, "adj_v": adj_v, "adj_e": adj_e,
        "eu": array("i", eu), "ev": array("i", ev), "elen": array("d", elen), "efit": array("i", efit),
        "ejam": array("d", ejam), "esitia": array("i", esitia),
        "fitur": fitur, "grid_snap": grid_snap, "simpul": simpul_out,
        "statistik": {
            "fitur_jalan": len(fitur), "fitur_koridor_sitia": len(koridor_idx), "node": N, "tepi": len(eu),
            "sambung_silang": n_silang, "sambung_ujung": n_ujung, "komponen_awal": n_komponen_awal,
            "komponen": len(ukuran), "komponen_besar": len({komp[i] for i in idx_snap}),
            "node_komponen_utama": ukuran[utama] if utama >= 0 else 0, "penghubung_tanpa_data": n_penghubung,
            "simpul": len(simpul_out), "ruas_sitia_berkondisi": sum(1 for i in fitur if i["kondisi_km"]),
            "ruas_kondisi_diskalakan": n_skala, "detik_bangun": round(time.time() - t0, 1),
        },
    }


_cache = SharedCache("rantai_pasok_graf", 7 * 24 * 3600)
_proses = {}     # graf yang sedang dipakai proses ini


def graf(provinsi):
    with db_cursor() as cur:
        versi = _versi_data(cur, provinsi)
    kunci = (provinsi, versi)
    if _proses.get("kunci") != kunci:
        g = _cache.get(kunci, lambda: bangun_graf(provinsi))
        _proses.clear(); _proses.update({"kunci": kunci, "g": g})
    return _proses["g"]


# ---------------------------------------------------------------------------
# Penilaian ruas SITIA (kajian §7, S1-S4). Dua angka terpisah, tanpa indeks komposit:
#  (a) nilai komoditas melintas  = volume asal x harga, hanya pada ruas yang dilintasi;
#  (b) manfaat kondisi per rupiah = penurunan BOK (Rp/kend-km) / biaya standar per km (Rp M/km).
# Rumus BOK & biaya standar = cer_awp1.hitung_komponen (skenario AWP-1). Peringkat dalam rute = (b);
# (a) ditampilkan sebagai bobot kepentingan. Waktu tempuh & emisi tidak dihitung terpisah (korelasi
# peringkat dgn BOK 0,98-0,999); fasilitas publik & kecelakaan per ruas belum ada datanya. Indeks
# komposit sebelumnya dibuang karena menaikkan ruas yang sudah mantap (kajian §7.2 butir 4).
# ---------------------------------------------------------------------------
def _komponen_ruas(kondisi):
    if not kondisi:
        return None
    import cer_awp1
    b, s_, rr, rb = kondisi
    k = cer_awp1.hitung_komponen({"b_km": b, "s_km": s_, "rr_km": rr, "rb_km": rb}, {})
    tot = k["total_km"]
    return {
        "persen_mantap": round(100 * (b + s_) / tot, 1) if tot else None,
        "biaya_std_m": k["biaya_std_m"], "biaya_per_km": k["biaya_std_m"] / tot if tot else None,
        "d_bok": k["d_bok"], "perlu_penanganan": (s_ + rr + rb) > 0,
    }


def _cer_koridor_lama(id_koridor_list):
    ids = sorted({int(float(i)) for i in id_koridor_list if i not in (None, "")})
    if not ids:
        return {}
    try:
        with db_cursor() as cur:
            cur.execute("""SELECT id_koridor, cer_score, peringkat_cer, (SELECT COUNT(*) FROM cer_awp1_koridor) AS n
                           FROM cer_awp1_koridor WHERE id_koridor = ANY(%s)""", (ids,))
            return {str(r["id_koridor"]): r for r in cur.fetchall()}
    except Exception:  # noqa: BLE001 - tabel CER belum ada: pembanding tanpa CER resmi
        return {}


def _nilai_ruas(g, ruas_out, harga):
    for r in ruas_out:
        f = g["fitur"][r["_fk"]]
        nilai_rp = r["_vol_ton"] * harga * 1000 if r["_vol_ton"] is not None else None
        if not f["sitia"]:
            r["nilai"] = {"status": "luar_sitia"}   # kandidat usulan baru, tidak dinilai
            continue
        c = f["cer"]
        if not c:
            r["nilai"] = {"status": "kondisi_tidak_tersedia",
                          "nilai_komoditas_melintas_rp": round(nilai_rp) if nilai_rp is not None else None}
            continue
        r["nilai"] = {
            "status": "ok" if c["perlu_penanganan"] else "baik_tidak_perlu_penanganan",
            "persen_mantap": c["persen_mantap"], "kondisi_diskalakan": f["kondisi_diskalakan"],
            "biaya_std_m": round(c["biaya_std_m"], 3), "biaya_std_per_km_m": round(c["biaya_per_km"], 3),
            "biaya_pemda_m": f["biaya_pemda_m"], "penurunan_bok_rp_kend_km": round(c["d_bok"], 1),
            "manfaat_per_rupiah": (round(c["d_bok"] / c["biaya_per_km"], 1)
                                   if (c["perlu_penanganan"] and c["biaya_per_km"]) else None),
            "nilai_komoditas_melintas_rp": round(nilai_rp) if nilai_rp is not None else None,
        }
    urut = sorted((r for r in ruas_out if r["nilai"].get("manfaat_per_rupiah") is not None),
                  key=lambda r: -r["nilai"]["manfaat_per_rupiah"])
    for i, r in enumerate(urut, start=1):
        r["nilai"]["peringkat_dalam_rute"] = i


def _pembanding_koridor(g, ruas_out):
    """Koridor SITIA yang dilalui: km dipakai / panjang + CER koridor resmi (AWP-1). Koridor yang
    tidak dilalui rantai pasok mana pun dijawab rekap massal (kajian §7, S6)."""
    per_kor = defaultdict(float)
    for r in ruas_out:
        if r["id_koridor"]:
            per_kor[str(r["id_koridor"])] += r["km_dilalui"]
    panjang_kor, info_kor = defaultdict(float), {}
    for f in g["fitur"]:
        if f["sitia"] and f["id_koridor"] and str(f["id_koridor"]) in per_kor:
            panjang_kor[str(f["id_koridor"])] += f["panjang_km"]
            info_kor.setdefault(str(f["id_koridor"]), f)
    lama = _cer_koridor_lama(list(per_kor))
    out = []
    for kid, km in sorted(per_kor.items(), key=lambda x: -x[1]):
        f, L = info_kor.get(kid), panjang_kor.get(kid, 0.0)
        cl = lama.get(str(int(float(kid))))
        out.append({
            "id_koridor": kid, "no_koridor": f and f["no_koridor"], "nama_koridor": f and f["nama_koridor"],
            "jenis_produksi": f and f["jenis_prod"], "km_dilalui": round(km, 2), "panjang_koridor_km": round(L, 2),
            "persen_dipakai": round(min(100.0, 100 * km / L), 1) if L else None,
            "cer_koridor_awp1": round(cl["cer_score"], 3) if cl and cl["cer_score"] is not None else None,
            "peringkat_cer_awp1": f"{cl['peringkat_cer']} dari {cl['n']}" if cl and cl["peringkat_cer"] else None,
        })
    return out


def templat_siap(jenis_ada, komoditas):
    """Templat dipakai bila LEBIH DARI SEPARUH tahapnya punya simpul di data (kajian §7, S5).
    Jagung (pengering & pabrik pakan kosong) dan bawang merah (cold storage kosong) otomatis
    nonaktif sampai data simpul instansi masuk; perikanan (cold storage kosong, TPI & pasar ada) aktif."""
    ada = set(jenis_ada)
    tahap = TEMPLAT[komoditas]["tahap"]
    terisi = sum(1 for th in tahap if any(j in ada for j in th["jenis"]))
    kosong = [th["label"] for th in tahap if not any(j in ada for j in th["jenis"])]
    return terisi * 2 > len(tahap), kosong


# ---------------------------------------------------------------------------
# Rute
# ---------------------------------------------------------------------------
def _dijkstra_k(g, sumber, target, k, maks_jam):
    """k target terdekat (jam) dari node sumber. target: dict node -> [indeks simpul]."""
    off, nbr, eid, ejam = g["adj_off"], g["adj_v"], g["adj_e"], g["ejam"]
    dist = {sumber: 0.0}
    prev = {}
    pq = [(0.0, sumber)]
    hasil = []
    while pq and len(hasil) < k:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, math.inf):
            continue
        if d > maks_jam:
            break
        if u in target:
            hasil.append((u, d))
        for j in range(off[u], off[u + 1]):
            v, e = nbr[j], eid[j]
            nd = d + ejam[e]
            if nd < dist.get(v, math.inf):
                dist[v] = nd; prev[v] = (u, e); heapq.heappush(pq, (nd, v))
    return hasil, prev


def _jalur(prev, sumber, tujuan):
    tepi, n = [], tujuan
    while n != sumber:
        u, e = prev[n]
        tepi.append((u, n, e)); n = u
    return list(reversed(tepi))


def _snap(g, lon, lat):
    return _cari_snap(g["grid_snap"], g["nx"], g["ny"], lon, lat)


def _ringkas_leg(g, tepi, akses_awal_m, akses_akhir_m, titik_awal, titik_akhir):
    nx_, ny_, efit, elen, esitia, fitur = g["nx"], g["ny"], g["efit"], g["elen"], g["esitia"], g["fitur"]
    km = {"sitia": 0.0, "jalan_lain": 0.0, "tanpa_data": 0.0}
    per_kelas = defaultdict(float)
    ruas = {}
    potongan = []          # [{kategori, coords}] untuk digambar per warna
    def tambah_pot(kat, a, b):
        if potongan and potongan[-1]["kategori"] == kat and potongan[-1]["coords"][-1] == a:
            potongan[-1]["coords"].append(b)
        else:
            potongan.append({"kategori": kat, "coords": [a, b]})

    if tepi:
        p0 = [round(nx_[tepi[0][0]], 6), round(ny_[tepi[0][0]], 6)]
        if akses_awal_m > SNAP_TANPA_DATA_M:
            km["tanpa_data"] += akses_awal_m / 1000; per_kelas["tanpa_data"] += akses_awal_m / 1000
            tambah_pot("tanpa_data", titik_awal, p0)
    for u, v, e in tepi:
        f = efit[e]
        L = elen[e] / 1000
        a = [round(nx_[u], 6), round(ny_[u], 6)]
        b = [round(nx_[v], 6), round(ny_[v], 6)]
        if f < 0:
            kat = "tanpa_data"; per_kelas["tanpa_data"] += L
            r = ruas.setdefault(-1, {"km": 0.0, "tepi": set()})   # penghubung tanpa data (bukan ruas)
            r["km"] += L
            r["tepi"].add(e)
        else:
            kat = "sitia" if esitia[e] >= 0 else "jalan_lain"
            per_kelas[fitur[f]["kelas"]] += L
            fk = esitia[e] if esitia[e] >= 0 else f
            r = ruas.setdefault(fk, {"km": 0.0, "tepi": set()})
            r["km"] += L
            r["tepi"].add(e)
        km[kat] += L
        tambah_pot(kat, a, b)
    if tepi and akses_akhir_m > SNAP_TANPA_DATA_M:
        pn = [round(nx_[tepi[-1][1]], 6), round(ny_[tepi[-1][1]], 6)]
        km["tanpa_data"] += akses_akhir_m / 1000; per_kelas["tanpa_data"] += akses_akhir_m / 1000
        tambah_pot("tanpa_data", pn, titik_akhir)
    return km, dict(per_kelas), ruas, potongan


def rute(provinsi, komoditas, lon, lat, volume_ton=None, volume_otomatis=True, ringkas=False):
    """volume_ton: produksi di titik asal (ton/th), opsional (kosong -> otomatis dari kecamatan asal
    bila datanya ada). Dibagi rata ke cabang tiap tahap -> nilai komoditas melintas per ruas."""
    if provinsi not in PROVINSI_PILOT:
        raise ValueError(f"provinsi belum didukung (pilot: {', '.join(PROVINSI_PILOT)})")
    if komoditas not in TEMPLAT:
        raise ValueError(f"komoditas tidak dikenal ({', '.join(TEMPLAT)})")
    t0 = time.time()
    tpl = TEMPLAT[komoditas]
    # cek kesiapan dari tabel simpul SEBELUM memuat graf (graf pertama kali bisa puluhan detik)
    with db_cursor() as cur:
        cur.execute("SELECT DISTINCT jenis FROM simpul_rantai_pasok WHERE provinsi=%s", (provinsi,))
        jenis_ada = {r["jenis"] for r in cur.fetchall()}
    siap, kosong = templat_siap(jenis_ada, komoditas)
    if not siap:
        lain = [TEMPLAT[k]["label"].lower() for k in TEMPLAT if k != komoditas and templat_siap(jenis_ada, k)[0]]
        raise ValueError(f"Rantai pasok {tpl['label'].lower()} belum bisa dibentuk: simpul {', '.join(kosong)} "
                         f"belum ada di data {provinsi}. Pilih komoditas lain di daftar ({', '.join(lain)}), "
                         "lalu klik lagi titik/ruas ini.")
    g = graf(provinsi)
    simpul = g["simpul"]
    n_asal, akses_asal = _snap(g, lon, lat)
    titik_asal = [round(lon, 6), round(lat, 6)]

    # sumber aktif: (node, label, indeks_leg_induk, titik asli)
    vol0 = float(volume_ton) if volume_ton not in (None, "") and float(volume_ton) > 0 else None
    kec_asal = None
    try:
        kec_asal = None if ringkas else volume_kecamatan(komoditas, lon, lat)
    except Exception as e:  # noqa: BLE001 - info tambahan, rute tetap jalan
        kec_asal = {"catatan": f"Gagal membaca kecamatan asal: {e}"}
    volume_sumber = "input manual" if vol0 else None
    if vol0 is None and volume_otomatis and kec_asal and kec_asal.get("volume_ton"):
        vol0 = kec_asal["volume_ton"]
        volume_sumber = f"{kec_asal['sumber']}, Kec. {kec_asal['kecamatan']} ({kec_asal['tahun']})"
    aktif = [{"node": n_asal, "akses_m": akses_asal, "titik": titik_asal, "label": tpl["asal"], "leg": None, "vol": vol0}]
    tahap_out, legs = [], []
    for ti, th in enumerate(tpl["tahap"], start=1):
        cand = defaultdict(list)
        for si, s in enumerate(simpul):
            if s["jenis"] in th["jenis"] and s["node"] is not None:
                cand[s["node"]].append(si)
        jml_prov = sum(len(v) for v in cand.values())
        info = {"no": ti, "label": th["label"], "jenis": th["jenis"], "maks_jam": th["maks_jam"],
                "simpul_di_provinsi": jml_prov, "tujuan": []}
        if not cand:
            info["status"] = "simpul_tidak_tersedia"
            info["catatan"] = (f"Tidak ada titik {th['label'].lower()} di data simpul {provinsi}. "
                               "Tahap dilewati; tahap berikutnya dihitung dari simpul tahap sebelumnya.")
            tahap_out.append(info)
            continue
        baru = []
        for src in aktif:
            hasil, prev = _dijkstra_k(g, src["node"], cand, th["k"], th["maks_jam"])
            vol_leg = (src["vol"] / len(hasil)) if (src["vol"] is not None and hasil) else None
            for node_t, jam in hasil:
                s = simpul[cand[node_t][0]]
                tepi = _jalur(prev, src["node"], node_t) if node_t != src["node"] else []
                titik_t = [round(s["lon"], 6), round(s["lat"], 6)]
                km, per_kelas, ruas, pot = _ringkas_leg(g, tepi, src["akses_m"], s["snap_m"] or 0, src["titik"], titik_t)
                leg = {"id": len(legs), "tahap": ti, "induk": src["leg"], "dari": src["label"],
                       "ke": s["nama"] or f"({th['label']}, tanpa nama)", "ke_jenis": s["jenis"],
                       "ke_sumber": s["sumber"], "ke_titik": titik_t,
                       "jam_model": round(jam + (src["akses_m"] + (s["snap_m"] or 0)) / 1000 / KECEPATAN_KMJ["tanpa_data"], 2),
                       "km": round(sum(km.values()), 2), "km_kategori": {k: round(v, 2) for k, v in km.items()},
                       "km_kelas": {k: round(v, 2) for k, v in per_kelas.items()},
                       "volume_ton": round(vol_leg, 2) if vol_leg is not None else None,
                       "ruas": ruas, "potongan": pot}
                legs.append(leg)
                # cabang yang bertemu di simpul yang sama tidak digandakan ke tahap berikutnya
                ada = next((b for b in baru if b["node"] == node_t), None)
                if ada:
                    if vol_leg is not None:
                        ada["vol"] = (ada["vol"] or 0) + vol_leg
                else:
                    baru.append({"node": node_t, "akses_m": s["snap_m"] or 0, "titik": titik_t, "label": leg["ke"],
                                 "leg": leg["id"], "vol": vol_leg})
                    info["tujuan"].append(leg["ke"])
        if not baru:
            info["status"] = "tidak_terjangkau"
            info["catatan"] = (f"Ada {jml_prov} titik di provinsi, tetapi tidak ada yang terjangkau dalam "
                               f"{th['maks_jam']} jam (model) dari simpul sebelumnya.")
            tahap_out.append(info)
            continue
        info["status"] = "ok"
        tahap_out.append(info)
        aktif = baru

    # ringkasan ruas (gabung semua leg)
    fitur = g["fitur"]
    agg = {}
    for leg in legs:
        for fk, r in leg.pop("ruas").items():
            a = agg.setdefault(fk, {"tepi": set(), "leg": set(), "vol": None})
            a["tepi"] |= r["tepi"]; a["leg"].add(leg["id"])
            if leg["volume_ton"] is not None:
                a["vol"] = (a["vol"] or 0) + leg["volume_ton"]
    ruas_out = []
    for a in agg.values():
        a["km"] = sum(g["elen"][e] for e in a["tepi"]) / 1000   # km unik (cabang yg berbagi ruas tidak dobel)
    penghubung = agg.pop(-1, None)
    for fk, a in sorted(agg.items(), key=lambda x: -x[1]["km"]):
        f = fitur[fk]
        ruas_out.append({
            "kategori": "sitia" if f["sitia"] else "jalan_lain", "kelas": KELAS_LABEL[f["kelas"]],
            "nama": f["nama"], "layer": f["layer"], "id_ruas": f["id_ruas"], "id_koridor": f["id_koridor"],
            "no_koridor": f["no_koridor"], "nama_koridor": f["nama_koridor"], "status_sitia": f["status"],
            "jenis_produksi_sitia": f["jenis_prod"], "kondisi_tersedia": bool(f["kondisi_km"]),
            "map_layer_id": f["map_layer_id"], "km_dilalui": round(a["km"], 2), "jumlah_leg": len(a["leg"]),
            "leg": sorted(a["leg"]),
            "volume_melintas_ton": round(a["vol"], 2) if a["vol"] is not None else None,
            "_fk": fk, "_vol_ton": a["vol"],
        })
    if ringkas:   # rekap massal: cukup ruas yang dilalui
        return {"ruas": ruas_out, "tahap": tahap_out, "_fitur_ruas": [r["_fk"] for r in ruas_out]}
    _nilai_ruas(g, ruas_out, tpl["harga_rp_per_kg"])
    pembanding = _pembanding_koridor(g, ruas_out)
    for r in ruas_out:
        r.pop("_fk"); r.pop("_vol_ton")
    # km unik: ruas dari tepi unik; tanpa data = penghubung unik + akses titik->jalan (unik per titik)
    total = {"sitia": sum(r["km_dilalui"] for r in ruas_out if r["kategori"] == "sitia"),
             "jalan_lain": sum(r["km_dilalui"] for r in ruas_out if r["kategori"] == "jalan_lain"),
             "tanpa_data": penghubung["km"] if penghubung else 0.0}
    akses = {}
    for leg in legs:
        for p in leg["potongan"]:
            if p["kategori"] == "tanpa_data" and len(p["coords"]) == 2:
                a, b = p["coords"]
                d = _jarak_m(a[0], a[1], b[0], b[1]) / 1000
                if d * 1000 > SNAP_TANPA_DATA_M:
                    akses[tuple(sorted((tuple(a), tuple(b))))] = d
    total["tanpa_data"] += sum(akses.values())
    tot_km = sum(total.values())
    km_kondisi = sum(r["km_dilalui"] for r in ruas_out if r["kondisi_tersedia"])   # ruas SITIA berkondisi
    return {
        "provinsi": provinsi, "komoditas": komoditas, "komoditas_label": tpl["label"],
        "asal": {"titik": titik_asal, "akses_ke_jalan_m": round(akses_asal), "label": tpl["asal"]},
        "tahap": tahap_out, "leg": legs, "ruas": ruas_out, "pembanding": pembanding,
        "volume_asal_ton": vol0, "volume_sumber": volume_sumber, "kecamatan_asal": kec_asal,
        "harga_rp_per_kg": tpl["harga_rp_per_kg"],
        "metode_nilai": [
            "Hanya ruas koridor SITIA yang dinilai (IRCIP mendanai ruas yang diusulkan). Ruas lain = kandidat usulan baru.",
            "Manfaat kondisi per rupiah = penurunan BOK (Rp/kend-km, skenario AWP-1: rusak ringan/berat pulih jadi baik) "
            "dibagi biaya standar per km (Rp M/km). Peringkat dalam rute memakai angka ini.",
            "Nilai komoditas melintas = volume asal x harga (sheet price VfM), dibagi rata per cabang, hanya pada ruas "
            "yang dilintasi. Ditampilkan terpisah, tidak digabung jadi satu indeks.",
            "Waktu tempuh & emisi tidak dihitung terpisah (peringkatnya identik dengan BOK, korelasi 0,98-0,999). "
            "Fasilitas publik dan kecelakaan per ruas belum ada datanya.",
            "Ruas yang hanya kondisi sedang/baik: skenario AWP-1 tidak memperbaiki sedang, jadi penurunan BOK ~0.",
            "Kondisi yang totalnya menyimpang > 50% dari panjang geometri ruas dipakai sebagai proporsi, diskalakan ke "
            "panjang geometri, dan ditandai.",
        ],
        "ringkasan": {
            "km_total": round(tot_km, 2), "km_total_per_leg": round(sum(l["km"] for l in legs), 2),
            "km_kategori": {k: round(v, 2) for k, v in total.items()},
            "persen_kategori": {k: (round(100 * v / tot_km, 1) if tot_km else None) for k, v in total.items()},
            "km_berdata_kondisi": round(km_kondisi, 2),
            "jumlah_ruas_sitia": sum(1 for r in ruas_out if r["kategori"] == "sitia"),
            "koridor_sitia_dilalui": sorted({r["no_koridor"] for r in ruas_out if r["no_koridor"]}),
            "ruas_kandidat_usulan_baru": sum(1 for r in ruas_out if r["kategori"] == "jalan_lain"),
            "km_kandidat_usulan_baru": round(total["jalan_lain"], 2),
        },
        "graf": g["statistik"],
        "catatan": [
            "Waktu tempuh adalah model kecepatan per kelas jalan, bukan hasil survei.",
            "Simpul dari OSM + layer DB + CSV instansi; tidak ada titik tidak berarti tidak ada fasilitas.",
            f"Jalan lain yang berimpit <= {SITIA_RADIUS_M} m dengan ruas PETA KORIDOR dihitung sebagai ruas SITIA.",
            "Tanpa data = celah jaringan atau akses titik ke jalan, digambar garis lurus.",
        ],
        "detik": round(time.time() - t0, 2),
    }


def daftar_simpul(provinsi):
    g = graf(provinsi)
    return g["simpul"]


# ---------------------------------------------------------------------------
# Export xlsx (satu rute, kajian §7 S9): Ringkasan (+koridor & metode), Rute, Ruas
# ---------------------------------------------------------------------------
_KATEGORI_LABEL = {"sitia": "Koridor SITIA", "jalan_lain": "Jalan lain (luar SITIA)", "tanpa_data": "Tanpa data jalan"}
_STATUS_NILAI = {"ok": "Dinilai", "baik_tidak_perlu_penanganan": "Baik, tidak perlu penanganan",
                 "kondisi_tidak_tersedia": "Kondisi tidak tersedia", "luar_sitia": "Kandidat usulan baru (luar SITIA)"}


def tulis_xlsx(h):
    import io
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    tebal, isi_hdr = Font(bold=True), PatternFill("solid", fgColor="E8EEF6")

    def kepala(ws, header):
        ws.append(header)
        for c in ws[ws.max_row]:
            c.font, c.fill = tebal, isi_hdr
            c.alignment = Alignment(wrap_text=True, vertical="top")

    def lebar(ws, w):
        for i, x in enumerate(w, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = x

    rk = h["ringkasan"]
    ka = h.get("kecamatan_asal") or {}
    ws = wb.active
    ws.title = "Ringkasan"
    kepala(ws, ["Butir", "Nilai"])
    for row in [
        ("Provinsi", h["provinsi"]), ("Komoditas", h["komoditas_label"]),
        ("Titik asal (lon, lat)", ", ".join(str(x) for x in h["asal"]["titik"])),
        ("Jenis produksi ruas asal", h.get("jenis_prod_asal")),
        ("Kecamatan asal", ka.get("kecamatan")), ("Kab/Kota asal", ka.get("kabupaten")),
        ("Volume di asal (ton/th)", h["volume_asal_ton"]), ("Sumber volume", h.get("volume_sumber")),
        ("Catatan volume", ka.get("catatan")), ("Harga (Rp/kg)", h["harga_rp_per_kg"]),
        ("Total km unik", rk["km_total"]),
    ] + [(f"km {_KATEGORI_LABEL[k]}", rk["km_kategori"][k]) for k in _KATEGORI_LABEL] \
      + [(f"% {_KATEGORI_LABEL[k]}", rk["persen_kategori"][k]) for k in _KATEGORI_LABEL] \
      + [("Ruas kandidat usulan baru", rk["ruas_kandidat_usulan_baru"])]:
        ws.append(list(row))
    ws.append([])
    kepala(ws, ["Koridor SITIA dilalui", "Nama koridor", "Jenis produksi", "km dipakai", "Panjang koridor (km)",
                "% dipakai", "CER koridor AWP-1 (resmi)", "Peringkat CER AWP-1"])
    for d in h["pembanding"]:
        ws.append([d["no_koridor"] or d["id_koridor"], d["nama_koridor"], d["jenis_produksi"], d["km_dilalui"],
                   d["panjang_koridor_km"], d["persen_dipakai"], d["cer_koridor_awp1"], d["peringkat_cer_awp1"]])
    ws.append([])
    kepala(ws, ["Catatan metode"])
    for c in h["catatan"] + h["metode_nilai"]:
        ws.append([c])
    ws.append(["Sumber: rantai_pasok.py; kajian & checklist di docs/VfM koridor/. Model eksperimental."])
    lebar(ws, [42, 44, 18, 12, 14, 10, 14, 16])

    ws = wb.create_sheet("Rute")
    kepala(ws, ["Baris", "Tahap / label", "Dari / status", "Ke / jumlah simpul", "Sumber simpul / tujuan", "km",
                "Jam (model)", "km SITIA", "km jalan lain", "km tanpa data", "Volume (ton/th)"])
    for t in h["tahap"]:
        ws.append([f"Tahap {t['no']}", t["label"], t["status"], t["simpul_di_provinsi"],
                   "; ".join(t["tujuan"]) or t.get("catatan")])
    for l in h["leg"]:
        ws.append([f"Leg {l['id']}", f"Tahap {l['tahap']}", l["dari"], l["ke"], l["ke_sumber"], l["km"], l["jam_model"],
                   l["km_kategori"]["sitia"], l["km_kategori"]["jalan_lain"], l["km_kategori"]["tanpa_data"], l["volume_ton"]])
    ws.freeze_panes = "A2"
    lebar(ws, [10, 26, 30, 30, 36, 9, 10, 10, 12, 12, 13])

    ws = wb.create_sheet("Ruas")
    kepala(ws, ["Peringkat dalam rute (manfaat/rupiah)", "Status", "Kategori", "Kelas jalan", "Nama ruas", "No. koridor SITIA",
                "Nama koridor", "km dilalui (unik)", "Volume melintas (ton/th)", "Nilai komoditas melintas (Rp/th)",
                "% mantap", "Penurunan BOK (Rp/kend-km)", "Biaya standar (Rp M)", "Biaya standar per km (Rp M)",
                "Manfaat kondisi per rupiah (ΔBOK / biaya per km)", "Biaya Pemda SITIA (Rp M)",
                "Kondisi diskalakan ke panjang geometri", "Layer", "ID ruas"])
    for r in h["ruas"]:
        n = r.get("nilai") or {}
        ws.append([n.get("peringkat_dalam_rute"), _STATUS_NILAI.get(n.get("status"), n.get("status")),
                   _KATEGORI_LABEL[r["kategori"]], r["kelas"], r["nama"], r["no_koridor"], r["nama_koridor"],
                   r["km_dilalui"], r["volume_melintas_ton"], n.get("nilai_komoditas_melintas_rp"), n.get("persen_mantap"),
                   n.get("penurunan_bok_rp_kend_km"), n.get("biaya_std_m"), n.get("biaya_std_per_km_m"),
                   n.get("manfaat_per_rupiah"), n.get("biaya_pemda_m"), "ya" if n.get("kondisi_diskalakan") else None,
                   r["layer"], r["id_ruas"]])
    ws.freeze_panes = "A2"
    lebar(ws, [12, 26, 18, 18, 36, 16, 36, 10, 12, 16, 9, 12, 12, 12, 14, 12, 12, 24, 14])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
