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
SNAP_TANPA_DATA_M = 100
ACC_RADIUS_M = 100            # titik Blackspot/LRK dihitung milik ruas jalan nasional dalam radius ini
EFEK_PRASARANA_ACC = 0.30     # = cer_awp1.EFEK_KECELAKAAN (porsi faktor prasarana)        # akses titik->jalan di atas ini dilaporkan "tanpa data"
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


def _kondisi_ada(bucket, layer, attrs):
    if layer == "PETA KORIDOR":
        return any(attrs.get(k) not in (None, "", "0.0") for k in ("BAIK", "SEDANG", "RUSAK_RING", "RUSAK_BERA"))
    if attrs.get("Kondisi Baik (km)") is not None:
        return True
    return any(attrs.get(k) is not None for k in ("KON_BAIK", "KON_SDG", "KON_RGN", "KON_RUSAK"))


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _kondisi_km(layer, attrs):
    """(baik, sedang, rusak ringan, rusak berat) km, atau None. Tiga skema sumber:
    PETA KORIDOR (SITIA), Jalan Nasional (IRI Juli 2026), jalan kab RBI/IRMS (KON_*)."""
    if layer == "PETA KORIDOR":
        v = [_f(attrs.get(k)) for k in ("BAIK", "SEDANG", "RUSAK_RING", "RUSAK_BERA")]
    elif attrs.get("Kondisi Baik (km)") is not None:
        v = [_f(attrs.get(f"Kondisi {k} (km)")) for k in ("Baik", "Sedang", "Rusak ringan", "Rusak berat")]
    else:
        v = [_f(attrs.get(k)) for k in ("KON_BAIK", "KON_SDG", "KON_RGN", "KON_RUSAK")]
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
        # proksi kecelakaan: titik Blackspot + LRK (cakupan sumber: jalan nasional)
        cur.execute("""WITH b AS (SELECT ST_Buffer(geom, 0.05) AS g FROM map_layers
                                  WHERE provinsi='BATAS PROVINSI' AND attrs->>'PROVINSI'=%s LIMIT 1)
                       SELECT ST_X(m.geom) AS lon, ST_Y(m.geom) AS lat FROM map_layers m, b
                       WHERE m.provinsi='JALAN NASIONAL' AND m.layer IN ('BLACKSPOT KECELAKAAN','LOKASI RAWAN KECELAKAAN 2026')
                         AND GeometryType(m.geom)='POINT' AND ST_Intersects(m.geom, b.g)""", (provinsi,))
        titik_rawan = [(r["lon"], r["lat"]) for r in cur.fetchall()]
        cur.execute("""SELECT id, jenis, nama, kabupaten, sumber, lon, lat FROM simpul_rantai_pasok
                       WHERE provinsi=%s ORDER BY id""", (provinsi,))
        simpul = cur.fetchall()

    fitur = []          # info per fitur jalan
    fitur_geom = []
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
            "kondisi": _kondisi_ada(r["bucket"], r["layer"], a),
            "id_koridor": a.get("ID_KORIDOR") if sitia else None,
            "no_koridor": a.get("NO_KORIDOR") if sitia else None,
            "nama_koridor": a.get("NAMA_KORID") if sitia else None,
            "id_ruas": a.get("ID_RUAS") if sitia else (a.get("LINKID") or a.get("KD_INF")),
            "status": a.get("STATUS_JAL") if sitia else None,
            "jenis_prod": a.get("JENIS_PROD") if sitia else None,
            "kabupaten": a.get("KABUPATEN_") if sitia else None,
            "kondisi_km": _kondisi_km(r["layer"], a),
            "pfa": (sum(_f(a.get(k)) or 0 for k in ("FASLILITAS", "FASLILIT_2", "FASLILIT_3", "FASLILIT_4"))
                    if sitia else None),
            "biaya_pemda_m": _f(a.get("BIAYA_RP_M")) if sitia else None,
            "sampel": ([[round(x, 5), round(y, 5)] for ln in lines for x, y in list(ln.coords)[::max(1, len(ln.coords) // 6)]]
                       if sitia else None),
        })
        fitur_geom.append(g)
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
    tree_snap = STRtree([Point(nx_[i], ny_[i]) for i in idx_snap]) if idx_snap else None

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
    acc_titik = defaultdict(int)
    if titik_rawan and fitur_geom:
        tree_f = STRtree(fitur_geom)
        qi, ti = tree_f.query([Point(x, y) for x, y in titik_rawan], predicate="dwithin", distance=ACC_RADIUS_M / 111000.0)
        for t in ti:
            acc_titik[int(t)] += 1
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
        # hanya ruas jalan nasional: di luar itu 0 tidak berarti aman (sumber tidak mencakup)
        info["acc_titik"] = acc_titik.get(f, 0) if info["kelas"] == "nasional" else None
        if info["cer"] is not None and info["acc_titik"] is not None:
            info["cer"]["d_acc"] = EFEK_PRASARANA_ACC * info["acc_titik"]
            info["cer"]["d_acc_per_km"] = (info["cer"]["d_acc"] / info["panjang_km"]) if info["panjang_km"] else 0.0
    cer_maks = {k: max((i["cer"][k] for i in fitur if i["cer"] and i["cer"].get(k) is not None), default=0.0)
                for k in ("d_bok", "d_wt_per_km", "d_grk", "biaya_per_km", "d_wt", "biaya_std_m", "d_acc", "d_acc_per_km")}
    cer_maks["pfa"] = max((i["pfa"] or 0 for i in fitur if i["sitia"]), default=0.0)

    # waktu tempuh per tepi (jam)
    ejam = []
    for e, f in enumerate(efit):
        kelas = "tanpa_data" if f < 0 else fitur[f]["kelas"]
        ejam.append(elen[e] / 1000.0 / KECEPATAN_KMJ[kelas])

    # snap simpul ke graf (komponen besar terdekat)
    simpul_out = []
    if tree_snap is not None and simpul:
        (qi, ti), _ = tree_snap.query_nearest([Point(s["lon"], s["lat"]) for s in simpul], return_distance=True)
        snap = {}
        for a_i, t_i in zip(qi, ti):
            snap.setdefault(int(a_i), idx_snap[t_i])
        for i, s in enumerate(simpul):
            n = snap.get(i)
            d = _jarak_m(s["lon"], s["lat"], nx_[n], ny_[n]) if n is not None else None
            simpul_out.append({**s, "node": n, "snap_m": d})

    return {
        "provinsi": provinsi, "nx": nx_, "ny": ny_, "adj": [[(v, e) for v, e in a] for a in adj],
        "eu": eu, "ev": ev, "elen": elen, "efit": efit, "ejam": ejam, "esitia": esitia,
        "fitur": fitur, "cer_maks": cer_maks, "komp": komp, "utama": utama, "idx_snap": idx_snap, "simpul": simpul_out,
        "statistik": {
            "fitur_jalan": len(fitur), "fitur_koridor_sitia": len(koridor_idx), "node": N, "tepi": len(eu),
            "sambung_silang": n_silang, "sambung_ujung": n_ujung, "komponen_awal": n_komponen_awal,
            "komponen": len(ukuran), "komponen_besar": len({komp[i] for i in idx_snap}),
            "node_komponen_utama": ukuran[utama] if utama >= 0 else 0, "penghubung_tanpa_data": n_penghubung,
            "simpul": len(simpul_out), "ruas_berkondisi": sum(1 for i in fitur if i["kondisi_km"]),
            "ruas_kondisi_diskalakan": n_skala, "detik_bangun": round(time.time() - t0, 1),
        },
    }


_cache = SharedCache("rantai_pasok_graf", 7 * 24 * 3600)
_proses = {}     # graf + STRtree per proses (STRtree tidak di-pickle)


def graf(provinsi):
    with db_cursor() as cur:
        versi = _versi_data(cur, provinsi)
    kunci = (provinsi, versi)
    if _proses.get("kunci") != kunci:
        g = _cache.get(kunci, lambda: bangun_graf(provinsi))
        g["_tree"] = STRtree([Point(g["nx"][i], g["ny"][i]) for i in g["idx_snap"]])
        _proses.clear(); _proses.update({"kunci": kunci, "g": g})
    return _proses["g"]


# ---------------------------------------------------------------------------
# CER per ruas (usulan perbaikan, eksperimental). Deck 20261104 p.10 & 20261105 #7:
# ranking di level ruas berbasis kondisi; biaya & manfaat pada basis yang sama
# (per km); skala log terhadap maksimum (bukan pembagi maks linear); komponen
# tanpa data = "belum tersedia" dan bobotnya dinormalkan ulang (bukan 0).
# Rumus komponen BOK/WT/GRK/biaya standar = cer_awp1.hitung_komponen (metode AWP-1).
# ---------------------------------------------------------------------------
def _komponen_ruas(kondisi):
    if not kondisi:
        return None
    import cer_awp1
    b, s_, rr, rb = kondisi
    k = cer_awp1.hitung_komponen({"b_km": b, "s_km": s_, "rr_km": rr, "rb_km": rb}, {})
    tot = k["total_km"]
    return {
        "total_km": tot, "persen_mantap": round(100 * (b + s_) / tot, 1) if tot else None,
        "biaya_std_m": k["biaya_std_m"], "biaya_per_km": k["biaya_std_m"] / tot if tot else None,
        "d_bok": k["d_bok"], "d_wt_per_km": (k["d_wt"] / tot) if tot else None, "d_grk": k["d_grk"],
        "d_wt": k["d_wt"],
        "perlu_penanganan": (s_ + rr + rb) > 0,
    }


def _skor_log(v, m):
    if not v or v <= 0 or not m or m <= 0:
        return 0.0
    return 10 * math.log1p(v) / math.log1p(m)


def _hpp_maks_nasional():
    """Nilai produksi koridor terbesar nasional (CER AWP-1) sbg patokan skala log komponen pangan."""
    try:
        with db_cursor() as cur:
            cur.execute("SELECT MAX(hpp_rp) AS m FROM cer_awp1_koridor")
            r = cur.fetchone()
            return float(r["m"]) if r and r["m"] else None
    except Exception:  # noqa: BLE001 - tabel CER belum ada: komponen pangan tidak bisa dinormalkan
        return None


def _cer_koridor_lama(id_koridor_list):
    ids = sorted({int(float(i)) for i in id_koridor_list if i not in (None, "")})
    if not ids:
        return {}
    try:
        with db_cursor() as cur:
            cur.execute("""SELECT id_koridor, cer_score, peringkat_cer, tot_score, panjang_km, biaya_std_m,
                                  status_pengajuan, komoditas, (SELECT COUNT(*) FROM cer_awp1_koridor) AS n
                           FROM cer_awp1_koridor WHERE id_koridor = ANY(%s)""", (ids,))
            return {str(r["id_koridor"]): r for r in cur.fetchall()}
    except Exception:  # noqa: BLE001
        return {}


def _cer_ruas(g, ruas_out, harga, hpp_maks):
    m = g["cer_maks"]
    bobot = cer_bobot()
    for r in ruas_out:
        f = g["fitur"][r["_fk"]]
        c = f["cer"]
        if not c:
            r["cer"] = {"status": "kondisi_tidak_tersedia"}
            continue
        nilai_rp = r["_vol_ton"] * harga * 1000 if r["_vol_ton"] is not None else None
        skor = {
            "bok": _skor_log(c["d_bok"], m["d_bok"]),
            "wt": _skor_log((c["d_wt_per_km"] or 0) * 3600, m["d_wt_per_km"] * 3600),   # detik/km
            "grk": _skor_log(c["d_grk"], m["d_grk"]),
            # 0 di sumber tidak bisa dibedakan dari "belum diisi" (deck #4) -> hanya dipakai bila > 0
            "pfa": _skor_log(f["pfa"], m["pfa"]) if (f["sitia"] and f["pfa"]) else None,
            "hpp": _skor_log(nilai_rp, hpp_maks) if (nilai_rp is not None and hpp_maks) else None,
            "acc": (_skor_log(c["d_acc_per_km"] * 100, m["d_acc_per_km"] * 100)            # per 100 km
                    if c.get("d_acc_per_km") is not None else None),
        }
        ada = {k: v for k, v in skor.items() if v is not None}
        w = sum(bobot[k] for k in ada)
        manfaat = sum(bobot[k] * v for k, v in ada.items()) / w if w else 0.0
        s_biaya = _skor_log(c["biaya_per_km"] * 1000, m["biaya_per_km"] * 1000)              # Rp juta/km
        out = {
            "status": "ok" if c["perlu_penanganan"] else "baik_tidak_perlu_penanganan",
            "persen_mantap": c["persen_mantap"], "biaya_std_m": round(c["biaya_std_m"], 3),
            "titik_rawan_kecelakaan": f["acc_titik"], "kondisi_diskalakan": f["kondisi_diskalakan"],
            "biaya_std_per_km_m": round(c["biaya_per_km"], 3), "biaya_pemda_m": f["biaya_pemda_m"],
            "nilai_komoditas_melintas_rp": round(nilai_rp) if nilai_rp is not None else None,
            "skor": {k: (round(v, 3) if v is not None else None) for k, v in skor.items()},
            "bobot_tersedia": round(w, 2), "skor_manfaat": round(manfaat, 3), "skor_biaya": round(s_biaya, 3),
            "cer_usulan": round(manfaat / s_biaya, 3) if (c["perlu_penanganan"] and s_biaya > 0) else None,
        }
        # Metode lama AWP-1 (cer_awp1.hitung_skor) diterapkan apa adanya ke ruas: pembagi MAX linear,
        # biaya TOTAL vs manfaat rata-rata per km, komponen kosong = 0 (tanpa normalisasi ulang bobot).
        lin = {
            "hpp": (nilai_rp / hpp_maks * 10) if (nilai_rp and hpp_maks) else 0.0,
            "bok": (c["d_bok"] / m["d_bok"] * 10) if m.get("d_bok") else 0.0,
            "pfa": ((f["pfa"] or 0) / m["pfa"] * 10) if (f["sitia"] and m.get("pfa") and (f["pfa"] or 0) > 0) else 0.0,
            "wt": (c["d_wt"] / m["d_wt"] * 10) if m.get("d_wt") else 0.0,
            "acc": (c["d_acc"] / m["d_acc"] * 10) if (c.get("d_acc") and m.get("d_acc")) else 0.0,
            "grk": (c["d_grk"] / m["d_grk"] * 10) if (m.get("d_grk") and c["d_grk"] > 0) else 0.0,
        }
        tot_lama = sum(bobot[k] * v for k, v in lin.items())
        c_lama = c["biaya_std_m"] / m["biaya_std_m"] * 10 if m.get("biaya_std_m") else 0.0
        out["skor_lama"] = {k: round(v, 3) for k, v in lin.items()}
        out["tot_lama"] = round(tot_lama, 3)
        out["c_lama"] = round(c_lama, 3)
        out["cer_lama"] = round(tot_lama / c_lama, 3) if (c["perlu_penanganan"] and c_lama > 0) else None
        r["cer"] = out
    for kunci, nama in (("cer_lama", "peringkat_lama_dalam_rute"),):
        urut = sorted((r for r in ruas_out if r.get("cer", {}).get(kunci) is not None), key=lambda r: -r["cer"][kunci])
        for i, r in enumerate(urut, start=1):
            r["cer"][nama] = i
    peringkat = sorted((r for r in ruas_out if r.get("cer", {}).get("cer_usulan") is not None),
                       key=lambda r: -r["cer"]["cer_usulan"])
    for i, r in enumerate(peringkat, start=1):
        r["cer"]["peringkat_dalam_rute"] = i


def cer_bobot():
    import cer_awp1
    return dict(cer_awp1.BOBOT_MANFAAT)


def _pembanding_koridor(g, ruas_out, legs, radius_km=5.0):
    fitur = g["fitur"]
    per_kor = {}
    for r in ruas_out:
        if r["id_koridor"]:
            k = per_kor.setdefault(str(r["id_koridor"]), {"km_dilalui": 0.0})
            k["km_dilalui"] += r["km_dilalui"]
    panjang_kor, info_kor, sampel_kor = defaultdict(float), {}, defaultdict(list)
    for f in fitur:
        if f["sitia"] and f["id_koridor"]:
            kid = str(f["id_koridor"])
            panjang_kor[kid] += f["panjang_km"]
            info_kor.setdefault(kid, f)
            sampel_kor[kid].extend(f["sampel"] or [])
    lama = _cer_koridor_lama(list(per_kor) + list(info_kor))
    def kunci_lama(kid):
        return lama.get(str(int(float(kid)))) if kid else None
    dilalui = []
    for kid, k in sorted(per_kor.items(), key=lambda x: -x[1]["km_dilalui"]):
        f, L, cl = info_kor.get(kid), panjang_kor.get(kid, 0.0), kunci_lama(kid)
        dilalui.append({
            "id_koridor": kid, "no_koridor": f and f["no_koridor"], "nama_koridor": f and f["nama_koridor"],
            "jenis_produksi": f and f["jenis_prod"], "km_dilalui": round(k["km_dilalui"], 2),
            "panjang_koridor_km": round(L, 2), "persen_dipakai": round(min(100.0, 100 * k["km_dilalui"] / L), 1) if L else None,
            "cer_koridor_lama": round(cl["cer_score"], 3) if cl and cl["cer_score"] is not None else None,
            "peringkat_cer_lama": f"{cl['peringkat_cer']} dari {cl['n']}" if cl and cl["peringkat_cer"] else None,
        })
    # koridor usulan di sekitar rute (<= radius) yang tidak dilalui
    pts = [Point(x, y) for leg in legs for p in leg["potongan"] for x, y in p["coords"][::3]]
    tidak = []
    if pts:
        tree = STRtree(pts)
        for kid, f in info_kor.items():
            if kid in per_kor:
                continue
            best = None
            for x, y in sampel_kor[kid]:
                j = tree.nearest(Point(x, y))
                d = _jarak_m(x, y, pts[j].x, pts[j].y)
                best = d if best is None or d < best else best
            if best is not None and best <= radius_km * 1000:
                cl = kunci_lama(kid)
                tidak.append({
                    "id_koridor": kid, "no_koridor": f["no_koridor"], "nama_koridor": f["nama_koridor"],
                    "jenis_produksi": f["jenis_prod"], "jarak_ke_rute_km": round(best / 1000, 2),
                    "panjang_koridor_km": round(panjang_kor.get(kid, 0.0), 2),
                    "cer_koridor_lama": round(cl["cer_score"], 3) if cl and cl["cer_score"] is not None else None,
                })
        tidak.sort(key=lambda x: x["jarak_ke_rute_km"])
    return {"dilalui": dilalui, "tidak_dilalui_sekitar": tidak, "radius_km": radius_km}


# ---------------------------------------------------------------------------
# Rute
# ---------------------------------------------------------------------------
def _dijkstra_k(g, sumber, target, k, maks_jam):
    """k target terdekat (jam) dari node sumber. target: dict node -> [indeks simpul]."""
    adj, ejam = g["adj"], g["ejam"]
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
        for v, e in adj[u]:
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
    i = g["_tree"].nearest(Point(lon, lat))
    n = g["idx_snap"][i]
    return n, _jarak_m(lon, lat, g["nx"][n], g["ny"][n])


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
    """volume_ton: produksi di titik asal (ton/th), opsional. Dibagi rata ke cabang tiap tahap
    dan dipakai komponen pangan CER per ruas; tanpa volume, komponen pangan "belum tersedia"."""
    if provinsi not in PROVINSI_PILOT:
        raise ValueError(f"provinsi belum didukung (pilot: {', '.join(PROVINSI_PILOT)})")
    if komoditas not in TEMPLAT:
        raise ValueError(f"komoditas tidak dikenal ({', '.join(TEMPLAT)})")
    t0 = time.time()
    g = graf(provinsi)
    tpl = TEMPLAT[komoditas]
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
            "jenis_produksi_sitia": f["jenis_prod"], "kondisi_tersedia": bool(f["kondisi"]),
            "map_layer_id": f["map_layer_id"], "km_dilalui": round(a["km"], 2), "jumlah_leg": len(a["leg"]),
            "leg": sorted(a["leg"]),
            "volume_melintas_ton": round(a["vol"], 2) if a["vol"] is not None else None,
            "_fk": fk, "_vol_ton": a["vol"],
        })
    if ringkas:   # rekap massal: cukup ruas yang dilalui
        return {"ruas": ruas_out, "tahap": tahap_out, "_fitur_ruas": [r["_fk"] for r in ruas_out]}
    hpp_maks = _hpp_maks_nasional()
    _cer_ruas(g, ruas_out, tpl["harga_rp_per_kg"], hpp_maks)
    pembanding = _pembanding_koridor(g, ruas_out, legs)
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
    km_kondisi = sum(r["km_dilalui"] for r in ruas_out if r["kondisi_tersedia"])
    return {
        "provinsi": provinsi, "komoditas": komoditas, "komoditas_label": tpl["label"],
        "asal": {"titik": titik_asal, "akses_ke_jalan_m": round(akses_asal), "label": tpl["asal"]},
        "tahap": tahap_out, "leg": legs, "ruas": ruas_out, "pembanding": pembanding,
        "volume_asal_ton": vol0, "volume_sumber": volume_sumber, "kecamatan_asal": kec_asal,
        "harga_rp_per_kg": tpl["harga_rp_per_kg"],
        "cer_metode": {
            "bobot": cer_bobot(), "patokan_pangan_hpp_maks_nasional_rp": hpp_maks,
            "patokan_lain": "maksimum ruas berkondisi di graf provinsi ini",
            "catatan": [
                "CER usulan per ruas (eksperimental), bukan CER AWP-1 resmi: skor manfaat (0-10) / skor biaya per km (0-10).",
                "Skala log: 10 x ln(1+nilai) / ln(1+maks), satuan: BOK Rp/kend-km, waktu tempuh detik/km, emisi g/km, "
                "biaya Rp juta/km, pangan Rp/th. Semuanya per km dari kondisi ruas, kecuali pangan.",
                "Pangan = volume asal x harga yang benar-benar melintasi ruas (dibagi rata per cabang). Nilainya sama "
                "untuk ruas dalam satu cabang, jadi membedakan antar rute; peringkat dalam rute ditentukan kondisi & biaya.",
                "Kecelakaan = proksi: titik Blackspot + LRK 2026 dalam 100 m x 30% (faktor prasarana), per km; hanya "
                "ruas jalan nasional (cakupan sumber), ruas lain 'belum tersedia'. Bukan jumlah kejadian. "
                "Fasilitas publik hanya untuk ruas SITIA yang terisi > 0 "
                "(0 di sumber tidak bisa dibedakan dari belum diisi). "
                "Bobot komponen yang tidak tersedia dinormalkan ulang.",
                "Pembanding 'CER lama per ruas' = rumus AWP-1 apa adanya diterapkan ke ruas: pembagi maksimum linear, "
                "biaya total vs manfaat rata-rata per km, komponen kosong dihitung 0. Pembagi maksimum = ruas berkondisi "
                "di graf provinsi (pangan: HPP koridor maks nasional), jadi bukan angka CER AWP-1 resmi.",
                "Kondisi yang totalnya menyimpang > 50% dari panjang geometri ruas (satuan meter, atau angka ruas utuh "
                "di tiap potongan) dipakai sebagai proporsi dan diskalakan ke panjang geometri; ditandai per ruas.",
                "Ruas 100% baik tidak diberi CER (tidak ada yang ditangani). Diskonto 10%/10 th tidak diterapkan "
                "karena skor berupa indeks, bukan rupiah.",
            ],
        },
        "ringkasan": {
            "km_total": round(tot_km, 2), "km_total_per_leg": round(sum(l["km"] for l in legs), 2),
            "km_kategori": {k: round(v, 2) for k, v in total.items()},
            "persen_kategori": {k: (round(100 * v / tot_km, 1) if tot_km else None) for k, v in total.items()},
            "km_berdata_kondisi": round(km_kondisi, 2),
            "jumlah_ruas_sitia": sum(1 for r in ruas_out if r["kategori"] == "sitia"),
            "koridor_sitia_dilalui": sorted({r["no_koridor"] for r in ruas_out if r["no_koridor"]}),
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
# Export xlsx (satu rute): Ringkasan, Tahap & Leg, Ruas + CER, Pembanding, Metode
# ---------------------------------------------------------------------------
_KATEGORI_LABEL = {"sitia": "Koridor SITIA", "jalan_lain": "Jalan lain (luar SITIA)", "tanpa_data": "Tanpa data jalan"}
_STATUS_CER = {"ok": "Dihitung", "baik_tidak_perlu_penanganan": "Baik, tidak perlu penanganan",
               "kondisi_tidak_tersedia": "Kondisi tidak tersedia"}


def tulis_xlsx(h):
    import io
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    tebal, isi_hdr = Font(bold=True), PatternFill("solid", fgColor="E8EEF6")

    def lembar(ws, header, rows, lebar=None):
        ws.append(header)
        for c in ws[1]:
            c.font, c.fill = tebal, isi_hdr
            c.alignment = Alignment(wrap_text=True, vertical="top")
        for r in rows:
            ws.append(r)
        ws.freeze_panes = "A2"
        for i, w in enumerate(lebar or [], start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    rk = h["ringkasan"]
    ws = wb.active
    ws.title = "Ringkasan"
    baris = [
        ("Provinsi", h["provinsi"]), ("Komoditas", h["komoditas_label"]),
        ("Titik asal (lon, lat)", ", ".join(str(x) for x in h["asal"]["titik"])),
        ("Jenis produksi ruas asal", h.get("jenis_prod_asal")),
        ("Kecamatan asal", (h.get("kecamatan_asal") or {}).get("kecamatan")),
        ("Kab/Kota asal", (h.get("kecamatan_asal") or {}).get("kabupaten")),
        ("Volume di asal (ton/th)", h["volume_asal_ton"]), ("Sumber volume", h.get("volume_sumber")),
        ("Catatan volume", (h.get("kecamatan_asal") or {}).get("catatan")), ("Harga (Rp/kg)", h["harga_rp_per_kg"]),
        ("Total km unik", rk["km_total"]), ("Total km per leg (cabang dijumlah)", rk["km_total_per_leg"]),
    ] + [(f"km {_KATEGORI_LABEL[k]}", rk["km_kategori"][k]) for k in _KATEGORI_LABEL] \
      + [(f"% {_KATEGORI_LABEL[k]}", rk["persen_kategori"][k]) for k in _KATEGORI_LABEL] \
      + [("km berdata kondisi", rk["km_berdata_kondisi"]), ("Jumlah ruas SITIA", rk["jumlah_ruas_sitia"]),
         ("Koridor SITIA dilalui", ", ".join(rk["koridor_sitia_dilalui"]))]
    lembar(ws, ["Butir", "Nilai"], baris, [42, 60])

    ws = wb.create_sheet("Tahap & Leg")
    rows = []
    for t in h["tahap"]:
        rows.append([f"Tahap {t['no']}", t["label"], t["status"], t["simpul_di_provinsi"],
                     "; ".join(t["tujuan"]) or t.get("catatan"), None, None, None, None, None, None])
    for l in h["leg"]:
        rows.append([f"Leg {l['id']}", f"Tahap {l['tahap']}", l["dari"], l["ke"], l["ke_sumber"], l["km"], l["jam_model"],
                     l["km_kategori"]["sitia"], l["km_kategori"]["jalan_lain"], l["km_kategori"]["tanpa_data"],
                     l["volume_ton"]])
    lembar(ws, ["Baris", "Tahap / label", "Dari / status", "Ke / jumlah simpul", "Sumber simpul / tujuan", "km",
                "Jam (model)", "km SITIA", "km jalan lain", "km tanpa data", "Volume (ton/th)"], rows,
           [10, 26, 30, 30, 36, 9, 10, 10, 12, 12, 13])

    ws = wb.create_sheet("Ruas + CER")
    rows = []
    for r in h["ruas"]:
        c = r.get("cer") or {}
        sk = c.get("skor") or {}
        rows.append([c.get("peringkat_dalam_rute"), _KATEGORI_LABEL[r["kategori"]], r["kelas"], r["nama"], r["layer"],
                     r["id_ruas"], r["no_koridor"], r["nama_koridor"], r["km_dilalui"], r["jumlah_leg"],
                     r["volume_melintas_ton"], _STATUS_CER.get(c.get("status"), c.get("status")), c.get("persen_mantap"),
                     c.get("titik_rawan_kecelakaan"), "ya" if c.get("kondisi_diskalakan") else None,
                     c.get("biaya_std_m"), c.get("biaya_std_per_km_m"), c.get("biaya_pemda_m"),
                     c.get("nilai_komoditas_melintas_rp"), sk.get("hpp"), sk.get("bok"), sk.get("pfa"), sk.get("wt"),
                     sk.get("acc"), sk.get("grk"), c.get("bobot_tersedia"), c.get("skor_manfaat"), c.get("skor_biaya"),
                     c.get("cer_usulan"), c.get("tot_lama"), c.get("c_lama"), c.get("cer_lama"),
                     c.get("peringkat_lama_dalam_rute")])
    lembar(ws, ["Peringkat CER usulan (dalam rute)", "Kategori", "Kelas jalan", "Nama ruas", "Layer", "ID ruas",
                "No. koridor SITIA", "Nama koridor", "km dilalui (unik)", "Jumlah leg", "Volume melintas (ton/th)",
                "Status CER", "% mantap", "Titik rawan kecelakaan (Blackspot/LRK, jalan nasional)",
                "Kondisi diskalakan ke panjang geometri", "Biaya standar (Rp M)", "Biaya standar per km (Rp M)", "Biaya Pemda SITIA (Rp M)",
                "Nilai komoditas melintas (Rp/th)", "Skor pangan", "Skor BOK", "Skor fasilitas", "Skor waktu tempuh",
                "Skor kecelakaan", "Skor emisi", "Bobot tersedia", "Skor manfaat (0-10)", "Skor biaya (0-10)",
                "CER usulan", "TOT metode lama", "C metode lama", "CER metode lama (per ruas)",
                "Peringkat CER lama (dalam rute)"], rows, [11, 18, 18, 36, 26, 14, 14, 36, 10, 8, 12, 22, 9, 12, 12, 12, 16] + [10] * 10)

    ws = wb.create_sheet("Pembanding Koridor")
    p = h["pembanding"]
    rows = [["Dilalui", d["no_koridor"], d["id_koridor"], d["nama_koridor"], d["jenis_produksi"], d["km_dilalui"],
             d["panjang_koridor_km"], d["persen_dipakai"], None, d["cer_koridor_lama"], d["peringkat_cer_lama"]]
            for d in p["dilalui"]]
    rows += [[f"Tidak dilalui (≤ {p['radius_km']} km)", d["no_koridor"], d["id_koridor"], d["nama_koridor"],
              d["jenis_produksi"], None, d["panjang_koridor_km"], None, d["jarak_ke_rute_km"], d["cer_koridor_lama"], None]
             for d in p["tidak_dilalui_sekitar"]]
    lembar(ws, ["Status", "No. koridor", "ID koridor", "Nama koridor", "Jenis produksi", "km dilalui",
                "Panjang koridor (km, di graf)", "% koridor dipakai rute", "Jarak ke rute (km)",
                "CER koridor (metode lama AWP-1)", "Peringkat CER lama"], rows, [20, 16, 10, 44, 18, 10, 14, 12, 12, 14, 16])

    ws = wb.create_sheet("Metode")
    rows = [[c] for c in h["catatan"] + h["cer_metode"]["catatan"]]
    rows += [[f"Bobot {k}: {v}"] for k, v in h["cer_metode"]["bobot"].items()]
    rows += [[f"Patokan pangan (HPP koridor maks nasional, Rp): {h['cer_metode']['patokan_pangan_hpp_maks_nasional_rp']}"],
             [f"Patokan komponen lain: {h['cer_metode']['patokan_lain']}"],
             ["Sumber: rantai_pasok.py; kajian & checklist di docs/VfM koridor/. Model eksperimental."]]
    lembar(ws, ["Catatan metode"], rows, [140])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
