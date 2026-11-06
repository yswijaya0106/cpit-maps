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
SNAP_TANPA_DATA_M = 100        # akses titik->jalan di atas ini dilaporkan "tanpa data"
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
        "label": "Padi", "asal": "Sawah / sentra padi",
        "tahap": [
            {"label": "Penggilingan padi", "jenis": ["penggilingan_padi"], "k": 2, "maks_jam": 3},
            {"label": "Gudang pangan (Bulog)", "jenis": ["gudang_pangan"], "k": 1, "maks_jam": 5},
            {"label": "Pasar", "jenis": ["pasar"], "k": 2, "maks_jam": 3},
        ]},
    "perikanan": {
        "label": "Perikanan", "asal": "Sentra / kampung nelayan",
        "tahap": [
            {"label": "TPI / pelabuhan perikanan", "jenis": ["tpi"], "k": 1, "maks_jam": 3},
            {"label": "Cold storage", "jenis": ["cold_storage"], "k": 1, "maks_jam": 3},
            {"label": "Pasar / pelabuhan (kapal)", "jenis": ["pasar", "pelabuhan"], "k": 2, "maks_jam": 4},
        ]},
    "kelapa_sawit": {
        "label": "Kelapa sawit", "asal": "Kebun sawit",
        "tahap": [
            {"label": "Pabrik kelapa sawit (TBS <= 24 jam)", "jenis": ["pks"], "k": 2, "maks_jam": 4},
            {"label": "Pelabuhan (CPO)", "jenis": ["pelabuhan"], "k": 1, "maks_jam": 10},
        ]},
    "jagung": {
        "label": "Jagung", "asal": "Sentra jagung",
        "tahap": [
            {"label": "Pengering", "jenis": ["pengering"], "k": 1, "maks_jam": 3},
            {"label": "Pabrik pakan", "jenis": ["pabrik_pakan"], "k": 1, "maks_jam": 6},
            {"label": "Pasar", "jenis": ["pasar"], "k": 2, "maks_jam": 3},
        ]},
    "bawang_merah": {
        "label": "Bawang merah", "asal": "Sentra bawang merah",
        "tahap": [
            {"label": "Gudang dingin (cold storage)", "jenis": ["cold_storage"], "k": 1, "maks_jam": 4},
            {"label": "Pasar induk", "jenis": ["pasar"], "k": 2, "maks_jam": 4},
        ]},
}

# JENIS_PROD (PETA KORIDOR / VfM "Jenis Produksi") -> kunci TEMPLAT
_KOMODITAS_DARI_PROD = [
    (re.compile(r"padi|beras|sawah", re.I), "padi"),
    (re.compile(r"sawit", re.I), "kelapa_sawit"),
    (re.compile(r"ikan|perikanan|udang|tambak", re.I), "perikanan"),
    (re.compile(r"jagung", re.I), "jagung"),
    (re.compile(r"bawang", re.I), "bawang_merah"),
]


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
            "kondisi": _kondisi_ada(r["bucket"], r["layer"], a),
            "id_koridor": a.get("ID_KORIDOR") if sitia else None,
            "no_koridor": a.get("NO_KORIDOR") if sitia else None,
            "nama_koridor": a.get("NAMA_KORID") if sitia else None,
            "id_ruas": a.get("ID_RUAS") if sitia else (a.get("LINKID") or a.get("KD_INF")),
            "status": a.get("STATUS_JAL") if sitia else None,
            "jenis_prod": a.get("JENIS_PROD") if sitia else None,
            "kabupaten": a.get("KABUPATEN_") if sitia else None,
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
        "fitur": fitur, "komp": komp, "utama": utama, "idx_snap": idx_snap, "simpul": simpul_out,
        "statistik": {
            "fitur_jalan": len(fitur), "fitur_koridor_sitia": len(koridor_idx), "node": N, "tepi": len(eu),
            "sambung_silang": n_silang, "sambung_ujung": n_ujung, "komponen_awal": n_komponen_awal,
            "komponen": len(ukuran), "komponen_besar": len({komp[i] for i in idx_snap}),
            "node_komponen_utama": ukuran[utama] if utama >= 0 else 0, "penghubung_tanpa_data": n_penghubung,
            "simpul": len(simpul_out), "detik_bangun": round(time.time() - t0, 1),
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
        else:
            kat = "sitia" if esitia[e] >= 0 else "jalan_lain"
            per_kelas[fitur[f]["kelas"]] += L
            fk = esitia[e] if esitia[e] >= 0 else f
            r = ruas.setdefault(fk, {"km": 0.0})
            r["km"] += L
        km[kat] += L
        tambah_pot(kat, a, b)
    if tepi and akses_akhir_m > SNAP_TANPA_DATA_M:
        pn = [round(nx_[tepi[-1][1]], 6), round(ny_[tepi[-1][1]], 6)]
        km["tanpa_data"] += akses_akhir_m / 1000; per_kelas["tanpa_data"] += akses_akhir_m / 1000
        tambah_pot("tanpa_data", pn, titik_akhir)
    return km, dict(per_kelas), ruas, potongan


def rute(provinsi, komoditas, lon, lat):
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
    aktif = [{"node": n_asal, "akses_m": akses_asal, "titik": titik_asal, "label": tpl["asal"], "leg": None}]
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
                       "ruas": ruas, "potongan": pot}
                legs.append(leg)
                # cabang yang bertemu di simpul yang sama tidak digandakan ke tahap berikutnya
                if all(b["node"] != node_t for b in baru):
                    baru.append({"node": node_t, "akses_m": s["snap_m"] or 0, "titik": titik_t, "label": leg["ke"],
                                 "leg": leg["id"]})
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
            a = agg.setdefault(fk, {"km": 0.0, "leg": set()})
            a["km"] += r["km"]; a["leg"].add(leg["id"])
    ruas_out = []
    for fk, a in sorted(agg.items(), key=lambda x: -x[1]["km"]):
        f = fitur[fk]
        ruas_out.append({
            "kategori": "sitia" if f["sitia"] else "jalan_lain", "kelas": KELAS_LABEL[f["kelas"]],
            "nama": f["nama"], "layer": f["layer"], "id_ruas": f["id_ruas"], "id_koridor": f["id_koridor"],
            "no_koridor": f["no_koridor"], "nama_koridor": f["nama_koridor"], "status_sitia": f["status"],
            "jenis_produksi_sitia": f["jenis_prod"], "kondisi_tersedia": bool(f["kondisi"]),
            "map_layer_id": f["map_layer_id"], "km_dilalui": round(a["km"], 2), "leg": sorted(a["leg"]),
        })
    total = {"sitia": 0.0, "jalan_lain": 0.0, "tanpa_data": 0.0}
    for leg in legs:
        for k, v in leg["km_kategori"].items():
            total[k] += v
    tot_km = sum(total.values())
    km_kondisi = sum(r["km_dilalui"] for r in ruas_out if r["kondisi_tersedia"])
    return {
        "provinsi": provinsi, "komoditas": komoditas, "komoditas_label": tpl["label"],
        "asal": {"titik": titik_asal, "akses_ke_jalan_m": round(akses_asal), "label": tpl["asal"]},
        "tahap": tahap_out, "leg": legs, "ruas": ruas_out,
        "ringkasan": {
            "km_total": round(tot_km, 2), "km_kategori": {k: round(v, 2) for k, v in total.items()},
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
