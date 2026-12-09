import asyncio
import io
import json
import re
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Optional

import anthropic
import openpyxl
import requests
from dotenv import load_dotenv
import os

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import geopandas as gpd
from pyproj import Geod
import shapely.wkt
from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

# Logika import/export xlsx usulan Inpres (COLUMN_MAP, upsert, export) tinggal
# satu di scripts/import_usulan_inpres.py — dipakai bersama oleh CLI dan
# endpoint /api/usulan-inpres/import|export di bawah.
sys.path.insert(0, str(BASE_DIR / "scripts"))
import import_usulan_inpres as usulan_xlsx  # noqa: E402
import import_penduduk_kecamatan as penduduk_xlsx  # noqa: E402
import import_bappenas_lokus_a as bappenas_lokus_xlsx  # noqa: E402
import scrape_lalu_lintas_udara_bandara as lalu_lintas_udara_scraper  # noqa: E402

from db import db_cursor  # noqa: E402
import psycopg.errors  # noqa: E402  (LockNotAvailable di data_tables)
from map_layer_labels import map_layer_label as _map_layer_label  # noqa: E402
from shp_kolom import shp_nama_kolom_aman as _shp_nama_kolom_aman  # noqa: E402
import auth  # noqa: E402
import chat_providers  # noqa: E402
import chat_dataset  # noqa: E402
import chat_keluaran  # noqa: E402
import chat_kuota  # noqa: E402
import chat_tugas  # noqa: E402
import chat_unggahan  # noqa: E402
import cer_awp1  # noqa: E402
import rantai_pasok  # noqa: E402
import wilayah_pulau  # noqa: E402
import road_safety  # noqa: E402
import urban_darat  # noqa: E402
import rak_llaj  # noqa: E402
from shared_cache import SharedCache, kunci_startup, lepas_kunci_startup  # noqa: E402
import map_print  # noqa: E402
# _llm_plain/_plain_* (penilaian Bappenas AI) masih tinggal di app.py dan
# butuh konstanta model/URL yang ikut pindah ke chat_providers saat refactor
# Fase 2 — tanpa import ini semua fitur AI Bappenas NameError.
from chat_providers import (  # noqa: E402
    GROQ_MODEL, GROQ_API_URL, GROK_MODEL, GROK_API_URL,
    OPENAI_MODEL, CLAUDE_MODEL, GEMINI_MODEL, DEEPSEEK_MODEL, DEEPSEEK_API_URL,
)

app = FastAPI(title="Route to SHP Converter")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
# Kompresi respons (GeoJSON layer peta bisa ~10MB mentah, mis. Jalan
# Nasional -- teks JSON terstruktur/berulang biasanya kompres 70-90%,
# jauh lebih terasa di intranet/LAN drpd naikkan CPU sedikit di server).
# minimum_size supaya respons kecil (mis. endpoint status) tidak ikut
# kena overhead gzip yang tak sepadan.
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.on_event("startup")
async def _warm_ijd_bulk_cache_nasional():
    """Pra-hitung skor IJD nasional 2026 (_ijd_score_bulk_rows, di-cache di
    _ijd_bulk_cache) di background begitu server nyala, supaya user PERTAMA
    yang buka Preview Export/Dashboard "Semua provinsi (Nasional)" tidak
    kena tunggu ~53 detik "Menghitung skor..." (lihat CLAUDE.md soal
    optimasi query spasial D Koridor 28 Jul 2026 -- 53 detik itu SEKALI per
    proses server, cache-nya hilang tiap restart, makanya di-warm di sini).
    Dijalankan via run_in_executor (bukan langsung di-await) supaya proses
    startup FastAPI sendiri tidak ikut molor 53 detik -- server tetap
    langsung menerima request lain selagi ini jalan di thread terpisah;
    request pertama yang KEBETULAN nyerempet sebelum warm-up selesai tetap
    akan menunggu wajar (bukan bug, cuma race biasa antara warm-up & user).
    Kegagalan (mis. DB belum siap) sengaja diredam -- ini optimasi cache,
    bukan bagian kritis start-up, tidak boleh bikin server gagal nyala.

    3 Okt 2026: SEMUA warm-up startup (skor IJD nasional, profil Road Safety &
    Urban-Darat, cache disk layer peta, geometri peta Program IJD) kini jalan
    BERURUTAN di SATU thread dan hanya di SATU worker (kunci_startup). Dulu tiap
    worker menjalankan 5 hitungan berat paralel -> ~9 hitungan sekaligus di
    staging 2 core, load ~9 selama ~6 menit, aplikasi terasa macet tiap restart.
    Hasilnya disimpan lewat shared_cache.SharedCache (disk), jadi worker lain
    cukup memuat file, tidak menghitung ulang."""
    loop = asyncio.get_event_loop()

    def _warm_semua():
        if not kunci_startup():
            return  # worker lain sudah/sedang menjalankan warm-up
        try:
            for nama, fn in (
                ("skor IJD nasional", lambda: _ijd_score_bulk_rows([], 2026)),
                ("profil road safety", road_safety.get_sheets),
                ("profil urban & darat", urban_darat.get_sheets),
                ("layer peta populer", _warm_map_layer_cache),
                ("geometri peta Program IJD", _warm_program_geom),
                ("graf jalan Koridor Komoditas", _warm_rantai_pasok),
            ):
                mulai = time.time()
                try:
                    fn()
                    print(f"  [warm-cache] {nama}: {time.time() - mulai:.0f} dtk")
                except Exception as e:  # noqa: BLE001
                    print(f"  [warm-cache] gagal pra-hitung {nama}: {e}")
        finally:
            lepas_kunci_startup()

    loop.run_in_executor(None, _warm_semua)


def _warm_rantai_pasok():
    """Graf jalan Koridor Komoditas (rantai_pasok.py): bangun pertama ±20-30 dtk, muat dari cache
    disk ±5 dtk per worker. Dilewati kalau tabel simpul belum ada."""
    with db_cursor() as cur:
        cur.execute("SELECT to_regclass('simpul_rantai_pasok') IS NOT NULL AS ada")
        if not cur.fetchone()["ada"]:
            return
    for provinsi in rantai_pasok.PROVINSI_PILOT:
        rantai_pasok.graf(provinsi)


# APP_USERNAME/APP_PASSWORD (.env) TIDAK LAGI dipakai sbg kredensial aktif --
# sejak tabel users (scripts/schema_users.sql) ditambahkan, nilainya cuma
# dipakai SEKALI sbg seed akun admin pertama (_seed_initial_admin_user() di
# bawah), begitu users terisi keduanya diabaikan. Tetap dibaca dari .env
# (bukan dihapus) supaya migrasi dari instalasi lama tidak butuh langkah
# manual -- .env yang sudah ada otomatis jadi akun admin pertama.
APP_USERNAME = os.getenv("APP_USERNAME")
APP_PASSWORD = os.getenv("APP_PASSWORD")

_USERS_SCHEMA_PATH = Path(__file__).resolve().parent / "scripts" / "schema_users.sql"


@app.on_event("startup")
async def _seed_initial_admin_user():
    """Buat tabel users (idempotent) + seed 1 akun admin dari APP_USERNAME/
    APP_PASSWORD kalau tabelnya masih kosong -- migrasi mulus dari basic
    auth lama (kredensial tunggal di .env) ke multi-user role-based tanpa
    langkah manual. Kalau APP_USERNAME/PASSWORD kosong DAN tabel users juga
    kosong, auth tetap nonaktif sepenuhnya (lihat basic_auth_middleware) --
    sama semangatnya dgn "nonaktif otomatis tanpa konfigurasi eksplisit"
    yang lama. Kegagalan (mis. DB belum siap) sengaja diredam, sama pola
    dgn _warm_ijd_bulk_cache_nasional -- bukan bagian kritis start-up."""
    try:
        with db_cursor() as cur:
            cur.execute(_USERS_SCHEMA_PATH.read_text(encoding="utf-8"))
            cur.execute("SELECT 1 FROM users LIMIT 1")
            if cur.fetchone() is None and APP_USERNAME and APP_PASSWORD:
                cur.execute(
                    "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, 'admin')",
                    (APP_USERNAME, auth.hash_password(APP_PASSWORD)),
                )
                print(f"  [auth] tabel users kosong -- akun admin awal '{APP_USERNAME}' dibuat dari .env")
    except Exception as e:
        print(f"  [auth] gagal setup tabel users (auth nonaktif sampai DB siap): {e}")


def _lookup_user_role(username: str, password: str):
    """None kalau username/password salah, else role ('admin'|'user')."""
    if not username:
        return None
    try:
        with db_cursor() as cur:
            cur.execute("SELECT password_hash, role FROM users WHERE username=%s", (username,))
            row = cur.fetchone()
    except Exception:
        return None
    if row and auth.verify_password(password, row["password_hash"]):
        return row["role"]
    return None


def _resolve_identity(request: Request):
    """None kalau tidak ada sesi valid, else {"username","role"}. CUMA cookie
    sesi (dari form login, POST /api/auth/login) -- Basic Auth header
    SENGAJA TIDAK didukung lagi (dicoba sbg fallback saat pertama pindah ke
    form login, 21 Aug 2026, lalu dicabut hari yang sama): browser yang
    pernah diberi kredensial Basic Auth (mis. dari popup lama sebelum ada
    form ini) MENYIMPAN & mengirim ulang header itu otomatis di request
    berikutnya tanpa diminta -- itu bikin logout kelihatan "tidak berfungsi"
    (cookie sesi kehapus, tapi browser diam-diam login lagi lewat Basic Auth
    yang ke-cache). Kalau butuh akses via script/curl, POST /api/auth/login
    dulu (simpan cookie-nya, mis. curl -c cookies.txt -b cookies.txt) --
    bukan lagi curl -u user:pass."""
    token = request.cookies.get("session")
    if token:
        return auth.verify_session_token(token)
    return None


# Path yang TIDAK digerbang meski tabel users terisi -- file statis (shell
# SPA + form login-nya sendiri harus bisa dimuat sebelum login) dan endpoint
# login/status itu sendiri (kalau ikut digerbang, mustahil login pertama
# kali). Endpoint API lain SEMUA butuh sesi valid.
_AUTH_EXEMPT_PATHS = {"/api/auth/login", "/api/auth/me"}

# Role 'umum' (4 Okt 2026, deck "20261002 Preparation, Implementation and
# Validation of IJD" hal. 5): akun umum boleh melihat data (termasuk data usulan
# IJD, Riwayat Program, Tren Biaya) tapi TIDAK hasil penilaian -- skor IJD A-E,
# NPR, Prioritas Nasional, Pagu Provinsi/alokasi 2 lapis, Laporan/Lokasi
# Prioritas, Penilaian Bappenas, dan acuan biaya Mahal/Wajar/Murah. Ditegakkan
# di middleware (satu tempat) supaya route baru di keluarga path yg sama ikut
# tertutup. Role 'user' TIDAK dibatasi (perilaku lama dipertahankan); 'admin'
# tetap satu-satunya yg boleh import. Chat: lihat _PERAN di chat_providers.py.
_PATH_PENILAIAN = re.compile(
    r"^/api/("
    r"usulan-inpres/(\d+/)?(ijd-score|npr|skor-prioritas-nasional|penilaian-bappenas|biaya-acuan)(/|$)"
    r"|(prioritas-nasional|pagu-provinsi|alokasi-2-lapis|laporan-daerah-prioritas|biaya-konstruksi/acuan|cer-awp1"
    r"|rantai-pasok)(/|$)"
    r"|data/(penilaian_bappenas_ai|cer_awp1_koridor|rantai_pasok_rekap_koridor)(/|$)"
    r")"
)
ROLE_TANPA_PENILAIAN = {"umum"}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Gerbang login utk seluruh /api/* (statis TIDAK digerbang -- lihat
    _AUTH_EXEMPT_PATHS), diverifikasi terhadap tabel users. Form login
    kustom (bukan lagi popup Basic Auth bawaan browser) tersimpan sesi
    lewat cookie ber-tanda-tangan (auth.create_session_token) yang diset
    POST /api/auth/login.

    Nonaktif otomatis kalau tabel users kosong/tidak ada (mis. DB belum
    terhubung, atau instalasi baru tanpa APP_USERNAME/PASSWORD di .env utk
    di-seed) -- sama semangatnya dgn perilaku lama "nonaktif tanpa
    konfigurasi eksplisit", supaya alur dev lokal tanpa PostgreSQL tidak
    berubah. Route handler yang butuh role tertentu (mis. admin-only) baca
    request.state.role, diisi di sini saat auth berhasil.
    """
    path = request.url.path
    if not path.startswith("/api/") or path in _AUTH_EXEMPT_PATHS:
        return await call_next(request)

    try:
        with db_cursor() as cur:
            cur.execute("SELECT 1 FROM users LIMIT 1")
            any_user = cur.fetchone() is not None
    except Exception:
        any_user = False

    if not any_user:
        return await call_next(request)

    identity = _resolve_identity(request)
    if identity:
        request.state.username = identity["username"]
        request.state.role = identity["role"]
        if identity["role"] in ROLE_TANPA_PENILAIAN and _PATH_PENILAIAN.match(path):
            return JSONResponse(status_code=403, content={
                "detail": "Akun umum tidak memiliki akses ke hasil penilaian IJD. Hubungi admin untuk akses SiJalan."})
        return await call_next(request)

    # SENGAJA tanpa header WWW-Authenticate (beda dari basic_auth_middleware
    # lama) -- kalau ada, browser memunculkan popup login bawaan di ATAS
    # form login kustom kita, dua UI login tumpang tindih. Tanpa header itu,
    # fetch() di frontend cukup dapat status 401 polos, ditangani JS (lihat
    # applyAuthRestrictions/initAuth di state.js) dgn menampilkan form kita.
    return JSONResponse(status_code=401, content={"detail": "Belum login"})


def _require_admin(request: Request):
    """Dipanggil di awal route yang cuma boleh diakses role admin (mis.
    import xlsx usulan IJD) -- 403 kalau bukan admin. Kalau auth nonaktif
    (tabel users kosong, lihat auth_middleware), request.state.role
    tidak pernah di-set -- getattr default None LOLOS di sini dgn sengaja,
    supaya dev lokal tanpa auth tidak ikut terkunci."""
    role = getattr(request.state, "role", None)
    if role is not None and role != "admin":
        raise HTTPException(403, "Hanya admin yang bisa melakukan aksi ini")


class LoginRequest(BaseModel):
    username: str
    password: str


_SESSION_COOKIE_KW = {
    "key": "session",
    "httponly": True,
    "samesite": "lax",
    "max_age": auth.SESSION_TTL_SECONDS,
    # secure=False sengaja -- app ini juga dipakai lewat http:// polos di
    # jaringan internal (lihat docs/deployment_production.md), bukan cuma
    # https. Kalau di-deploy di belakang TLS publik, aktifkan secure=True.
}


@app.post("/api/auth/login")
def auth_login(payload: LoginRequest, response: Response):
    role = _lookup_user_role(payload.username, payload.password)
    if not role:
        raise HTTPException(401, "Username atau password salah")
    token = auth.create_session_token(payload.username, role)
    response.set_cookie(value=token, **_SESSION_COOKIE_KW)
    return {"username": payload.username, "role": role}


@app.post("/api/auth/logout")
def auth_logout(response: Response):
    response.delete_cookie("session")
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(request: Request, response: Response):
    # Status login TIDAK BOLEH ke-cache browser -- kalau ke-cache, logout
    # (baru habis reload) bisa kelihatan "nyangkut" balikin sesi lama.
    response.headers["Cache-Control"] = "no-store"
    try:
        with db_cursor() as cur:
            cur.execute("SELECT 1 FROM users LIMIT 1")
            auth_required = cur.fetchone() is not None
    except Exception:
        auth_required = False
    identity = _resolve_identity(request) if auth_required else None
    return {
        "username": identity["username"] if identity else None,
        "role": identity["role"] if identity else None,
        "auth_required": auth_required,
    }


class Segment(BaseModel):
    segment_id: int
    road_name: Optional[str] = ""
    road_type: Optional[str] = ""
    distance_km: Optional[float] = 0
    duration_min: Optional[float] = 0
    bearing: Optional[float] = None
    start_lat: float
    start_lng: float
    end_lat: float
    end_lng: float


class RoutePayload(BaseModel):
    route_id: str
    route_name: str
    alternative: int
    transport_mode: str
    distance_km: float
    duration_min: float
    coordinates: List[List[float]]  # [[lat, lng], ...]
    segments: Optional[List[Segment]] = []


class ExportRequest(BaseModel):
    format: str
    routes: List[RoutePayload]


class RoadClassRequest(BaseModel):
    coordinates: List[List[float]]  # [[lat, lng], ...]


class RegionQuery(BaseModel):
    provinsi: Optional[str] = None
    kabupaten_kota: Optional[str] = None


class UsulanNearbyRequest(BaseModel):
    regions: List[RegionQuery]


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant"
    text: str


class ChatRequest(BaseModel):
    messages: List[ChatMessage]
    context: Optional[dict] = None
    # Pilihan model di panel chat: "claude" / "deepseek" (hanya provider itu, tanpa
    # cadangan) atau kosong/"otomatis" (rantai cadangan biasa, chat_providers._chat_providers).
    provider: Optional[str] = None


@app.get("/api/config")
def get_config():
    key = os.getenv("GOOGLE_MAPS_API_KEY", "")
    if not key:
        raise HTTPException(500, "GOOGLE_MAPS_API_KEY belum diset di file .env")
    return {"googleMapsApiKey": key}


def _routes_to_geodataframe(routes: List[RoutePayload]) -> gpd.GeoDataFrame:
    records = []
    for r in routes:
        line = LineString([(lng, lat) for lat, lng in r.coordinates])
        records.append({
            "route_id": r.route_id,
            "route_name": r.route_name[:80],
            "distance_km": round(r.distance_km, 3),
            "duration_min": round(r.duration_min, 2),
            "transport_mode": r.transport_mode,
            "alternative": r.alternative,
            "geometry": line,
        })
    return gpd.GeoDataFrame(records, geometry="geometry", crs="EPSG:4326")


def _build_geojson(routes: List[RoutePayload]) -> dict:
    gdf = _routes_to_geodataframe(routes)
    return json.loads(gdf.to_json())


def _build_vertex_csv(routes: List[RoutePayload]) -> str:
    lines = ["route_id,route_name,alternative,seq,lat,lng"]
    for r in routes:
        for seq, (lat, lng) in enumerate(r.coordinates):
            lines.append(f'{r.route_id},"{r.route_name}",{r.alternative},{seq},{lat},{lng}')
    return "\n".join(lines)


def _build_gpx(routes: List[RoutePayload]) -> str:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="analytic-maps" xmlns="http://www.topografix.com/GPX/1/1">',
    ]
    for r in routes:
        parts.append(f'  <trk><name>{r.route_name}</name><trkseg>')
        for lat, lng in r.coordinates:
            parts.append(f'    <trkpt lat="{lat}" lon="{lng}"></trkpt>')
        parts.append('  </trkseg></trk>')
    parts.append('</gpx>')
    return "\n".join(parts)


def _build_wkt(routes: List[RoutePayload]) -> str:
    lines = ["route_id|route_name|alternative|transport_mode|distance_km|duration_min|wkt"]
    for r in routes:
        line = LineString([(lng, lat) for lat, lng in r.coordinates])
        lines.append(
            f"{r.route_id}|{r.route_name}|{r.alternative}|{r.transport_mode}|"
            f"{r.distance_km}|{r.duration_min}|{line.wkt}"
        )
    return "\n".join(lines)


@app.post("/api/peta/cetak")
def cetak_peta(payload: map_print.CetakPetaRequest, request: Request):
    """Cetak tampilan peta saat ini ke PDF/DOCX: basemap + layer overlay aktif
    + rute/usulan yg tergambar, label fitur, legenda, info peta, peta indeks,
    dan lampiran tabel atribut. Fitur & gayanya dikirim frontend
    (static/js/print-map.js); logika render/tata letak di map_print.py."""
    ident = _resolve_identity(request) or {}
    try:
        konten, media, nama = map_print.cetak(payload, ident.get("username"))
    except Exception as e:  # noqa: BLE001 -- tampilkan penyebabnya ke pengguna
        raise HTTPException(500, f"Gagal membuat berkas cetak peta: {e}")
    return Response(konten, media_type=media, headers={"Content-Disposition": f'attachment; filename="{nama}"'})


@app.post("/api/export")
def export_route(payload: ExportRequest):
    if not payload.routes:
        raise HTTPException(400, "Tidak ada rute untuk diekspor")

    fmt = payload.format.lower()

    if fmt == "geojson":
        content = json.dumps(_build_geojson(payload.routes), ensure_ascii=False, indent=2)
        return StreamingResponse(
            io.BytesIO(content.encode("utf-8")),
            media_type="application/geo+json",
            headers={"Content-Disposition": "attachment; filename=route.geojson"},
        )

    if fmt == "csv":
        content = _build_vertex_csv(payload.routes)
        return StreamingResponse(
            io.BytesIO(content.encode("utf-8")),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=route_vertices.csv"},
        )

    if fmt == "gpx":
        content = _build_gpx(payload.routes)
        return StreamingResponse(
            io.BytesIO(content.encode("utf-8")),
            media_type="application/gpx+xml",
            headers={"Content-Disposition": "attachment; filename=route.gpx"},
        )

    if fmt == "wkt":
        content = _build_wkt(payload.routes)
        return StreamingResponse(
            io.BytesIO(content.encode("utf-8")),
            media_type="text/plain",
            headers={"Content-Disposition": "attachment; filename=route.wkt"},
        )

    if fmt == "shp":
        gdf = _routes_to_geodataframe(payload.routes)
        with TemporaryDirectory() as tmp:
            shp_path = Path(tmp) / "route.shp"
            gdf.to_file(shp_path, driver="ESRI Shapefile", engine="pyogrio")

            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in Path(tmp).glob("route.*"):
                    zf.write(f, arcname=f.name)
            zip_buffer.seek(0)
            return StreamingResponse(
                zip_buffer,
                media_type="application/zip",
                headers={"Content-Disposition": "attachment; filename=route_shp.zip"},
            )

    raise HTTPException(400, f"Format tidak dikenal: {fmt}")


OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

# Approximate mapping from OSM `highway` tags to Indonesia's legal road
# hierarchy. OSM doesn't carry the official PUPR classification, so this is
# a best-effort estimate, not authoritative data.
HIGHWAY_CLASSIFICATION = {
    "motorway": "Jalan Nasional / Tol (perkiraan)",
    "motorway_link": "Jalan Nasional / Tol (perkiraan)",
    "trunk": "Jalan Nasional (perkiraan)",
    "trunk_link": "Jalan Nasional (perkiraan)",
    "primary": "Jalan Nasional/Provinsi (perkiraan)",
    "primary_link": "Jalan Nasional/Provinsi (perkiraan)",
    "secondary": "Jalan Provinsi (perkiraan)",
    "secondary_link": "Jalan Provinsi (perkiraan)",
    "tertiary": "Jalan Kabupaten/Kota (perkiraan)",
    "tertiary_link": "Jalan Kabupaten/Kota (perkiraan)",
    "unclassified": "Jalan Kabupaten/Kota (perkiraan)",
    "residential": "Jalan Desa/Lingkungan (perkiraan)",
    "living_street": "Jalan Desa/Lingkungan (perkiraan)",
    "service": "Jalan Lingkungan/Service (perkiraan)",
}

_GEOD = Geod(ellps="WGS84")


def _pick_sample_indices(n: int, max_samples: int) -> list:
    if n <= max_samples:
        return list(range(n))
    step = n / max_samples
    return sorted({int(i * step) for i in range(max_samples)} | {n - 1})


def _classify_highway(tag: Optional[str]) -> str:
    return HIGHWAY_CLASSIFICATION.get(tag, "Tidak diketahui")


@app.post("/api/analyze/road-classification")
def analyze_road_classification(payload: RoadClassRequest):
    coords = payload.coordinates
    if len(coords) < 2:
        raise HTTPException(400, "Rute terlalu pendek untuk dianalisis")

    sample_idx = _pick_sample_indices(len(coords), 60)
    samples = [coords[i] for i in sample_idx]
    coord_str = ",".join(f"{lat},{lng}" for lat, lng in samples)

    query = f"""
    [out:json][timeout:25];
    way(around:30,{coord_str})[highway];
    out tags geom;
    """

    data = None
    last_error = None
    for mirror_url in OVERPASS_MIRRORS:
        try:
            resp = requests.post(
                mirror_url,
                data={"data": query},
                headers={
                    "User-Agent": "analytic-maps/1.0 (RouteGIS road classification)",
                    "Accept": "application/json",
                },
                timeout=25,
            )
            resp.raise_for_status()
            data = resp.json()
            break
        except requests.RequestException as e:
            last_error = e
            continue

    if data is None:
        raise HTTPException(
            502,
            f"Semua server Overpass API (OpenStreetMap) sedang tidak dapat diakses/overload: {last_error}",
        )

    way_lines = []
    for way in data.get("elements", []):
        geom = way.get("geometry")
        if not geom or len(geom) < 2:
            continue
        line = LineString([(pt["lon"], pt["lat"]) for pt in geom])
        tags = way.get("tags", {})
        way_lines.append((line, tags.get("highway"), tags.get("ref"), tags.get("name")))

    tree = STRtree([wl[0] for wl in way_lines]) if way_lines else None
    threshold_deg = 0.0007  # ~75m at the equator

    def classify_point(lat, lng):
        if not tree:
            return "Tidak diketahui", None, None
        pt = Point(lng, lat)
        idx = tree.nearest(pt)
        line, highway_tag, ref_tag, name_tag = way_lines[idx]
        if pt.distance(line) > threshold_deg:
            return "Tidak diketahui", None, None
        return _classify_highway(highway_tag), ref_tag, name_tag

    per_vertex = [classify_point(lat, lng) for lat, lng in coords]

    # Aggregate into contiguous runs with real distance (meters) via geodesic calc.
    runs = []
    total_km = 0.0
    for i in range(len(coords) - 1):
        (lat1, lng1), (lat2, lng2) = coords[i], coords[i + 1]
        _, _, dist_m = _GEOD.inv(lng1, lat1, lng2, lat2)
        dist_km = dist_m / 1000
        total_km += dist_km
        label, ref, name = per_vertex[i]
        if runs and runs[-1]["road_type"] == label:
            runs[-1]["distance_km"] += dist_km
            if name and not runs[-1]["road_name"]:
                runs[-1]["road_name"] = name
        else:
            runs.append({"road_type": label, "road_name": name or "", "ref": ref or "", "distance_km": dist_km})

    summary = {}
    for r in runs:
        summary[r["road_type"]] = summary.get(r["road_type"], 0) + r["distance_km"]

    summary_list = [
        {
            "road_type": k,
            "distance_km": round(v, 3),
            "percentage": round((v / total_km * 100) if total_km else 0, 1),
        }
        for k, v in sorted(summary.items(), key=lambda kv: -kv[1])
    ]

    for r in runs:
        r["distance_km"] = round(r["distance_km"], 3)

    return {"total_km": round(total_km, 3), "segments": runs, "summary": summary_list}


USULAN_LIST_FIELDS = """
    id, provinsi, kabupaten_kota, nama_ruas, nama_kegiatan, kode_ruas,
    jenis_penanganan, status_ruas, panjang_ruas_km, panjang_penanganan_pemda, alokasi_usulan_pemda,
    prioritas, seleksi_sistem, verifikasi_balai, kapasitas_fiskal,
    tematik_kawasan_pemda, kondisi_baik_km, kondisi_sedang_km,
    kondisi_ringan_km, kondisi_berat_km, kondisi_jembatan,
    (kml_original_url IS NOT NULL) AS has_geometry
"""


@app.post("/api/usulan-inpres/nearby")
def usulan_inpres_nearby(payload: UsulanNearbyRequest):
    """Cari usulan Inpres Jalan/Jembatan (SITIA Bina Marga) yang berada di
    provinsi/kabupaten-kota yang dilalui rute. Pencocokan berbasis wilayah
    administratif (bukan geometri presisi), karena hanya sebagian usulan yang
    punya data KML dan rute jalan raya bisa melintasi banyak ruas sekaligus."""
    seen_regions = []
    for r in payload.regions:
        if not r.provinsi and not r.kabupaten_kota:
            continue
        key = (r.provinsi or "", r.kabupaten_kota or "")
        if key not in seen_regions:
            seen_regions.append(key)

    if not seen_regions:
        return {"regions_matched": 0, "usulan": []}

    results = []
    seen_ids = set()
    with db_cursor() as cur:
        for provinsi, kabupaten_kota in seen_regions:
            conditions = []
            params = []
            if provinsi:
                conditions.append("provinsi ILIKE %s")
                params.append(f"%{provinsi}%")
            if kabupaten_kota:
                conditions.append("kabupaten_kota ILIKE %s")
                params.append(f"%{kabupaten_kota}%")
            where_clause = " AND ".join(conditions)
            cur.execute(
                f"""
                SELECT {USULAN_LIST_FIELDS}
                FROM usulan_inpres
                WHERE {where_clause}
                ORDER BY (seleksi_sistem = 'LULUS') DESC, prioritas ASC, alokasi_usulan_pemda DESC
                LIMIT 15
                """,
                params,
            )
            for row in cur.fetchall():
                if row["id"] in seen_ids:
                    continue
                seen_ids.add(row["id"])
                results.append(row)

    return {"regions_matched": len(seen_regions), "usulan": results}


@app.get("/api/usulan-inpres/provinsi")
def usulan_inpres_provinsi_list():
    with db_cursor() as cur:
        cur.execute(
            """
            SELECT provinsi, COUNT(*) AS jumlah
            FROM usulan_inpres
            WHERE provinsi IS NOT NULL
            GROUP BY provinsi
            ORDER BY provinsi ASC
            """
        )
        return cur.fetchall()


@app.get("/api/usulan-inpres/kabupaten")
def usulan_inpres_kabupaten_list(provinsi: Optional[str] = None):
    where_clause = "WHERE kabupaten_kota IS NOT NULL"
    params: list = []
    if provinsi:
        where_clause += " AND provinsi = %s"
        params.append(provinsi)
    with db_cursor() as cur:
        cur.execute(
            f"""
            SELECT kabupaten_kota, COUNT(*) AS jumlah
            FROM usulan_inpres
            {where_clause}
            GROUP BY kabupaten_kota
            ORDER BY kabupaten_kota ASC
            """,
            params,
        )
        return cur.fetchall()


@app.get("/api/usulan-inpres")
def usulan_inpres_list(
    provinsi: Optional[str] = None,
    kabupaten_kota: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
):
    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    conditions = []
    params: list = []
    if provinsi:
        conditions.append("provinsi = %s")
        params.append(provinsi)
    if kabupaten_kota:
        conditions.append("kabupaten_kota ILIKE %s")
        params.append(f"%{kabupaten_kota}%")
    if q:
        like = f"%{q}%"
        conditions.append("(nama_ruas ILIKE %s OR nama_kegiatan ILIKE %s OR kode_ruas ILIKE %s)")
        params.extend([like, like, like])
    where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    with db_cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS total FROM usulan_inpres {where_clause}", params)
        total = cur.fetchone()["total"]
        cur.execute(
            f"""
            SELECT {USULAN_LIST_FIELDS}
            FROM usulan_inpres
            {where_clause}
            ORDER BY (seleksi_sistem = 'LULUS') DESC, prioritas ASC, alokasi_usulan_pemda DESC
            LIMIT %s OFFSET %s
            """,
            params + [limit, offset],
        )
        rows = cur.fetchall()

    return {"total": total, "limit": limit, "offset": offset, "usulan": rows}


@app.get("/api/usulan-inpres/{usulan_id}")
def usulan_inpres_detail(usulan_id: int):
    with db_cursor() as cur:
        cur.execute("SELECT * FROM usulan_inpres WHERE id = %s", (usulan_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Usulan tidak ditemukan")
        cur.execute(
            "SELECT jenis_dokumen, url FROM usulan_dokumen WHERE usulan_id = %s",
            (usulan_id,),
        )
        row["dokumen"] = cur.fetchall()
    return row


@app.post("/api/usulan-inpres/import")
def usulan_inpres_import(request: Request, file: UploadFile = File(...)):
    """Upsert xlsx usulan (format SITIA) ke database: ID yang sudah ada
    di-update, yang belum ada di-insert. Kolom geometri hasil fetch KML
    tidak disentuh. Admin-only (lihat _require_admin) -- role 'user' cuma
    boleh melihat data, tidak boleh import."""
    _require_admin(request)
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(400, "File harus berformat .xlsx")
    conn = usulan_xlsx.connect()
    try:
        usulan_xlsx.run_schema(conn)
        try:
            stats = usulan_xlsx.upsert_xlsx(file.file, conn)
        except ValueError as exc:  # kolom wajib tidak ada
            raise HTTPException(400, str(exc))
    finally:
        conn.close()
    _ijd_bulk_cache.clear()  # usulan_inpres berubah -> skor bulk kadaluarsa (sama pola dgn import bappenas_lokus_a)
    _npr_bulk_cache.clear()
    return {"filename": file.filename, **stats}


@app.get("/api/usulan-inpres/export/xlsx")
def usulan_inpres_export():
    """Unduh seluruh isi usulan_inpres sebagai xlsx dengan tata letak kolom
    yang sama dengan file sumber SITIA (bisa di-import balik)."""
    buf = io.BytesIO()
    usulan_xlsx.export_xlsx(buf)
    buf.seek(0)
    fname = f"usulan_inpres_export_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@app.post("/api/penduduk-kecamatan/import")
def penduduk_kecamatan_import(file: UploadFile = File(...)):
    """Upsert xlsx master ID wilayah + jumlah penduduk per kecamatan (format
    "3_ID dan Jumlah Penduduk Indonesia") ke tabel penduduk_kecamatan."""
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(400, "File harus berformat .xlsx")
    conn = penduduk_xlsx.connect()
    try:
        penduduk_xlsx.run_schema(conn)
        try:
            stats = penduduk_xlsx.upsert_xlsx(file.file, conn)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    finally:
        conn.close()
    return {"filename": file.filename, **stats}


# --- Penampil data tabel database (topbar "Data") ---
# Whitelist nama tabel -> label tampilan; menghindari akses tabel arbitrer.
DATA_TABLES = {
    "usulan_inpres": "Usulan Inpres (SITIA)",
    "usulan_dokumen": "Dokumen Usulan",
    "penduduk_kecamatan": "Penduduk per Kecamatan (Nasional 2025)",
    "bps_kecamatan_demografi": "Demografi Kecamatan (Dalam Angka)",
    "bps_kabupaten_padi": "Padi per Kab/Kota (Dalam Angka)",
    "bps_kabupaten_kendaraan": "Kendaraan per Kab/Kota (Dalam Angka)",
    "bps_kabupaten_jalan": "Jalan per Kab/Kota (Dalam Angka)",
    "bps_kabupaten_indeks_penanaman": "Indeks Penanaman per Kab/Kota (Kertas Kerja)",
    "bps_kecamatan_potensi_tematik": "Potensi Tematik Kecamatan (Dalam Angka)",
    "si_panjang_jalan_provinsi": "Panjang Jalan per Provinsi (SI 2026)",
    "si_kendaraan_provinsi": "Kendaraan per Provinsi (SI 2026)",
    "si_lahan_sawah_provinsi": "Lahan Baku Sawah per Provinsi (SI 2026)",
    "ijd_scoring_rules": "Kaidah Skoring IJD",
    "dpp_ijd_2025": "DPP IJD TA 2025 (BA + DPP)",
    "program_ijd_riwayat": "Riwayat Program IJD 2023-2026 (DPP Final, Revisi R1)",
    "paket_ls_bina_marga": "Paket LS Bina Marga per Provinsi/Satker TA 2021-2025 (DIPA Akhir, Rp)",
    "pelabuhan_ripn": "Pelabuhan Laut RIPN: Umum (Hierarki) & Terminal Khusus TERSUS/TUKS",
    "pelabuhan_kinerja": "Kinerja Pelabuhan Laut 2021-2024 per Pelabuhan RIPN (BPS)",
    "pelabuhan_fasilitas_komponen": "Fasilitas Pelabuhan Laut per Komponen (Dermaga, Gudang, Lapangan)",
    "sbsn_kegiatan_djbm": "Paket SBSN Ditjen Bina Marga TA 2015-2026 (Pagu/Kontrak/Realisasi, Rp)",
    "angkutan_bersubsidi_2026": "Kebutuhan Angkutan Bersubsidi 2026 per Kab/Kota + Kandidat Tier MYC (Latihan Bappenas, Draf)",
    "wilayah_mapping": "Pemetaan Wilayah SITIA ↔ Kode BPS",
    "kecamatan_data_turunan": "Data Turunan Kecamatan (C.A1/C.A3)",
    "penilaian_bappenas_ai": "Draf Penilaian Bappenas (AI)",
    "bappenas_lokus_a": "Lokus Aspek A Bappenas (Prioritas & Nilai Strategis)",
    "kawasan_tematik": "Kawasan Tematik (A3 IJD)",
    "kemantapan_ijd_2026": "Kemantapan Jalan IJD 2026 (G8.A2)",
    "bappenas_koridor": "Daftar Koridor Bappenas Admin",
    "bps_kecamatan_produksi_komoditas": "Produksi Komoditas Perkebunan per Kecamatan (Dalam Angka)",
    "bps_lhr_ruas_nasional": "LHR/AADT per Ruas Jalan Nasional 2024 (Bina Marga)",
    "anev_laka_lantas_nasional": "Statistik Laka Lantas Nasional per Tahun (Korlantas POLRI)",
    "anev_laka_lantas_polda": "Statistik Laka Lantas per Polda per Tahun (Korlantas POLRI)",
    "bps_data_bandara": "Atribut Detail Bandara Nasional (Runway/Apron/Terminal/Kapasitas)",
    "basarnas_alut": "Inventaris ALUT SAR (Udara/Darat/Laut) per Kantor SAR",
    "basarnas_rescuer_potensi": "Komposisi Tenaga & Potensi SAR per Satuan Kerja",
    "bps_kinerja_pelabuhan": "Kinerja Tahunan per Pelabuhan (Statistik Transportasi Laut BPS)",
    "list_lokpri_kawasan": "Daftar Kabupaten Lokasi Prioritas (Lokpri) Lintas Program",
    "basarnas_ops_sar": "Insiden Operasi SAR Nasional 2021-2025",
    "angkutan_perintis": "Daftar Trayek Angkutan Perintis Darat 2026",
    "basarnas_diklat_rekap": "Rekap Kapasitas Diklat SAR per Tahun",
    "od_lrt_jabodebek": "Matriks OD Penumpang LRT Jabodebek per Bulan 2025",
    "rekap_penumpang_ka_nasional": "Rekap Penumpang Kereta Api Nasional per Sistem 2020-2025",
    "ka_perkotaan_layanan": "Kapasitas/Realisasi KA Perkotaan per Layanan 2020-2029",
    "bandara_kemenhub": "Daftar Bandar Udara (Live, Ditjen Hubud Kemenhub)",
    "bandara_kemenhub_rute": "Rute Domestik/Internasional per Bandara (Ditjen Hubud)",
    "bandara_kemenhub_terdekat": "Bandar Udara Terdekat per Bandara (Ditjen Hubud)",
    "bandara_kemenhub_fasilitas": "Fasilitas Udara/Darat per Bandara (Ditjen Hubud)",
    "psc119_layanan": "Kapasitas Layanan PSC 119 per Kab/Kota (Survei Mandiri, Data Personal Diredaksi)",
    "pelabuhan_daerah": "Database Pelabuhan Daerah (Lokal, di luar cakupan BPS)",
    "basarnas_puslat_fasilitas": "Inventaris Sarana/Prasarana Puslat SDMPP BASARNAS",
    "maskapai_organisasi": "Daftar Maskapai Dalam Negeri & Asing (Ditjen Hubud Kemenhub)",
    "lalu_lintas_udara_bandara": "Lalu Lintas Udara Bulanan per Bandara (Ditjen Hubud Kemenhub)",
    "basarnas_analisis_kantor": "Analisis Basarnas per Kantor/Pos SAR (Kelengkapan Data)",
    "jpl_prioritas_djka": "Prioritas Keselamatan Perlintasan Sebidang KA (DJKA)",
    "penanganan_ss_ka_tahap": "Rencana Penanganan Perlintasan Sebidang KA Bertahap (I/II/III)",
    "koridor_simpul_terdekat": "Peta Koridor — Jarak Terdekat ke Simpul Bandara & Pelabuhan",
    "cer_awp1_koridor": "Analisis Skoring Jalan AWP-1 — CER per Koridor (eksperimental)",
    "simpul_rantai_pasok": "Simpul Rantai Pasok Komoditas (pilot Sumut, OSM + layer + instansi)",
    "rantai_pasok_rekap_koridor": "Koridor Komoditas — Rekap Koridor SITIA Dilalui Rantai Pasok (eksperimental)",
    "iri_ruas_nasional": "IRI & Kemantapan Jalan Nasional per Ruas (Survei Juli 2026)",
    "subklaster_infrastruktur_terdekat": "Klaster/Subklaster Merauke — Infrastruktur Logistik & Pendukung Terdekat",
    "subklaster_analisis_transportasi": "Analisis Konektivitas Klaster/Subklaster Merauke (Bandara/Pelabuhan/Jalan Terdekat)",
    # BPSDM Perhubungan (scripts/import_bpsdm_perhubungan.py, docs/kajian_data_bpsdm_perhubungan.md)
    "bpsdm_upt": "BPSDM Perhubungan — Daftar UPT & Ringkasan",
    "bpsdm_prodi": "BPSDM Perhubungan — Program Studi",
    "bpsdm_dosen_prodi": "BPSDM Perhubungan — Dosen & Akreditasi per Prodi",
    "bpsdm_mahasiswa_lulusan": "BPSDM Perhubungan — Peminat, Mahasiswa & Lulusan per Prodi 2022-2026",
    "bpsdm_penyerapan_lulusan": "BPSDM Perhubungan — Penyerapan Lulusan 2025 di Dunia Kerja",
    "bpsdm_sertifikat": "BPSDM Perhubungan — Sertifikat Diterbitkan per UPT 2022-2026",
    "bpsdm_fasilitas": "BPSDM Perhubungan — Fasilitas (Simulator, Sarana Latih, Prasarana) 2021-2025",
}
# kolom yang tidak ditampilkan (payload besar)
DATA_TABLE_SKIP_COLS = {"geom_geojson", "detail_fasilitas"}

# Tabel yang bisa difilter provinsi/kabupaten di viewer "Data" -> (ekspresi SQL
# kode provinsi, ekspresi SQL kode kabupaten), keduanya disetarakan ke kode BPS
# numerik (kode_provinsi 2 digit, kode_kabupaten 4 digit) supaya nilai filter dari
# dropdown (diisi dari penduduk_kecamatan, master nasional) selalu cocok — walau
# sebagian tabel BPS Dalam Angka menyimpan kode_kab sbg CHAR(4), bukan kolom
# kode_provinsi terpisah. usulan_inpres/dpp_ijd_2025/dll TIDAK di sini karena
# wilayahnya teks bebas SITIA (sudah ada filter provinsi sendiri di panel
# "Jelajahi Usulan Inpres"), bukan kode BPS langsung.
DATA_TABLE_GEO = {
    "penduduk_kecamatan": ("kode_provinsi", "kode_kabupaten"),
    "kecamatan_data_turunan": ("(kode_kabupaten / 100)", "kode_kabupaten"),
    "wilayah_mapping": ("kode_provinsi", "kode_kabupaten"),
    "bps_kecamatan_demografi": ("CAST(LEFT(kode_kab, 2) AS INTEGER)", "CAST(kode_kab AS INTEGER)"),
    "bps_kabupaten_padi": ("CAST(LEFT(kode_kab, 2) AS INTEGER)", "CAST(kode_kab AS INTEGER)"),
    "bps_kabupaten_kendaraan": ("CAST(LEFT(kode_kab, 2) AS INTEGER)", "CAST(kode_kab AS INTEGER)"),
    "bps_kabupaten_jalan": ("CAST(LEFT(kode_kab, 2) AS INTEGER)", "CAST(kode_kab AS INTEGER)"),
    "bps_kabupaten_indeks_penanaman": ("CAST(LEFT(kode_kab, 2) AS INTEGER)", "CAST(kode_kab AS INTEGER)"),
    "bps_kecamatan_potensi_tematik": ("CAST(LEFT(kode_kab, 2) AS INTEGER)", "CAST(kode_kab AS INTEGER)"),
    "bappenas_lokus_a": ("kode_provinsi", "kode_kabupaten"),
    "kawasan_tematik": ("kode_provinsi", "kode_kabupaten"),
    "kemantapan_ijd_2026": ("kode_provinsi", "kode_wilayah"),
    "bappenas_koridor": ("CAST(LEFT(kode_kab, 2) AS INTEGER)", "CAST(kode_kab AS INTEGER)"),
    "bps_kecamatan_produksi_komoditas": ("CAST(LEFT(kode_kab, 2) AS INTEGER)", "CAST(kode_kab AS INTEGER)"),
    # tabel level provinsi (Statistik Indonesia 2026) -- tidak ada dimensi
    # kabupaten, filter kabupaten sengaja dipetakan ke kolom yg sama supaya
    # aman kalau ter-pilih (tidak match apa pun, bukan error).
    "si_panjang_jalan_provinsi": ("kode_provinsi", "kode_provinsi"),
    "si_kendaraan_provinsi": ("kode_provinsi", "kode_provinsi"),
    "si_lahan_sawah_provinsi": ("kode_provinsi", "kode_provinsi"),
    "pelabuhan_daerah": ("kode_provinsi", "kode_kabupaten"),
    "koridor_simpul_terdekat": ("kode_provinsi", "kode_kab"),
    "cer_awp1_koridor": ("kode_provinsi", "kode_kabupaten"),
    "program_ijd_riwayat": ("kode_provinsi", "kode_kabupaten"),
    # level provinsi saja (NOMOR RUAS/LOKASI kosong di sumber), lihat import_paket_ls_bina_marga.py
    "paket_ls_bina_marga": ("kode_provinsi", "kode_provinsi"),
    # provinsi dari satker DIPA / nama satker (sumber tanpa kode wilayah), lihat import_sbsn_djbm.py
    "sbsn_kegiatan_djbm": ("kode_provinsi", "kode_provinsi"),
    # kode BPS dari titik pelabuhan (sumber pakai urutan Kemendagri), lihat import_pelabuhan_ripn.py
    **{t: ("kode_provinsi", "kode_kabupaten") for t in (
        "pelabuhan_ripn", "pelabuhan_kinerja", "pelabuhan_fasilitas_komponen")},
    # kode dari nama kab/kota (provinsi sumber ada yg salah), lihat import_angkutan_bersubsidi.py
    "angkutan_bersubsidi_2026": ("kode_provinsi", "kode_kabupaten"),
    # kode dari lokasi titik UPT (bukan "Kode Daerah" sumber), lihat import_bpsdm_perhubungan.py
    **{t: ("kode_provinsi", "kode_kabupaten") for t in (
        "bpsdm_upt", "bpsdm_prodi", "bpsdm_dosen_prodi", "bpsdm_mahasiswa_lulusan",
        "bpsdm_penyerapan_lulusan", "bpsdm_sertifikat", "bpsdm_fasilitas")},
}

# Tabel yang punya filter "Pulau" (nasional / pulau / provinsi) di viewer Data
# -> nama kolom pulau-nya; pengelompokan provinsi->pulau ada di wilayah_pulau.py.
DATA_TABLE_PULAU_COL = {
    "koridor_simpul_terdekat": "pulau",
}

# Tabel dari docs/New/ (layer overlay umum, lihat docs/kajian_data_baru_docs_new.md)
# yang kolom provinsinya teks bebas SITIA-style, bukan kode BPS numerik --
# tidak bisa masuk DATA_TABLE_GEO (yang mengasumsikan kode integer). Dipakai
# panel "Lokasi Prioritas" (mode Udara/Darat/Laut) untuk filter provinsi
# ILIKE sederhana lewat parameter provinsi_text, lihat _data_table_geo_where.
DATA_TABLE_TEXT_PROVINSI = {
    "bps_data_bandara": "provinsi",
    "bps_kinerja_pelabuhan": "provinsi",
    "angkutan_perintis": "provinsi",
}

# Kolom "nama" per tabel referensi Udara/Darat/Laut di atas -- basis
# pencarian teks bebas ("q") panel "Jelajahi Usulan Inpres" mode non-IJD,
# sama persis dengan USULAN_MODA_FIELDS[moda].nama di static/js/usulan-inpres.js.
DATA_TABLE_SEARCH_COL = {
    "bps_data_bandara": "nama_bandara",
    "bps_kinerja_pelabuhan": "pelabuhan",
    "angkutan_perintis": "nama_trayek",
}

# Tabel dengan kolom "tahun" filterable di viewer "Data" (dropdown "Tahun",
# lihat static/js/data-viewer.js dataViewerSetupFilters). Tanpa "tahun" di
# query string -> WHERE <kolom> IS NULL (baris gabungan/default, bukan
# semua baris tercampur) -- lihat catatan tahun_data di
# schema_basarnas_analisis_kantor.sql utk kenapa NULL = gabungan, bukan
# "tanpa filter".
DATA_TABLE_YEAR_COL = {
    "basarnas_analisis_kantor": "tahun_data",
}


def _table_columns(cur, table: str) -> list:
    """Nama kolom tabel sesuai urutan asli -- pengganti `SHOW COLUMNS FROM`
    MySQL (tidak ada di PostgreSQL), lewat information_schema."""
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
        (table,),
    )
    return [r["column_name"] for r in cur.fetchall()]


@app.get("/api/data/tables")
def data_tables(request: Request):
    out = []
    # Tabel hasil penilaian disembunyikan dari menu utk role 'umum' (isinya juga
    # ditolak middleware, lihat _PATH_PENILAIAN).
    tersembunyi = {"penilaian_bappenas_ai", "cer_awp1_koridor", "rantai_pasok_rekap_koridor"} if getattr(request.state, "role", None) in ROLE_TANPA_PENILAIAN else set()
    with db_cursor() as cur:
        # Cek keberadaan tabel LEWAT information_schema (bukan try/except di
        # sekitar query yang bisa gagal) -- kalau satu query di tengah loop
        # gagal (mis. tabel belum dibuat), PostgreSQL meng-abort SISA
        # transaksi itu (beda dari MySQL/PyMySQL yang tidak seketat itu),
        # jadi query berikutnya dlm loop yang sama ikut gagal berantai kalau
        # tidak dihindari dari awal.
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = ANY(%s)",
            (list(DATA_TABLES.keys()),),
        )
        existing = {r["table_name"] for r in cur.fetchall()}
        # Jumlah baris di menu diambil dari statistik PostgreSQL
        # (pg_stat_user_tables.n_live_tup): satu query utk semua tabel,
        # milidetik, dan TIDAK pernah tertahan kunci tabel (dibaca dari
        # statistik, bukan dari tabelnya) -- dulu COUNT(*) 51 tabel tiap klik
        # makan ~3 dtk di staging & ikut menggantung saat skrip impor
        # memegang kunci. n_live_tup diperbarui tiap INSERT/DELETE (bukan
        # cuma saat ANALYZE), jadi langsung akurat setelah impor. Angka pasti
        # tetap dihitung viewer saat tabel dibuka (paginasi).
        # Statistik HANYA dipercaya kalau tabel itu sudah pernah di-ANALYZE/
        # VACUUM (manual atau autovacuum): setelah pg_restore/reset statistik,
        # n_live_tup cuma menghitung perubahan SESUDAHNYA (terbukti di
        # staging: ijd_scoring_rules 90 baris tapi n_live_tup 1) -> tabel yg
        # belum pernah dianalisis jatuh ke COUNT(*).
        cur.execute(
            "SELECT relname, n_live_tup FROM pg_stat_user_tables "
            "WHERE schemaname = 'public' AND relname = ANY(%s) "
            "  AND COALESCE(last_vacuum, last_autovacuum, last_analyze, last_autoanalyze) IS NOT NULL",
            (list(existing),),
        )
        stat = {r["relname"]: r["n_live_tup"] for r in cur.fetchall()}
        # Sisa COUNT(*) (tabel ber-filter tahun, view, tabel tanpa
        # statistik) dibatasi lock_timeout: tabel yg sedang dikunci skrip
        # impor/analisis tidak lagi membuat menu "Data" & "Lokus Bappenas"
        # menggantung; yg kena timeout memakai pg_class.reltuples (ditandai
        # total_perkiraan). SAVEPOINT wajib: query gagal di PostgreSQL
        # meng-abort transaksi (lihat komentar di atas) kecuali di-rollback.
        cur.execute("SET LOCAL lock_timeout = '1500ms'")
        for name, label in DATA_TABLES.items():
            if name not in existing or name in tersembunyi:
                continue  # tabel belum dibuat — sembunyikan dari daftar
            year_col = DATA_TABLE_YEAR_COL.get(name)
            perkiraan = False
            if not year_col and name in stat:
                out.append({
                    "name": name, "label": label, "total": stat[name], "total_perkiraan": False,
                    "geo": name in DATA_TABLE_GEO,
                    "has_pulau": name in DATA_TABLE_PULAU_COL,
                    "has_tahun": False,
                })
                continue
            # Kalau tabelnya punya filter tahun, hitung sesuai TAMPILAN
            # DEFAULT (kolom tahun IS NULL) supaya angka di daftar menu
            # "Data" cocok dgn yg langsung terlihat saat dibuka, bukan
            # total semua baris termasuk duplikat per-tahun.
            where = f'WHERE "{year_col}" IS NULL' if year_col else ""
            cur.execute("SAVEPOINT hitung_tabel")
            try:
                cur.execute(f'SELECT COUNT(*) AS n FROM "{name}" {where}')
                total = cur.fetchone()["n"]
                cur.execute("RELEASE SAVEPOINT hitung_tabel")
            except psycopg.errors.LockNotAvailable:
                cur.execute("ROLLBACK TO SAVEPOINT hitung_tabel")
                cur.execute("SELECT GREATEST(reltuples, 0)::bigint AS n FROM pg_class "
                            "WHERE oid = to_regclass(%s)", (f'public."{name}"',))
                row = cur.fetchone()
                total, perkiraan = (row["n"] if row else None), True
            out.append({
                "name": name, "label": label, "total": total, "total_perkiraan": perkiraan,
                "geo": name in DATA_TABLE_GEO,
                "has_pulau": name in DATA_TABLE_PULAU_COL,
                "has_tahun": bool(year_col),
            })
    return out


@app.get("/api/data/geo/provinces")
def data_geo_provinces(pulau: str = ""):
    """Master provinsi (dari penduduk_kecamatan, cakupan nasional) — dipakai
    dropdown filter provinsi di viewer "Data" untuk semua tabel di DATA_TABLE_GEO."""
    with db_cursor() as cur:
        if pulau:
            cur.execute(
                "SELECT DISTINCT kode_provinsi, provinsi FROM penduduk_kecamatan "
                "WHERE kode_provinsi = ANY(%s) ORDER BY provinsi",
                (wilayah_pulau.PULAU_KODE_PROVINSI.get(pulau, []),),
            )
        else:
            cur.execute("SELECT DISTINCT kode_provinsi, provinsi FROM penduduk_kecamatan ORDER BY provinsi")
        return cur.fetchall()


@app.get("/api/data/geo/pulau")
def data_geo_pulau():
    """Daftar gugus pulau utk filter "Pulau" di viewer Data."""
    return list(wilayah_pulau.PULAU_KODE_PROVINSI.keys())


@app.get("/api/data/geo/kabupaten")
def data_geo_kabupaten(provinsi: int):
    with db_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT kode_kabupaten, kabupaten_kota FROM penduduk_kecamatan "
            "WHERE kode_provinsi = %s ORDER BY kabupaten_kota",
            (provinsi,),
        )
        return cur.fetchall()


# --- Import/export lokus Aspek A Bappenas (docs/spec/Draf Penilaian Bappenas.md)
# -- upload xlsx per kriteria dari browser, dipetakan ke fungsi ekstraksi yang
# sudah ada di scripts/import_bappenas_lokus_a.py (KRITERIA_SOURCES) supaya
# CLI dan endpoint ini pakai logika parsing yang SAMA persis, bukan duplikat.
# Export cukup lewat viewer "Data" generik (bappenas_lokus_a sudah masuk
# DATA_TABLES di atas) — tidak perlu endpoint export terpisah. ---

@app.get("/api/bappenas-lokus-a/kriteria")
def bappenas_lokus_a_kriteria():
    """Daftar 8 kriteria yang bisa di-upload ulang + jumlah baris saat ini
    (utk dropdown UI upload)."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT kriteria, COUNT(*) n FROM bappenas_lokus_a WHERE kriteria = ANY(%s) GROUP BY kriteria",
            (list(bappenas_lokus_xlsx.KRITERIA_SOURCES.keys()),),
        )
        counts = {r["kriteria"]: r["n"] for r in cur.fetchall()}
    return [
        {"kriteria": k, "label": spec["label"], "default_file": spec["file"], "total": counts.get(k, 0)}
        for k, spec in bappenas_lokus_xlsx.KRITERIA_SOURCES.items()
    ]


@app.post("/api/bappenas-lokus-a/import")
def bappenas_lokus_a_import(kriteria: str, file: UploadFile = File(...)):
    """Upload ulang xlsx sumber utk satu kriteria (update/tambah data) --
    baris lama utk kriteria itu diganti (DELETE + INSERT), kriteria lain
    tidak tersentuh."""
    if kriteria not in bappenas_lokus_xlsx.KRITERIA_SOURCES:
        raise HTTPException(400, f"Kriteria tidak dikenal: {kriteria}")
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(400, "File harus berformat .xlsx")

    conn = bappenas_lokus_xlsx.connect()
    try:
        bappenas_lokus_xlsx.run_schema(conn)
        ctx = bappenas_lokus_xlsx.build_master_index(conn)
        try:
            wb = openpyxl.load_workbook(file.file, read_only=True, data_only=True)
            rows = bappenas_lokus_xlsx.import_kriteria(kriteria, wb, ctx)
        except KeyError as exc:
            raise HTTPException(400, f"Sheet tidak ditemukan di file ini: {exc}")
        if not rows:
            raise HTTPException(400, "Tidak ada baris yang bisa diekstrak dari file ini — cek formatnya sesuai sheet aslinya.")
        n_match = sum(1 for r in rows if r[6] is not None)
        with conn.cursor() as cur:
            cur.execute("DELETE FROM bappenas_lokus_a WHERE kriteria = %s", (kriteria,))
            cur.executemany(
                "INSERT INTO bappenas_lokus_a (kriteria, level, provinsi_asli, kabupaten_asli, "
                "kecamatan_asli, kode_provinsi, kode_kabupaten, kode_kecamatan, keterangan, "
                "sumber_file, sumber_sheet) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                rows,
            )
        conn.commit()
    finally:
        conn.close()
    _ijd_bulk_cache.clear()  # lokus Aspek A baru -> skor bulk kadaluarsa
    _npr_bulk_cache.clear()  # preview NPR ikut membawa skor_teknokratis_100/total_gabungan dari cache di atas
    return {"kriteria": kriteria, "filename": file.filename, "total": len(rows), "match_kabupaten": n_match}


def _data_table_geo_where(table: str, provinsi: int, kabupaten: int, kriteria: str = "", provinsi_text: str = "", q: str = "", tahun: str = "", pulau: str = ""):
    """WHERE + params dari filter provinsi/kabupaten, kalau tabelnya kebagian
    kode geo (DATA_TABLE_GEO) dan filter diisi. Kabupaten menang kalau
    keduanya diisi (provinsinya sudah tersirat). "kriteria" -- khusus
    bappenas_lokus_a (dialog "Lokus Bappenas" navbar) -- filter tambahan
    ANDed di atas geo, supaya dropdown kriteria bisa memfilter preview
    grid, bukan cuma menentukan target upload xlsx. "provinsi_text" --
    tabel di DATA_TABLE_TEXT_PROVINSI (kolom provinsi teks bebas, bukan
    kode BPS) difilter ILIKE, dipakai panel "Lokasi Prioritas" mode
    Udara/Darat/Laut. "q" -- pencarian teks bebas pada kolom nama
    (DATA_TABLE_SEARCH_COL), tabel yg tidak terdaftar di sana mengabaikan q.
    "tahun" -- tabel di DATA_TABLE_YEAR_COL: kosong -> kolom tahunnya IS NULL
    (baris gabungan/default), diisi -> kolom tahunnya = nilai itu persis."""
    clauses, params = [], []
    geo = DATA_TABLE_GEO.get(table)
    if geo:
        prov_expr, kab_expr = geo
        if kabupaten:
            clauses.append(f"{kab_expr} = %s")
            params.append(kabupaten)
        elif provinsi:
            clauses.append(f"{prov_expr} = %s")
            params.append(provinsi)
    pulau_col = DATA_TABLE_PULAU_COL.get(table)
    if pulau_col and pulau:
        clauses.append(f'"{pulau_col}" = %s')
        params.append(pulau)
    text_col = DATA_TABLE_TEXT_PROVINSI.get(table)
    if text_col and provinsi_text:
        clauses.append(f'"{text_col}" ILIKE %s')
        params.append(f"%{provinsi_text}%")
    if kriteria and table == "bappenas_lokus_a":
        clauses.append("kriteria = %s")
        params.append(kriteria)
    search_col = DATA_TABLE_SEARCH_COL.get(table)
    if search_col and q:
        clauses.append(f'"{search_col}" ILIKE %s')
        params.append(f"%{q}%")
    year_col = DATA_TABLE_YEAR_COL.get(table)
    if year_col:
        if tahun:
            clauses.append(f'"{year_col}" = %s')
            params.append(tahun)
        else:
            clauses.append(f'"{year_col}" IS NULL')
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


@app.get("/api/data/{table}/export/xlsx")
def data_table_export(table: str, provinsi: int = 0, kabupaten: int = 0, kriteria: str = "", provinsi_text: str = "", q: str = "", tahun: str = "", pulau: str = ""):
    if table not in DATA_TABLES:
        raise HTTPException(404, "Tabel tidak dikenal")
    where, params = _data_table_geo_where(table, provinsi, kabupaten, kriteria, provinsi_text, q, tahun, pulau)
    with db_cursor() as cur:
        columns = [c for c in _table_columns(cur, table) if c not in DATA_TABLE_SKIP_COLS]
        col_sql = ", ".join(f'"{c}"' for c in columns)
        cur.execute(f'SELECT {col_sql} FROM "{table}" {where} ORDER BY 1', params)
        rows = cur.fetchall()

    # Excel tidak menerima datetime ber-zona-waktu (kolom timestamptz spt
    # imported_at/diimpor_pada) maupun list/dict (kolom ARRAY/JSONB) --
    # jadikan waktu lokal tanpa tzinfo dan teks JSON.
    def _sel(v):
        if isinstance(v, datetime) and v.tzinfo is not None:
            return v.astimezone().replace(tzinfo=None)
        if isinstance(v, (list, dict)):
            return json.dumps(v, ensure_ascii=False, default=str)
        return v

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(table[:31])
    ws.append(columns)
    for r in rows:
        ws.append([_sel(r[c]) for c in columns])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f"{table}_export_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@app.get("/api/data/{table}")
def data_table_rows(table: str, limit: int = 50, offset: int = 0, provinsi: int = 0, kabupaten: int = 0, kriteria: str = "", provinsi_text: str = "", q: str = "", tahun: str = "", pulau: str = ""):
    if table not in DATA_TABLES:
        raise HTTPException(404, "Tabel tidak dikenal")
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    where, params = _data_table_geo_where(table, provinsi, kabupaten, kriteria, provinsi_text, q, tahun, pulau)
    with db_cursor() as cur:
        columns = [c for c in _table_columns(cur, table) if c not in DATA_TABLE_SKIP_COLS]
        col_sql = ", ".join(f'"{c}"' for c in columns)
        cur.execute(f'SELECT COUNT(*) AS n FROM "{table}" {where}', params)
        total = cur.fetchone()["n"]
        cur.execute(
            f'SELECT {col_sql} FROM "{table}" {where} ORDER BY 1 LIMIT %s OFFSET %s',
            params + [limit, offset],
        )
        rows = []
        for r in cur.fetchall():
            row = []
            for c in columns:
                v = r[c]
                if isinstance(v, str) and len(v) > 200:
                    v = v[:200] + "…"
                row.append(v)
            rows.append(row)
    return jsonable_encoder({
        "table": table, "label": DATA_TABLES[table], "columns": columns,
        "rows": rows, "total": total, "limit": limit, "offset": offset,
    })


@app.get("/api/penduduk-kecamatan/export/xlsx")
def penduduk_kecamatan_export():
    """Unduh master penduduk per kecamatan sebagai xlsx (bisa di-import balik)."""
    buf = io.BytesIO()
    penduduk_xlsx.export_xlsx(buf)
    buf.seek(0)
    fname = f"penduduk_kecamatan_export_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# --- Skoring "Prioritisasi Teknokratik" IJD (Inpres Jalan Daerah No. 11/2025) ---
# Kaidah nilai/bobot per parameter (Tabel 1, 3, 6, A1/A2) disimpan di tabel
# ijd_scoring_rules (lihat scripts/schema_ijd_scoring.sql) supaya bisa
# disesuaikan tanpa redeploy saat kebijakan IJD berubah tiap tahun anggaran.
# Hanya parameter A (tematik, sub A1/A2 saja), B (kemantapan), D (koridor,
# pendekatan), dan F (kelengkapan RC; hanya kaidah 2025 — dihapus dari
# penilaian 2026) yang punya sumber data di tabel usulan_inpres — C
# (Kemanfaatan) dan E (Penuntasan IJD sebelumnya) dilaporkan "belum tersedia"
# karena sumber datanya (BPS/LHR untuk C, pencocokan DPP IJD 2025 untuk E)
# belum diimpor ke aplikasi ini. Bobot maksimal parameter pending berbeda per
# tahun kaidah (Tabel 1 dokumen 14072026: C naik 20 -> 25).
IJD_PENDING_PARAMETERS = {
    "C": {
        "parameter_label": "Kemanfaatan (kepadatan penduduk, produktivitas lahan, LHR)",
        "bobot_maks_per_tahun": {2025: 20, 2026: 25},
        "alasan": "Belum ada sumber data kepadatan penduduk per kecamatan, produktivitas lahan, dan volume lalu lintas (LHR) di aplikasi ini.",
    },
    "E": {
        # Terpakai hanya untuk tahun kaidah tanpa rules E di DB (2025) —
        # kaidah 2026 menilai E lewat _ijd_score_penuntasan().
        "parameter_label": "Kegiatan IJD Sebelumnya (Penuntasan)",
        "bobot_maks_per_tahun": {2025: 10, 2026: 10},
        "alasan": "Skoring penuntasan hanya diimplementasikan pada kaidah 2026 (pencocokan DPP IJD TA 2025).",
    },
}

# (label komponen, kolom deklarasi Pemda, kolom hasil verifikasi Balai)
_RC_FIELD_MAP = [
    ("DED", "rc_ded_pemda", "rc_ded_balai"),
    ("RAB", "rab_pemda", "rab_balai"),
    ("DOKLING", "rc_dokling_pemda", "rc_dokling_balai"),
    ("LAHAN", "rc_lahan_pemda", "rc_lahan_balai"),
]


def _load_ijd_rules(tahun: int) -> dict:
    with db_cursor() as cur:
        cur.execute(
            "SELECT parameter_kode, parameter_label, bobot_maks, sub_kode, kondisi_label, nilai "
            "FROM ijd_scoring_rules WHERE tahun_berlaku = %s",
            (tahun,),
        )
        rows = cur.fetchall()
    rules: dict = {}
    for r in rows:
        p = rules.setdefault(r["parameter_kode"], {"label": r["parameter_label"], "bobot_maks": float(r["bobot_maks"]), "subs": {}})
        p["subs"][r["sub_kode"]] = {"label": r["kondisi_label"], "nilai": float(r["nilai"])}
    return rules


def _ijd_score_tematik(row: dict, rules: dict, ctx: dict = None) -> dict:
    rule = rules.get("A")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah tematik belum diset di database."}
    # A1 di dokumen 14072026 berjudul "Tematik SITIA (Kompetensi)" — pakai
    # hasil verifikasi kompetensi bila ada, fallback verifikasi Balai, baru
    # deklarasi Pemda (pola sama dengan RC balai->pemda).
    tematik, sumber = "", "deklarasi Pemda"
    for col, label_sumber in (
        ("tematik_kawasan_kompetensi", "verifikasi kompetensi"),
        ("tematik_kawasan_balai", "verifikasi Balai"),
        ("tematik_kawasan_pemda", "deklarasi Pemda"),
    ):
        tematik = (row.get(col) or "").strip()
        if tematik:
            sumber = label_sumber
            break
    sub = rule["subs"].get(tematik)
    if not sub:
        keterangan = (
            f"Kategori tematik '{tematik}' ({sumber}) tidak dikenali kaidah." if tematik
            else "Usulan tidak mencantumkan tematik kawasan."
        )
        return {"tersedia": False, "keterangan": keterangan}

    nilai = sub["nilai"]
    detail = [f"{sub['label']} — sumber: {sumber}"]
    # A4 data dukung tematik (kaidah 2026: rules ber-sub_kode "A4_<STATUS>",
    # nilai sudah tertimbang x10%) dari kolom hasil verifikasi kompetensi.
    # Kaidah tanpa sub A4 (2025) memakai pesan lama apa adanya.
    if any(k.startswith("A4_") for k in rule["subs"]):
        status_a4 = (row.get("jenis_data_dukung_tematik_kompetensi") or "").strip().upper()
        sub_a4 = rule["subs"].get(f"A4_{status_a4}") if status_a4 else None
        if sub_a4:
            nilai += sub_a4["nilai"]
            detail.append(sub_a4["label"])
        elif status_a4:
            detail.append(f"A4: status data dukung '{status_a4}' tidak dikenali kaidah")
        else:
            detail.append("A4: data dukung belum dinilai verifikasi kompetensi")
        # A3 tematik tambahan: DUA sumber independen digabung, nilai tertinggi
        # dipakai bila cocok >1 kategori dan/atau >1 sumber —
        #  (a) tabel kawasan_tematik (data lokus Bappenas) by kabupaten/kecamatan
        #  (b) kecamatan_data_turunan.potensi_* (BPS Dalam Angka, parsial) by
        #      kecamatan — lihat scripts/extract_dalam_angka.py POTENSI_TABLES
        if any(k.startswith("A3_") for k in rule["subs"]):
            kategori_cocok = []
            kode_kab = (row["kode_kecamatan"] // 1000) if row.get("kode_kecamatan") else None
            if not kode_kab:
                if ctx and "kab_by_wilayah" in ctx:
                    kode_kab = ctx["kab_by_wilayah"].get((row.get("provinsi"), row.get("kabupaten_kota")))
                else:
                    with db_cursor() as cur:
                        cur.execute(
                            "SELECT kode_kabupaten FROM wilayah_mapping "
                            "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
                            (row.get("provinsi"), row.get("kabupaten_kota")),
                        )
                        r = cur.fetchone()
                    kode_kab = r["kode_kabupaten"] if r else None
            if kode_kab:
                if ctx and "kawasan_by_kab" in ctx:
                    kategori_cocok += [f"A3_{r['kategori']}" for r in ctx["kawasan_by_kab"].get(kode_kab, [])
                                        if r["kode_kecamatan"] is None or r["kode_kecamatan"] == row.get("kode_kecamatan")]
                else:
                    with db_cursor() as cur:
                        cur.execute(
                            "SELECT DISTINCT kategori FROM kawasan_tematik WHERE kode_kabupaten = %s "
                            "AND (kode_kecamatan IS NULL OR kode_kecamatan = %s)",
                            (kode_kab, row.get("kode_kecamatan")),
                        )
                        kategori_cocok += [f"A3_{r['kategori']}" for r in cur.fetchall()]

            kode_kec = row.get("kode_kecamatan")
            potensi = None
            if kode_kec:
                if ctx and "potensi_by_kec" in ctx:
                    potensi = ctx["potensi_by_kec"].get(kode_kec)
                else:
                    with db_cursor() as cur:
                        cur.execute(
                            "SELECT potensi_pertanian, potensi_perkebunan, potensi_peternakan, "
                            "potensi_perikanan FROM kecamatan_data_turunan WHERE kode_kecamatan = %s "
                            "ORDER BY tahun DESC LIMIT 1",
                            (kode_kec,),
                        )
                        potensi = cur.fetchone()
            if potensi:
                # potensi_pertanian SENGAJA tidak dicocokkan ke A3 -- Tabel 2
                # dokumen 14072026 tidak punya kategori Pertanian di A3 (mulai
                # dari Perkebunan), beda dengan A1 yang punya Pertanian.
                for field, kategori in (("potensi_perkebunan", "PERKEBUNAN"),
                                         ("potensi_peternakan", "PETERNAKAN"),
                                         ("potensi_perikanan", "PERIKANAN")):
                    if potensi.get(field):
                        kategori_cocok.append(f"A3_{kategori}")

            kandidat = [rule["subs"][k] for k in kategori_cocok if k in rule["subs"]]
            sub_a3 = max(kandidat, key=lambda s: s["nilai"]) if kandidat else None
            if sub_a3:
                nilai += sub_a3["nilai"]
                detail.append(sub_a3["label"])
            else:
                detail.append(
                    "A3: tidak ada kawasan tematik tambahan yang cocok (Perkebunan/Peternakan/"
                    "Perikanan/Transmigrasi/Kawasan Industri Prioritas/PKPN)"
                )
        else:
            detail.append("A3 (tematik tambahan) belum tersedia — menunggu data lokus gdrive")
        keterangan = "; ".join(detail) + "."
    else:
        keterangan = (
            f"{sub['label']} (sumber: {sumber}) — hanya mencakup sub-parameter tematik "
            "utama (A1/A2); tematik tambahan & data dukung (A3/A4) belum tersedia."
        )
    return {"tersedia": True, "nilai": nilai, "keterangan": keterangan}


def _ijd_score_tematik_v2(row: dict, rules: dict, ctx: dict = None) -> dict:
    """Parameter A (Tematik & Data Dukung) RESMI sejak 29 Jul 2026
    (konfirmasi eksplisit user/pemilik kaidah, sesi validasi laporan
    teknokratis) -- terdaftar di _IJD_SCORERS["A"], menggantikan
    _ijd_score_tematik lama (fungsi lama TETAP ada, dipertahankan sbg
    referensi/riwayat, tidak lagi dipanggil _compute_ijd_score). Pola
    promosi sama persis dgn D -> _ijd_score_koridor_v2 (28 Jul 2026).

    Dibuat 28 Jul 2026 atas permintaan awal: A1 di kerangka CPIT 27.7.26
    berjudul literal "A1. TEMATIK SiTIA **(Kompetensi)**", dan catatannya
    cuma bilang "Kesesuaian Tematik diambil dari SiTIA pada kolom AL" --
    TANPA menyebut fallback apapun ke Balai/Pemda; pola sama utk A2
    TEMATIK KONEKTIVITAS (30%), yg di kode saat ini SATU lookup kolom yg
    sama dgn A1 (bukan sub-parameter terpisah). Dikonfirmasi 29 Jul 2026
    (audit validasi laporan teknokratis, lihat docs/validation-report/)
    bahwa TIDAK ADA fallback ke Balai/Pemda utk A1/A2 -- HANYA
    `tematik_kawasan_kompetensi` yg dibaca; kalau kosong, langsung "belum
    tersedia", TIDAK fallback ke `tematik_kawasan_balai`/
    `tematik_kawasan_pemda`.

    Dampak cakupan (dicek 28 Jul 2026, nasional 3.072 usulan): HANYA
    1.843 usulan (60%) yang py tematik_kawasan_kompetensi terisi --
    1.229 usulan (40%) yang sebelumnya (di _ijd_score_tematik lama)
    dapat skor A lewat fallback Balai (302) atau Pemda (927) sekarang
    jadi "tersedia: False" utk A1/A2 (A3/A4-nya sendiri, kalau sumbernya
    resolve, tetap bisa nyumbang nilai -- lihat "Sisa logika" di bawah).

    Sisa logika (A3 tematik tambahan, A4 data dukung) identik persis
    dgn _ijd_score_tematik -- keduanya SUDAH sumbernya kompetensi/tabel
    lain, tidak ada fallback tematik_kawasan_balai/pemda di situ sama
    sekali (A4 dari jenis_data_dukung_tematik_kompetensi, A3 dari
    kawasan_tematik/kecamatan_data_turunan) -- promosi ini TIDAK mengubah
    perilaku A3/A4 sama sekali, hanya langkah A1/A2."""
    rule = rules.get("A")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah tematik belum diset di database."}

    tematik = (row.get("tematik_kawasan_kompetensi") or "").strip()
    if not tematik:
        return {"tersedia": False, "keterangan": "tematik_kawasan_kompetensi belum diisi (verifikasi kompetensi belum dilakukan)."}

    sub = rule["subs"].get(tematik)
    if not sub:
        return {"tersedia": False, "keterangan": f"Kategori tematik '{tematik}' (verifikasi kompetensi) tidak dikenali kaidah."}

    nilai = sub["nilai"]
    detail = [f"{sub['label']} — sumber: verifikasi kompetensi"]
    if any(k.startswith("A4_") for k in rule["subs"]):
        status_a4 = (row.get("jenis_data_dukung_tematik_kompetensi") or "").strip().upper()
        sub_a4 = rule["subs"].get(f"A4_{status_a4}") if status_a4 else None
        if sub_a4:
            nilai += sub_a4["nilai"]
            detail.append(sub_a4["label"])
        elif status_a4:
            detail.append(f"A4: status data dukung '{status_a4}' tidak dikenali kaidah")
        else:
            detail.append("A4: data dukung belum dinilai verifikasi kompetensi")

        if any(k.startswith("A3_") for k in rule["subs"]):
            kategori_cocok = []
            kode_kab = (row["kode_kecamatan"] // 1000) if row.get("kode_kecamatan") else None
            if not kode_kab:
                if ctx and "kab_by_wilayah" in ctx:
                    kode_kab = ctx["kab_by_wilayah"].get((row.get("provinsi"), row.get("kabupaten_kota")))
                else:
                    with db_cursor() as cur:
                        cur.execute(
                            "SELECT kode_kabupaten FROM wilayah_mapping "
                            "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
                            (row.get("provinsi"), row.get("kabupaten_kota")),
                        )
                        r = cur.fetchone()
                    kode_kab = r["kode_kabupaten"] if r else None
            if kode_kab:
                if ctx and "kawasan_by_kab" in ctx:
                    kategori_cocok += [f"A3_{r['kategori']}" for r in ctx["kawasan_by_kab"].get(kode_kab, [])
                                        if r["kode_kecamatan"] is None or r["kode_kecamatan"] == row.get("kode_kecamatan")]
                else:
                    with db_cursor() as cur:
                        cur.execute(
                            "SELECT DISTINCT kategori FROM kawasan_tematik WHERE kode_kabupaten = %s "
                            "AND (kode_kecamatan IS NULL OR kode_kecamatan = %s)",
                            (kode_kab, row.get("kode_kecamatan")),
                        )
                        kategori_cocok += [f"A3_{r['kategori']}" for r in cur.fetchall()]

            kode_kec = row.get("kode_kecamatan")
            potensi = None
            if kode_kec:
                if ctx and "potensi_by_kec" in ctx:
                    potensi = ctx["potensi_by_kec"].get(kode_kec)
                else:
                    with db_cursor() as cur:
                        cur.execute(
                            "SELECT potensi_pertanian, potensi_perkebunan, potensi_peternakan, "
                            "potensi_perikanan FROM kecamatan_data_turunan WHERE kode_kecamatan = %s "
                            "ORDER BY tahun DESC LIMIT 1",
                            (kode_kec,),
                        )
                        potensi = cur.fetchone()
            if potensi:
                for field, kategori in (("potensi_perkebunan", "PERKEBUNAN"),
                                         ("potensi_peternakan", "PETERNAKAN"),
                                         ("potensi_perikanan", "PERIKANAN")):
                    if potensi.get(field):
                        kategori_cocok.append(f"A3_{kategori}")

            kandidat = [rule["subs"][k] for k in kategori_cocok if k in rule["subs"]]
            sub_a3 = max(kandidat, key=lambda s: s["nilai"]) if kandidat else None
            if sub_a3:
                nilai += sub_a3["nilai"]
                detail.append(sub_a3["label"])
            else:
                detail.append(
                    "A3: tidak ada kawasan tematik tambahan yang cocok (Perkebunan/Peternakan/"
                    "Perikanan/Transmigrasi/Kawasan Industri Prioritas/PKPN)"
                )
        else:
            detail.append("A3 (tematik tambahan) belum tersedia — menunggu data lokus gdrive")
        keterangan = "; ".join(detail) + "."
    else:
        keterangan = (
            f"{sub['label']} (sumber: verifikasi kompetensi) — hanya mencakup "
            "sub-parameter tematik utama (A1/A2); tematik tambahan & data dukung (A3/A4) belum tersedia."
        )
    return {"tersedia": True, "nilai": nilai, "keterangan": keterangan}


def _ijd_score_kemantapan(row: dict, rules: dict, ctx: dict = None) -> dict:
    rule = rules.get("B")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah kemantapan belum diset di database."}
    if "pembangunan" in (row.get("jenis_penanganan") or "").lower():
        sub = rule["subs"]["PEMBANGUNAN"]
        return {"tersedia": True, "nilai": sub["nilai"], "keterangan": sub["label"]}

    baik = float(row.get("kondisi_baik_km") or 0)
    sedang = float(row.get("kondisi_sedang_km") or 0)
    ringan = float(row.get("kondisi_ringan_km") or 0)
    berat = float(row.get("kondisi_berat_km") or 0)
    total = baik + sedang + ringan + berat
    if total <= 0:
        return {"tersedia": False, "keterangan": "Data kondisi ruas (baik/sedang/ringan/berat) belum diisi."}

    pct_mantap = (baik + sedang) / total * 100
    sub = rule["subs"]["TIDAK_MANTAP" if pct_mantap < 60 else "MANTAP"]
    return {
        "tersedia": True,
        "nilai": sub["nilai"],
        "keterangan": f"{sub['label']} (kemantapan eksisting {pct_mantap:.1f}%)",
    }


def _ijd_score_kemantapan_v2(row: dict, rules: dict, ctx: dict = None) -> dict:
    """Parameter B (Kondisi Kemantapan Eksisting Ruas) RESMI sejak 29 Jul
    2026 (konfirmasi eksplisit user/pemilik kaidah, sesi validasi laporan
    teknokratis) -- terdaftar di _IJD_SCORERS["B"], menggantikan
    _ijd_score_kemantapan lama (fungsi lama TETAP ada, dipertahankan sbg
    referensi/riwayat, tidak lagi dipanggil _compute_ijd_score). Pola
    promosi sama persis dgn A -> _ijd_score_tematik_v2 dan
    D -> _ijd_score_koridor_v2.

    Dibuat 27 Jul 2026 utk menguji formula persis yang tertulis di
    docs/docs/27.7.26 KERANGKA PENGGUNAAN DATA UNTUK APLIKASI CPIT.xlsx
    sheet "Penilaian Teknokratis" baris B ("(panjang baik + panjang
    sedang) / panjang ruas total x 100"). Dikonfirmasi 29 Jul 2026 bahwa
    "panjang ruas total" pada kalimat itu berarti `panjang_ruas_km`
    (atribut ruas resmi dari SITIA), BUKAN `kondisi_baik_km +
    kondisi_sedang_km + kondisi_ringan_km + kondisi_berat_km` (jumlah 4
    kolom kondisi apa adanya, dipakai _ijd_score_kemantapan lama). Pola &
    alasan penyebut ini SAMA PERSIS dgn `_kemantapan_ruas_fakta`
    (diputuskan 21 Jul 2026 atas permintaan user: panjang_ruas_km jauh
    lebih konsisten drpd alternatif lain yang pernah dicoba, cuma ~2,9%
    baris yg >100% mentah). Dicek 27 Jul 2026 di seluruh data nasional:
    31/2.635 usulan (1,2%) berpindah kelas MANTAP<->TIDAK_MANTAP
    dibanding _ijd_score_kemantapan lama, dan 43/2.635 (1,6%)
    menghasilkan pct >100% mentah (di-clamp ke 100 di sini, pola sama
    dgn `_kemantapan_ruas_fakta`) -- lihat
    docs/analisa_kerangka_penggunaan_data_cpit_270726.md §6."""
    rule = rules.get("B")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah kemantapan belum diset di database."}
    if "pembangunan" in (row.get("jenis_penanganan") or "").lower():
        sub = rule["subs"]["PEMBANGUNAN"]
        return {"tersedia": True, "nilai": sub["nilai"], "keterangan": sub["label"]}

    baik = row.get("kondisi_baik_km")
    sedang = row.get("kondisi_sedang_km")
    panjang_ruas = row.get("panjang_ruas_km")
    if baik is None or sedang is None or not panjang_ruas or float(panjang_ruas) <= 0:
        return {"tersedia": False, "keterangan": "Data kondisi ruas (baik/sedang) atau panjang_ruas_km belum diisi."}

    pct_mantap = min(100.0, (float(baik) + float(sedang)) / float(panjang_ruas) * 100)
    sub = rule["subs"]["TIDAK_MANTAP" if pct_mantap < 60 else "MANTAP"]
    return {
        "tersedia": True,
        "nilai": sub["nilai"],
        "keterangan": f"{sub['label']} (kemantapan eksisting {pct_mantap:.1f}%, formula alternatif kerangka CPIT 27.7.26 — penyebut panjang_ruas_km).",
    }


def _ijd_score_koridor(row: dict, rules: dict, ctx: dict = None) -> dict:
    rule = rules.get("D")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah koridor belum diset di database."}
    # Hasil verifikasi Balai (kolom Status Koridor Prioritas Balai, terisi
    # mulai tarikan 15 Juli) diprioritaskan; usulan yang belum dinilai Balai
    # jatuh ke proksi kode_koridor terisi/kosong.
    status_balai = (row.get("status_koridor_balai") or "").strip().upper()
    if status_balai == "SESUAI":
        sub, sumber = rule["subs"]["TERIDENTIFIKASI"], "verifikasi Balai"
    elif status_balai:
        sub = rule["subs"].get("LAINNYA_BALAI") or rule["subs"]["LAINNYA"]
        sumber = "verifikasi Balai"
    elif (row.get("kode_koridor") or "").strip():
        sub, sumber = rule["subs"]["TERIDENTIFIKASI"], "perkiraan dari kode koridor"
    else:
        sub, sumber = rule["subs"]["LAINNYA"], "perkiraan dari kode koridor"
    return {
        "tersedia": True,
        "nilai": sub["nilai"],
        "keterangan": f"{sub['label']} ({sumber}).",
    }


_D_V2_RADIUS_TIDAK_LANGSUNG_M = 50  # dokumentasi/keterangan saja -- perhitungan jarak sendiri sudah PRECOMPUTED, lihat docstring di bawah


def _ijd_score_koridor_v2(row: dict, rules: dict, ctx: dict = None) -> dict:
    """Parameter D (Koridor) RESMI sejak 28 Jul 2026 (request eksplisit
    user, promosi dari status eksperimental "_v2") -- terdaftar di
    _IJD_SCORERS["D"], menggantikan _ijd_score_koridor lama (fungsi lama
    TETAP ada, dipertahankan sbg referensi/riwayat, tidak lagi dipanggil
    _compute_ijd_score). Nama fungsi "_v2" dipertahankan apa adanya supaya
    tidak mengubah cross-reference yang sudah banyak dikutip di CLAUDE.md/
    docs/ -- bukan indikasi masih eksperimental.

    Dibuat 27-28 Jul 2026 menjawab temuan: usulan_inpres.kode_koridor cocok
    ke bappenas_koridor.no_koridor utk 1.795 usulan (koridor master resmi
    Bappenas, `scripts/import_bappenas_koridor.py`), tapi _ijd_score_koridor
    lama tidak pernah memvalidasi kode_koridor usulan ke tabel itu sama
    sekali -- proksinya cuma "kolom terisi atau tidak", tanpa tahu apakah
    kodenya itu genuinely merujuk ke koridor resmi manapun.

    Disederhanakan atas arahan user 28 Jul 2026 setelah eksplorasi awal
    (memakai status_pengajuan/disetujui_ditolak_oleh utk override) TERNYATA
    kena masalah: no_koridor BUKAN kunci unik dan py duplikat status
    konflik (Ditolak vs Menunggu utk (no_koridor, nama_koridor) yg sama
    persis, tanpa kolom tanggal/versi utk memutuskan mana benar) --
    terlalu berisiko dipakai sbg override. Versi ini jauh lebih sederhana
    & aman: **kode_koridor usulan ketemu di bappenas_koridor.no_koridor
    (apapun status_pengajuan-nya) -> TERIDENTIFIKASI (100)**, sbg validasi
    tambahan yg lebih kuat drpd proksi lama "kode_koridor terisi" (yang
    tidak pernah dicek kebenarannya thd data koridor resmi apapun).

    Selain itu (kode_koridor kosong ATAU tidak ketemu di bappenas_koridor)
    -> fallback PERSIS logika lama (_ijd_score_koridor): status_koridor_
    balai lalu proksi kode_koridor terisi/kosong.

    Celah "koridor tidak langsung" (28 Jul 2026) -- kerangka CPIT 27.7.26
    sheet "D. KORIDOR" mendefinisikan DUA kriteria independen: "mendukung
    koridor langsung" (kode_koridor cocok ke KUMPULAN DATA SITIA -> 100,
    itu yg di atas) dan "mendukung koridor tidak langsung" (rute usulan
    dlm radius <50m dari shp koridor -> 75, sub_kode TIDAK_LANGSUNG di
    ijd_scoring_rules).

    **PRECOMPUTED, bukan live query** (diubah 28 Jul 2026 sesi yang sama,
    setelah live query awalnya 280 detik lalu dioptimasi ke ~53 detik utk
    batch nasional -- user lalu menunjukkan pola yang SUDAH ADA di repo ini
    utk kasus serupa: usulan_inpres.kode_kecamatan/usulan_kecamatan_dilalui
    dihitung sekali via script terpisah & disimpan, bukan dihitung ulang
    tiap request). `usulan_inpres.koridor_radius_50m` (TEXT, nullable) diisi
    oleh `scripts/spatial_join_koridor_radius.py` -- NO_KORIDOR dari koridor
    TERDEKAT dlm radius 50m (map_layers layer='PETA KORIDOR'), atau NULL
    kalau tidak ada. Fungsi ini sekarang O(1) baca kolom, TANPA query
    spasial sama sekali -- ~53 detik itu hilang total dari jalur scoring,
    dipindah jadi biaya one-time script (dijalankan manual, sama pola dgn
    fetch_kml_massal.py/spatial_join_kecamatan.py).

    **Konsekuensi**: usulan baru/geometri baru (fetch_kml_massal.py) yang
    belum sempat di-`spatial_join_koridor_radius.py`-kan akan punya
    koridor_radius_50m NULL -- dianggap "tidak ketemu" (jatuh ke fallback
    lama), BUKAN error/tersedia:false, persis sama toleransinya dgn
    kode_kecamatan NULL utk C.A1. Jalankan ulang script itu (tanpa --force,
    idempotent, cuma isi yg NULL) setelah reimport usulan/refresh geometri
    kalau ingin kolom ini ikut update."""
    rule = rules.get("D")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah koridor belum diset di database."}

    kode_koridor = (row.get("kode_koridor") or "").strip()
    ketemu_di_bappenas = False
    if kode_koridor:
        cached = (ctx or {}).get("bappenas_koridor_no_koridor_set") if ctx else None
        if cached is not None:
            ketemu_di_bappenas = kode_koridor in cached
        else:
            with db_cursor() as cur:
                cur.execute("SELECT 1 FROM bappenas_koridor WHERE no_koridor = %s LIMIT 1", (kode_koridor,))
                ketemu_di_bappenas = cur.fetchone() is not None

    if ketemu_di_bappenas:
        sub = rule["subs"]["TERIDENTIFIKASI"]
        return {
            "tersedia": True, "nilai": sub["nilai"],
            "keterangan": f"{sub['label']} (kode_koridor '{kode_koridor}' ditemukan di bappenas_koridor).",
        }

    koridor_terdekat = (row.get("koridor_radius_50m") or "").strip()
    if koridor_terdekat and "TIDAK_LANGSUNG" in rule["subs"]:
        sub = rule["subs"]["TIDAK_LANGSUNG"]
        return {
            "tersedia": True, "nilai": sub["nilai"],
            "keterangan": (
                f"{sub['label']} (rute usulan dlm radius {_D_V2_RADIUS_TIDAK_LANGSUNG_M:.0f}m "
                f"dari koridor '{koridor_terdekat}', formula kerangka CPIT 27.7.26, "
                "precomputed scripts/spatial_join_koridor_radius.py)."
            ),
        }

    # Fallback: kode_koridor kosong atau tak ketemu di bappenas_koridor -- pakai logika resmi apa adanya.
    status_balai = (row.get("status_koridor_balai") or "").strip().upper()
    if status_balai == "SESUAI":
        sub, sumber = rule["subs"]["TERIDENTIFIKASI"], "verifikasi Balai (kode_koridor tak ketemu di bappenas_koridor)"
    elif status_balai:
        sub = rule["subs"].get("LAINNYA_BALAI") or rule["subs"]["LAINNYA"]
        sumber = "verifikasi Balai (kode_koridor tak ketemu di bappenas_koridor)"
    elif kode_koridor:
        sub, sumber = rule["subs"]["TERIDENTIFIKASI"], "perkiraan dari kode koridor (tak ketemu di bappenas_koridor)"
    else:
        sub, sumber = rule["subs"]["LAINNYA"], "perkiraan dari kode koridor"
    return {"tersedia": True, "nilai": sub["nilai"], "keterangan": f"{sub['label']} ({sumber})."}


def _ijd_score_rc(row: dict, rules: dict, ctx: dict = None) -> dict:
    rule = rules.get("F")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah RC belum diset di database."}

    nilai_list, detail = [], []
    for label, pemda_col, balai_col in _RC_FIELD_MAP:
        status = row.get(balai_col) or row.get(pemda_col)
        if not status:
            detail.append(f"{label}: belum diisi")
            continue
        sumber = "Balai" if row.get(balai_col) else "Pemda"
        sub_key = f"{label}_{status.strip().upper().replace(' ', '_')}"
        sub = rule["subs"].get(sub_key)
        if not sub:
            detail.append(f"{label}: status '{status}' tidak dikenali kaidah")
            continue
        nilai_list.append(sub["nilai"])
        detail.append(f"{label}: {status} ({sumber}) → {sub['nilai']:.0f}")

    if not nilai_list:
        return {"tersedia": False, "keterangan": "Belum ada status RC (DED/RAB/Dokling/Lahan) yang terisi."}

    nilai = sum(nilai_list) / len(nilai_list)
    return {
        "tersedia": True,
        "nilai": round(nilai, 1),
        "keterangan": "; ".join(detail) + f" — rata-rata dari {len(nilai_list)}/4 komponen RC yang terisi.",
    }


# bucket_ip raster (scripts/import_indeks_penanaman_raster.py, cuma 3 nilai
# krn raster sumbernya cuma 3 kelas tanam) -> sub_kode ijd_scoring_rules.
_A2IP_RASTER_BUCKET_TO_SUB = {
    "100-150": "A2IP_100_150", "150-199": "A2IP_150_200", "GT300": "A2IP_GT300",
}


def _ijd_score_kemanfaatan(row: dict, rules: dict, ctx: dict = None) -> dict:
    """Versi LAMA parameter C (ambang tetap Tabel 4 PDF) -- TIDAK LAGI
    dipakai `_IJD_SCORERS["C"]` sejak 29 Jul 2026 (digantikan
    `_ijd_score_kemanfaatan_v2`, formula equal-interval kerangka CPIT
    27.7.26, promosi resmi atas permintaan eksplisit user). Tetap ada di
    kode sbg referensi/riwayat, sama pola dgn `_ijd_score_tematik`/
    `_ijd_score_kemantapan`/`_ijd_score_koridor` lama.

    Parameter C kaidah 2026 — sub A1 (kepadatan penduduk kecamatan, bobot
    35%) + A2 produktivitas padi kabupaten (proksi "Produktivitas Ton/Ha",
    12% dari 35% A2) + A2 Indeks Penanaman kabupaten (11% dari 35% A2,
    Kertas Kerja.xlsx -- Luas Lahan 12% masih menunggu data yg skalanya
    cocok, lihat schema_kertas_kerja.sql) + A3 lalu lintas (kepemilikan
    kendaraan per km jalan kabupaten, substitusi LHR yang belum ada sumber
    -- dokumen resmi mengizinkan rasio kabupaten sbg fallback). Nilai rules
    sudah tertimbang.

    A1 primer dari kecamatan_data_turunan (kunci kode_kecamatan). Kalau
    usulan.kode_kecamatan NULL atau kecamatannya tak dikenal/kosong
    datanya, A1 fallback ke PROKSI kabupaten (23 Jul 2026): kepadatan
    rata-rata tertimbang (total penduduk / total luas) seluruh kecamatan
    kabupaten dari bps_kecamatan_demografi -- BUKAN penerapan literal
    dokumen resmi (Table 4 A1 eksplisit per-kecamatan, beda dari A3 yang
    eksplisit mengizinkan rasio kabupaten), selalu ditandai "PROKSI
    kabupaten" di keterangan supaya tidak disalahartikan sbg kepadatan
    kecamatan usulan sebenarnya. A1 cuma benar-benar "belum tersedia"
    kalau kode_kab-nya juga tak ter-resolve (wilayah_mapping tak match)
    ATAU bps_kecamatan_demografi kosong utk kabupaten itu. Ini
    diputuskan 22 Jul 2026 setelah audit menemukan kode_kecamatan NULL utk
    SEMUA usulan nasional (lihat docs/MEMORY.md): memblokir C secara total
    krn 1 sub-parameter yang genuinely butuh geometri terlalu konservatif,
    padahal A2 (bps_kabupaten_padi, bps_kabupaten_indeks_penanaman) & A3
    (bps_kabupaten_kendaraan ÷ bps_kabupaten_jalan) murni level kabupaten
    dan sudah lama pakai fallback kab_by_wilayah/wilayah_mapping yang sama
    dgn A3 tematik di _ijd_score_tematik & NPR (_bappenas_kode_kab) --
    sekarang A2/A3 dibuka pakai fallback yang sama, hanya A1 yang tetap bisa
    "belum tersedia" sendirian. `nilai` jadi jumlah sub yang match (bisa
    kurang dari 3 sub kalau sebagian belum tersedia); `tersedia: False`
    HANYA kalau tidak ada satupun sub yang berhasil dihitung (bukan cuma A1
    kosong)."""
    rule = rules.get("C")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah kemanfaatan belum diset di database."}

    kode_kec = row.get("kode_kecamatan")
    if kode_kec:
        kode_kab = kode_kec // 1000
    elif ctx and "kab_by_wilayah" in ctx:
        kode_kab = ctx["kab_by_wilayah"].get((row.get("provinsi"), row.get("kabupaten_kota")))
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten FROM wilayah_mapping "
                "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
                (row.get("provinsi"), row.get("kabupaten_kota")),
            )
            r = cur.fetchone()
        kode_kab = r["kode_kabupaten"] if r else None

    def _a1_sub_kode(kepadatan):
        if kepadatan > 1000:
            return "A1_GT1000"
        if kepadatan >= 500:
            return "A1_500_1000"
        if kepadatan >= 100:
            return "A1_100_500"
        return "A1_LT100"

    nilai = 0.0
    ada_sub = False
    detail = []

    kec = None
    if kode_kec:
        if ctx and "kepadatan_by_kec" in ctx:
            kec = ctx["kepadatan_by_kec"].get(kode_kec)
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT kecamatan, kepadatan_per_km2 FROM kecamatan_data_turunan "
                    "WHERE kode_kecamatan = %s ORDER BY tahun DESC LIMIT 1",
                    (kode_kec,),
                )
                kec = cur.fetchone()

    if kec and kec["kepadatan_per_km2"] is not None:
        kepadatan = float(kec["kepadatan_per_km2"])
        sub = rule["subs"][_a1_sub_kode(kepadatan)]
        nilai += sub["nilai"]
        ada_sub = True
        detail.append(f"Kec. {kec['kecamatan']}: {sub['label']} (kepadatan {kepadatan:,.0f} jiwa/km2)")
    else:
        # Fallback PROKSI kabupaten (23 Jul 2026) -- kepadatan rata-rata
        # tertimbang (total penduduk / total luas) seluruh kecamatan
        # kabupaten dari bps_kecamatan_demografi, dipakai HANYA kalau
        # kode_kecamatan usulan tidak diketahui atau kecamatannya tidak
        # dikenal/kosong datanya. Ini BUKAN penerapan literal dokumen resmi
        # (Table 4 A1 eksplisit per-kecamatan, beda dari A3 yang eksplisit
        # mengizinkan rasio kabupaten) -- ditandai jelas "proksi kabupaten"
        # di keterangan supaya tidak disalahpahami sbg kepadatan kecamatan
        # usulan yang sebenarnya.
        if not kode_kec:
            alasan_kec = "usulan belum dihubungkan ke kecamatan (kolom kode_kecamatan — interim manual, spatial-join menunggu SHP batas kecamatan)"
        elif not kec:
            alasan_kec = f"kode kecamatan {kode_kec} tidak dikenal di master"
        else:
            alasan_kec = f"kepadatan penduduk Kec. {kec['kecamatan']} belum tersedia (buku Dalam Angka provinsi ybs. belum diimpor)"

        kepadatan_kab = (ctx["kepadatan_kab_by_kab"].get(kode_kab) if ctx and "kepadatan_kab_by_kab" in ctx
                          else None)
        if kepadatan_kab is None and not (ctx and "kepadatan_kab_by_kab" in ctx) and kode_kab:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT SUM(jumlah_penduduk) AS total_penduduk, SUM(luas_km2_derived) AS total_luas "
                    "FROM bps_kecamatan_demografi WHERE kode_kab = %s AND jumlah_penduduk IS NOT NULL "
                    "AND luas_km2_derived IS NOT NULL AND luas_km2_derived > 0",
                    (f"{kode_kab:04d}",),
                )
                r = cur.fetchone()
                if r and r["total_luas"]:
                    kepadatan_kab = float(r["total_penduduk"]) / float(r["total_luas"])

        if kepadatan_kab is not None:
            sub = rule["subs"][_a1_sub_kode(kepadatan_kab)]
            nilai += sub["nilai"]
            ada_sub = True
            detail.append(
                f"A1 ({alasan_kec}): {sub['label']} — PROKSI kabupaten "
                f"(kepadatan rata-rata kab. {kepadatan_kab:,.0f} jiwa/km2, bukan kecamatan usulan sebenarnya)"
            )
        else:
            detail.append(f"A1: {alasan_kec}, dan kepadatan rata-rata kabupaten juga tidak tersedia")

    if not kode_kab:
        detail.append("A2: kabupaten usulan tidak diketahui (wilayah_mapping tidak match, lihat build_wilayah_mapping.py)")
    elif any(k.startswith("A2_") for k in rule["subs"]):
        padi = (ctx["produktivitas_padi_by_kab"].get(kode_kab) if ctx and "produktivitas_padi_by_kab" in ctx
                else None)
        if padi is None and not (ctx and "produktivitas_padi_by_kab" in ctx):
            with db_cursor() as cur:
                cur.execute(
                    "SELECT nama_kab, produktivitas_ku_ha FROM bps_kabupaten_padi "
                    "WHERE kode_kab = %s ORDER BY tahun DESC LIMIT 1",
                    (f"{kode_kab:04d}",),
                )
                padi = cur.fetchone()
        if padi and padi.get("produktivitas_ku_ha") is not None:
            ku_ha = float(padi["produktivitas_ku_ha"])
            if ku_ha > 60:
                sub_a2 = rule["subs"]["A2_GT6"]
            elif ku_ha >= 50:
                sub_a2 = rule["subs"]["A2_5_6"]
            elif ku_ha >= 40:
                sub_a2 = rule["subs"]["A2_4_5"]
            elif ku_ha >= 30:
                sub_a2 = rule["subs"]["A2_3_4"]
            else:
                sub_a2 = rule["subs"]["A2_LT3"]
            nilai += sub_a2["nilai"]
            ada_sub = True
            detail.append(f"{sub_a2['label']} (produktivitas padi kab. {ku_ha/10:.1f} ton/ha, proksi kabupaten)")
        else:
            detail.append("A2: produktivitas padi kabupaten belum tersedia (buku Dalam Angka belum diimpor)")
    else:
        detail.append("Produktivitas (A2) belum tersedia.")

    if not kode_kab:
        detail.append("A2 IP: kabupaten usulan tidak diketahui (wilayah_mapping tidak match)")
    elif any(k.startswith("A2IP_") for k in rule["subs"]):
        # Sumber PRIMER (21 Jul 2026): raster resmi Dit. SDA (Maps/IP2019-2024,
        # zonal statistics per kabupaten, scripts/import_indeks_penanaman_raster.py)
        # -- diutamakan drpd sumber SEKUNDER (Kertas Kerja.xlsx, "DATA SEKUNDER"
        # per label sumbernya sendiri). Raster cuma py 3 kelas kasar (bucket_ip
        # 100-150/150-199/GT300, lihat KELAS_TO_BUCKET di importer), fallback
        # ke Kertas Kerja (skala % kontinu, 5 bucket) kalau kabupaten ybs tak
        # tercakup raster.
        raster_bucket = (ctx["ip_raster_by_kab"].get(kode_kab) if ctx and "ip_raster_by_kab" in ctx
                          else None)
        if raster_bucket is None and not (ctx and "ip_raster_by_kab" in ctx):
            with db_cursor() as cur:
                cur.execute(
                    "SELECT bucket_ip FROM bps_kabupaten_indeks_penanaman_raster "
                    "WHERE kode_kab = %s ORDER BY tahun DESC LIMIT 1",
                    (f"{kode_kab:04d}",),
                )
                r = cur.fetchone()
                raster_bucket = r["bucket_ip"] if r else None
        sub_ip = None
        if raster_bucket:
            sub_ip = rule["subs"].get(_A2IP_RASTER_BUCKET_TO_SUB.get(raster_bucket, ""))
            if sub_ip:
                detail.append(f"{sub_ip['label']} (raster resmi Dit. SDA, kelas tanam kabupaten dominan)")

        if not sub_ip:
            ip = (ctx["indeks_penanaman_by_kab"].get(kode_kab) if ctx and "indeks_penanaman_by_kab" in ctx
                  else None)
            if ip is None and not (ctx and "indeks_penanaman_by_kab" in ctx):
                with db_cursor() as cur:
                    cur.execute(
                        "SELECT indeks_penanaman_pct FROM bps_kabupaten_indeks_penanaman "
                        "WHERE kode_kab = %s ORDER BY tahun DESC LIMIT 1",
                        (f"{kode_kab:04d}",),
                    )
                    r = cur.fetchone()
                    ip = float(r["indeks_penanaman_pct"]) if r and r["indeks_penanaman_pct"] is not None else None
            if ip is not None:
                if ip > 300:
                    sub_ip = rule["subs"]["A2IP_GT300"]
                elif ip >= 200:
                    sub_ip = rule["subs"]["A2IP_200_300"]
                elif ip >= 150:
                    sub_ip = rule["subs"]["A2IP_150_200"]
                elif ip >= 100:
                    sub_ip = rule["subs"]["A2IP_100_150"]
                else:
                    sub_ip = rule["subs"]["A2IP_LT100"]
                detail.append(f"{sub_ip['label']} (indeks penanaman kab. {ip:.0f}%, Kertas Kerja.xlsx — sumber sekunder)")

        if sub_ip:
            nilai += sub_ip["nilai"]
            ada_sub = True
        else:
            detail.append("A2: indeks penanaman kabupaten belum tersedia (raster & Kertas Kerja.xlsx tak mencakup kab. ini)")
        detail.append("Luas Lahan (sub A2) belum tersedia.")
    else:
        detail.append("Indeks Penanaman (A2) belum tersedia.")

    if not kode_kab:
        detail.append("A3: kabupaten usulan tidak diketahui (wilayah_mapping tidak match)")
    elif any(k.startswith("A3_") for k in rule["subs"]):
        rasio = (ctx["kendaraan_per_km_by_kab"].get(kode_kab) if ctx and "kendaraan_per_km_by_kab" in ctx
                 else None)
        if rasio is None and not (ctx and "kendaraan_per_km_by_kab" in ctx):
            with db_cursor() as cur:
                cur.execute(
                    "SELECT k.jumlah / j.panjang_total_km AS per_km FROM bps_kabupaten_kendaraan k "
                    "JOIN bps_kabupaten_jalan j ON j.kode_kab = k.kode_kab "
                    "WHERE k.kode_kab = %s AND j.panjang_total_km > 0 AND k.jumlah IS NOT NULL "
                    "ORDER BY k.tahun DESC LIMIT 1",
                    (f"{kode_kab:04d}",),
                )
                r = cur.fetchone()
                rasio = float(r["per_km"]) if r else None
        if rasio is not None:
            if rasio > 1000:
                sub_a3 = rule["subs"]["A3_GT1000"]
            elif rasio >= 600:
                sub_a3 = rule["subs"]["A3_600_1000"]
            elif rasio >= 300:
                sub_a3 = rule["subs"]["A3_300_600"]
            elif rasio >= 100:
                sub_a3 = rule["subs"]["A3_100_300"]
            else:
                sub_a3 = rule["subs"]["A3_LT100"]
            nilai += sub_a3["nilai"]
            ada_sub = True
            detail.append(f"{sub_a3['label']} (kepemilikan kendaraan kab. {rasio:,.0f}/km, proksi kabupaten)")
        else:
            detail.append("A3: rasio kendaraan/km kabupaten belum tersedia (data kendaraan atau panjang jalan belum lengkap)")
    else:
        detail.append("Lalu lintas (A3) belum tersedia.")

    if not ada_sub:
        return {"tersedia": False, "keterangan": "; ".join(detail) + "."}
    return {"tersedia": True, "nilai": nilai, "keterangan": "; ".join(detail) + "."}


def _c1_total_penduduk_dilalui_per_usulan() -> dict:
    """Total penduduk YANG DILALUI RUTE tiap usulan -- SUM jumlah_penduduk
    seluruh kecamatan di usulan_kecamatan_dilalui (spatial_join_kecamatan_
    multi.py, per usulan bisa >1 kecamatan), BUKAN cuma kode_kecamatan
    dominan (koreksi 28 Jul 2026 atas permintaan user: "Jumlah Penduduk"
    di kerangka CPIT dibaca sbg total penduduk yg dilalui ruas usulan,
    bukan penduduk 1 kecamatan tunggal). Cakupan: 2.865/3.072 usulan
    (93,3%) sudah py baris di usulan_kecamatan_dilalui.
    Return {usulan_id: (total_penduduk, kode_provinsi)}."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT d.usulan_id, d.kode_kabupaten, k.jumlah_penduduk "
            "FROM usulan_kecamatan_dilalui d "
            "JOIN LATERAL ("
            "  SELECT jumlah_penduduk FROM kecamatan_data_turunan kt "
            "  WHERE kt.kode_kecamatan = d.kode_kecamatan ORDER BY kt.tahun DESC LIMIT 1"
            ") k ON true "
            "WHERE k.jumlah_penduduk IS NOT NULL"
        )
        rows = cur.fetchall()
    totals: dict = {}
    for r in rows:
        acc = totals.setdefault(r["usulan_id"], [0.0, r["kode_kabupaten"] // 100])
        acc[0] += float(r["jumlah_penduduk"])
    return {uid: (total, prov) for uid, (total, prov) in totals.items()}


def _c1_kuadran_penduduk_ctx() -> dict:
    """Batch min/max PER PROVINSI dari total-penduduk-dilalui-per-usulan
    (_c1_total_penduduk_dilalui_per_usulan) -- dipakai
    _ijd_score_kemanfaatan_c1_v2. Universe pembanding SEKARANG level
    usulan (total penduduk yg dilalui rute), BUKAN level kecamatan
    mentah -- supaya konsisten dgn metrik "total penduduk dilalui"
    (usulan yg melintasi banyak kecamatan dibandingkan thd usulan lain
    yg juga bisa melintasi banyak kecamatan, bukan thd populasi 1
    kecamatan tunggal). Dihitung ULANG setiap kali dipanggil -- lihat
    catatan stabilitas di docstring fungsi scorer-nya."""
    per_usulan = _c1_total_penduduk_dilalui_per_usulan()
    by_provinsi: dict = {}
    for total, kode_prov in per_usulan.values():
        by_provinsi.setdefault(kode_prov, []).append(total)
    return {prov: (min(vals), max(vals)) for prov, vals in by_provinsi.items()}


def _ijd_score_kemanfaatan_c1_v2(row: dict, ctx: dict = None) -> dict:
    """Varian ALTERNATIF sub-parameter C.A1 (Jumlah Penduduk), BUKAN
    pengganti _ijd_score_kemanfaatan (yang resmi dipakai _IJD_SCORERS) --
    fungsi terpisah, dibuat 27 Jul 2026 menguji metode "kuadran equal-
    interval per provinsi" yang tertulis di docs/docs/27.7.26 KERANGKA
    PENGGUNAAN DATA UNTUK APLIKASI CPIT.xlsx sheet "Penilaian
    Teknokratis" baris C1 ("Equal Interval Range dibagi rata jadi 4 (25,
    50, 75, 100)"), BUKAN 4 ambang kepadatan tetap Tabel 4 PDF
    (>1000/500-1000/100-500/<100 jiwa/km2) yang dipakai
    _ijd_score_kemanfaatan saat ini -- beda metrik juga: JUMLAH PENDUDUK
    mentah (bukan KEPADATAN per km2).

    KOREKSI 28 Jul 2026 (permintaan eksplisit user): "Jumlah Penduduk"
    dibaca sbg TOTAL PENDUDUK YANG DILALUI RUTE usulan -- SUM jumlah_
    penduduk seluruh kecamatan di usulan_kecamatan_dilalui (bisa >1
    kecamatan per usulan, dari spatial_join_kecamatan_multi.py), BUKAN
    cuma populasi 1 kecamatan dominan (kode_kecamatan) spt versi
    sebelumnya. Konsekuensinya, universe pembanding kuadran JUGA berubah
    ikut level usulan: dibandingkan thd total-penduduk-dilalui usulan
    LAIN di provinsi yang sama (_c1_total_penduduk_dilalui_per_usulan),
    bukan thd populasi kecamatan mentah lagi -- supaya apples-to-apples
    (usulan yg melintasi banyak kecamatan dibandingkan dgn usulan lain
    yg juga bisa melintasi banyak kecamatan).

    Kuadran: kuadran 1 = [min, min+range/4] -> 25, kuadran 2 = (kuadran1,
    min+range/2] -> 50, kuadran 3 = (kuadran2, min+3*range/4] -> 75,
    kuadran 4 = (kuadran3, max] -> 100.

    **Catatan stabilitas (temuan dari contoh kerja user, screenshot
    27 Jul 2026)**: batas kuadran BUKAN konstanta -- selalu dihitung
    ULANG dari min/max TERKINI (`_c1_kuadran_penduduk_ctx`, query live,
    tidak di-cache lintas panggilan). Ini berarti skor usulan A bisa
    BERUBAH semata krn usulan LAIN di provinsi yang sama mendapat data
    penduduk-dilalui baru yang mengubah min/max -- beda fundamental dari
    ambang tetap Tabel 4 PDF yang stabil lintas waktu. Ini bukan bug
    implementasi, tapi konsekuensi inheren metode "kuadran relatif" itu
    sendiri -- perlu disadari sebelum dipakai utk skoring resmi (skor
    bisa "melayang" tanpa perubahan data usulan itu sendiri).

    Cakupan: 2.865/3.072 usulan (93,3%) py baris di usulan_kecamatan_
    dilalui. Usulan yg belum (blm sempat spatial-join) fallback ke
    kode_kecamatan tunggal (populasi 1 kecamatan saja, ditandai jelas di
    keterangan) supaya tidak "tersedia: False" tanpa perlu."""
    usulan_id = row.get("id")
    total_dilalui = None
    kode_prov = None

    cached_totals = (ctx or {}).get("c1_total_penduduk_dilalui") if ctx else None
    if cached_totals is not None:
        entry = cached_totals.get(usulan_id)
    elif ctx and "c1_total_penduduk_dilalui" in ctx:
        entry = None
    else:
        entry = _c1_total_penduduk_dilalui_per_usulan().get(usulan_id)
    if entry:
        total_dilalui, kode_prov = entry
        sumber_populasi = "total penduduk kecamatan yang dilalui rute (usulan_kecamatan_dilalui)"

    kode_kec = row.get("kode_kecamatan")
    if total_dilalui is None:
        # Fallback: usulan belum ada di usulan_kecamatan_dilalui (blm
        # spatial-join) -- pakai populasi kode_kecamatan tunggal saja,
        # ditandai jelas beda cakupan dari mayoritas usulan lain.
        if not kode_kec:
            return {"tersedia": False, "keterangan": "Usulan belum dihubungkan ke kecamatan manapun (kode_kecamatan & usulan_kecamatan_dilalui kosong)."}
        with db_cursor() as cur:
            cur.execute(
                "SELECT jumlah_penduduk FROM kecamatan_data_turunan WHERE kode_kecamatan = %s "
                "ORDER BY tahun DESC LIMIT 1",
                (kode_kec,),
            )
            r = cur.fetchone()
        if not r or r["jumlah_penduduk"] is None:
            return {"tersedia": False, "keterangan": "Usulan belum ada di usulan_kecamatan_dilalui, dan populasi kode_kecamatan tunggalnya juga belum tersedia."}
        total_dilalui = float(r["jumlah_penduduk"])
        kode_prov = kode_kec // 100000
        sumber_populasi = "populasi 1 kecamatan dominan (fallback, usulan blm ada di usulan_kecamatan_dilalui)"

    range_prov = (ctx or {}).get("c1_kuadran_by_provinsi", {}).get(kode_prov) if ctx else None
    if range_prov is None and not (ctx and "c1_kuadran_by_provinsi" in ctx):
        range_prov = _c1_kuadran_penduduk_ctx().get(kode_prov)
    if not range_prov:
        return {"tersedia": False, "keterangan": f"Rentang total-penduduk-dilalui provinsi (kode {kode_prov}) belum tersedia."}

    mn, mx = float(range_prov[0]), float(range_prov[1])
    rentang = mx - mn
    if rentang <= 0:
        # Semua usulan provinsi ini py total sama (rentang 0) --
        # tidak ada kuadran yang bermakna, taruh semua di kuadran 1.
        nilai, kuadran = 25.0, 1
    else:
        posisi = (total_dilalui - mn) / rentang
        if posisi <= 0.25:
            nilai, kuadran = 25.0, 1
        elif posisi <= 0.5:
            nilai, kuadran = 50.0, 2
        elif posisi <= 0.75:
            nilai, kuadran = 75.0, 3
        else:
            nilai, kuadran = 100.0, 4

    return {
        "tersedia": True,
        "nilai": nilai,
        "keterangan": (
            f"Kuadran {kuadran}/4 ({sumber_populasi}: {total_dilalui:,.0f} jiwa, "
            f"rentang provinsi {mn:,.0f}-{mx:,.0f} jiwa) — formula alternatif "
            "kerangka CPIT 27.7.26, bukan ambang kepadatan Tabel 4 resmi."
        ),
    }


def _c2_ip_by_kab_ctx() -> dict:
    """Batch {kode_kab (int): indeks_penanaman_pct} dari
    bps_kabupaten_indeks_penanaman (tahun 2024) -- dipakai
    _ijd_score_kemanfaatan_c2_ip_v2. Tabel ini SEKARANG sumbernya OPLAH
    utk 507/514 kabupaten (disinkronkan scripts/import_ip_oplah.py 27-28
    Jul 2026, lihat docs/perbandingan_ip_oplah_vs_bps_kabupaten_indeks_
    penanaman.md), fallback Kertas Kerja.xlsx utk 7 sisanya yang gagal
    cocok nama (5 Kota Adm. DKI Jakarta, Kepulauan Seribu,
    Padangsidimpuan) -- BUKAN lagi baca file OPLAH.xlsx langsung di
    runtime spt versi awal fungsi ini (dikoreksi 28 Jul 2026 atas
    permintaan user: skoring harus baca dari tabel yang sudah
    disinkronkan, bukan parsing ulang xlsx tiap panggilan)."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT kode_kab, indeks_penanaman_pct FROM bps_kabupaten_indeks_penanaman "
            "WHERE tahun = 2024 AND indeks_penanaman_pct IS NOT NULL"
        )
        return {int(r["kode_kab"]): float(r["indeks_penanaman_pct"]) for r in cur.fetchall()}


def _ijd_score_kemanfaatan_c2_ip_v2(row: dict, ctx: dict = None) -> dict:
    """Varian ALTERNATIF sub C.A2b (Indeks Penanaman), BUKAN pengganti
    _ijd_score_kemanfaatan (resmi, _IJD_SCORERS) -- dibuat 27 Jul 2026
    persis formula tertulis di docs/docs/27.7.26 KERANGKA PENGGUNAAN DATA
    UNTUK APLIKASI CPIT.xlsx sheet "Penilaian Teknokratis" baris C2 Indeks
    Penanaman: "= nilai IP di kab / nilai IP max se Indonesia * 100".

    Sumber data: `bps_kabupaten_indeks_penanaman.indeks_penanaman_pct`
    (tahun 2024) -- lihat `_c2_ip_by_kab_ctx`. DIKOREKSI 28 Jul 2026 atas
    permintaan user: awalnya fungsi ini baca `IP 2019-2024, OPLAH.xlsx`
    langsung di runtime (`_load_ip_oplah_2024`, sudah dihapus), padahal
    tabel `bps_kabupaten_indeks_penanaman` SUDAH disinkronkan dari file
    OPLAH yang sama persis (`scripts/import_ip_oplah.py`, 507/514
    kabupaten) -- membaca xlsx ulang di runtime cuma duplikasi kerja &
    berisiko drift dari tabel yang sudah jadi sumber kebenaran. Sekarang
    scorer ini baca tabel itu langsung, sama pola dgn semua fungsi C
    lainnya (C2-Produksi, C2-LuasLahan, dst. semuanya query tabel, bukan
    file).

    Beda dari _ijd_score_kemanfaatan (C.A2b resmi, ambang Tabel 4 PDF
    absolut >300/200-299/150-199/100-149/<100%, sumber raster Dit. SDA
    lalu fallback Kertas Kerja.xlsx): di sini nilai IP kabupaten
    dinormalisasi RELATIF ke IP MAKSIMUM NASIONAL (rasio 0-100%), lalu
    rasio itu sendiri dibagi ke 4 kuadran sama besar (0-25/25-50/50-75/
    75-100) -> skor 25/50/75/100 (pola "Equal Interval jadi 4" yang sama
    disebut kerangka utk C1/C2/C3 semuanya). BEDA dari
    _ijd_score_kemanfaatan_c1_v2: di sini kuadrannya FIXED 25/50/75/100
    pada skala rasio 0-100 itu sendiri (bukan dihitung ulang dari
    min-max mentah), krn rasio sudah dinormalisasi ke [0,100] oleh
    pembagian thd IP maks -- jadi TIDAK kena masalah instabilitas
    "geser kalau ada data baru" yang didokumentasikan di C1 (IP maks
    baru cuma mengubah rasio kabupaten lain sedikit, tidak menggeser
    definisi kuadran itu sendiri).

    None/tersedia=False kalau kabupaten usulan tidak diketahui atau
    kolomnya NULL di bps_kabupaten_indeks_penanaman (7 kabupaten yang
    gagal disinkronkan OPLAH: 5 Kota Adm. DKI Jakarta, Kepulauan Seribu,
    Padangsidimpuan -- lihat docs/perbandingan_ip_oplah_vs_bps_
    kabupaten_indeks_penanaman.md §2)."""
    kode_kec = row.get("kode_kecamatan")
    if kode_kec:
        kode_kab = kode_kec // 1000
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten FROM wilayah_mapping "
                "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
                (row.get("provinsi"), row.get("kabupaten_kota")),
            )
            r = cur.fetchone()
        kode_kab = r["kode_kabupaten"] if r else None
    if not kode_kab:
        return {"tersedia": False, "keterangan": "Kabupaten usulan tidak diketahui (wilayah_mapping tidak match)."}

    ip_by_kab = (ctx or {}).get("c2_ip_by_kab") if ctx else None
    if ip_by_kab is None:
        ip_by_kab = _c2_ip_by_kab_ctx()
    ip_kab = ip_by_kab.get(kode_kab)
    if ip_kab is None:
        return {"tersedia": False, "keterangan": f"indeks_penanaman_pct kabupaten kode {kode_kab} kosong di bps_kabupaten_indeks_penanaman."}
    if not ip_by_kab:
        return {"tersedia": False, "keterangan": "Data indeks_penanaman_pct nasional belum termuat."}

    ip_maks_nasional = max(ip_by_kab.values())
    rasio = ip_kab / ip_maks_nasional * 100 if ip_maks_nasional > 0 else 0.0
    if rasio <= 25:
        nilai, kuadran = 25.0, 1
    elif rasio <= 50:
        nilai, kuadran = 50.0, 2
    elif rasio <= 75:
        nilai, kuadran = 75.0, 3
    else:
        nilai, kuadran = 100.0, 4

    return {
        "tersedia": True,
        "nilai": nilai,
        "keterangan": (
            f"Kuadran {kuadran}/4 (IP kab. {ip_kab:.1f}%, rasio thd IP maks nasional "
            f"{ip_maks_nasional:.1f}% = {rasio:.1f}%) — formula alternatif kerangka "
            "CPIT 27.7.26, sumber bps_kabupaten_indeks_penanaman (tersinkron OPLAH), "
            "bukan ambang Tabel 4 resmi."
        ),
    }


def _c2_kuadran_luas_lahan_ctx() -> dict:
    """Batch MIN/MAX nasional lahan_baku_sawah_ha dari
    bps_kabupaten_indeks_penanaman (tahun 2024, sudah disinkronkan dari
    IP 2019-2024 OPLAH.xlsx utk 49 kabupaten + fallback Kertas Kerja.xlsx
    utk sisanya -- lihat scripts/import_ip_oplah.py), dipakai
    _ijd_score_kemanfaatan_c2_luas_lahan_v2. Dihitung ulang tiap dipanggil
    (bukan konstanta), sama pola dgn _c1_kuadran_penduduk_ctx."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT MIN(lahan_baku_sawah_ha) AS mn, MAX(lahan_baku_sawah_ha) AS mx "
            "FROM bps_kabupaten_indeks_penanaman WHERE tahun = 2024 "
            "AND lahan_baku_sawah_ha IS NOT NULL"
        )
        r = cur.fetchone()
        return (float(r["mn"]), float(r["mx"])) if r and r["mx"] is not None else None


def _ijd_score_kemanfaatan_c2_luas_lahan_v2(row: dict, ctx: dict = None) -> dict:
    """Varian ALTERNATIF sub C.A2 "Luas Lahan" (kerangka CPIT 27.7.26 sheet
    "Penilaian Teknokratis" baris C2, bobot 20% dari 35% C2) -- BUKAN
    pengganti resmi (parameter ini TIDAK ADA sama sekali di
    _ijd_score_kemanfaatan/_IJD_SCORERS saat ini, sebelumnya ditandai
    "TIDAK TERSEDIA" di docs/kajian_sumber_data_parameter_ijd.md).

    BEDA cara baca kerangka dari sub "Indeks Penanaman" di baris atasnya:
    baris Indeks Penanaman py formula eksplisit di kolom kanan ("= nilai
    IP di kab / nilai IP max se Indonesia * 100"), sementara baris "Luas
    Lahan" (dan "Produksi") CUMA bilang "dibagi 4 kuadran" TANPA embel-
    embel "per provinsi" (beda dari C1 Jumlah Penduduk & C3 Kepemilikan
    Kendaraan yang eksplisit "per provinsi" di catatannya) -- dibaca di
    sini sbg kuadran skala NASIONAL langsung dari nilai lahan_baku_sawah_ha
    mentah (bukan rasio-ke-maks dulu spt Indeks Penanaman), krn itu bacaan
    paling harfiah dari "Equal Interval Range dibagi rata jadi 4" tanpa
    kualifikasi tambahan. INI ASUMSI PEMBACAAN, belum dikonfirmasi pemilik
    kaidah -- beri tahu kalau ternyata dimaksudkan per-provinsi spt C1/C3.

    Sumber data: bps_kabupaten_indeks_penanaman.lahan_baku_sawah_ha
    (sinkron dari IP 2019-2024 OPLAH.xlsx sheet "IP OPLAH" utk 49
    kabupaten, fallback Kertas Kerja.xlsx utk sisanya -- lihat
    scripts/import_ip_oplah.py). Rentang nasional per 27 Jul 2026: 0 -
    126.088,43 ha (479 kabupaten berdata)."""
    kode_kec = row.get("kode_kecamatan")
    if kode_kec:
        kode_kab = kode_kec // 1000
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten FROM wilayah_mapping "
                "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
                (row.get("provinsi"), row.get("kabupaten_kota")),
            )
            r = cur.fetchone()
        kode_kab = r["kode_kabupaten"] if r else None
    if not kode_kab:
        return {"tersedia": False, "keterangan": "Kabupaten usulan tidak diketahui (wilayah_mapping tidak match)."}

    rentang = (ctx or {}).get("luas_lahan_kuadran_nasional") if ctx else None
    if rentang is None and not (ctx and "luas_lahan_kuadran_nasional" in ctx):
        rentang = _c2_kuadran_luas_lahan_ctx()
    if not rentang:
        return {"tersedia": False, "keterangan": "Rentang nasional lahan_baku_sawah_ha belum tersedia."}
    mn, mx = rentang

    luas_by_kab = (ctx or {}).get("c2_luas_lahan_by_kab") if ctx else None
    if luas_by_kab is not None or (ctx and "c2_luas_lahan_by_kab" in ctx):
        luas = luas_by_kab.get(kode_kab) if luas_by_kab else None
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT lahan_baku_sawah_ha FROM bps_kabupaten_indeks_penanaman "
                "WHERE kode_kab = %s AND tahun = 2024",
                (f"{kode_kab:04d}",),
            )
            r = cur.fetchone()
        luas = float(r["lahan_baku_sawah_ha"]) if r and r["lahan_baku_sawah_ha"] is not None else None
    if luas is None:
        return {"tersedia": False, "keterangan": f"Luas baku sawah kabupaten kode {kode_kab} tidak tersedia."}
    rentang_nilai = mx - mn
    if rentang_nilai <= 0:
        nilai, kuadran = 25.0, 1
    else:
        posisi = (luas - mn) / rentang_nilai
        if posisi <= 0.25:
            nilai, kuadran = 25.0, 1
        elif posisi <= 0.5:
            nilai, kuadran = 50.0, 2
        elif posisi <= 0.75:
            nilai, kuadran = 75.0, 3
        else:
            nilai, kuadran = 100.0, 4

    return {
        "tersedia": True,
        "nilai": nilai,
        "keterangan": (
            f"Kuadran {kuadran}/4 (luas baku sawah kab. {luas:,.0f} ha, rentang nasional "
            f"{mn:,.0f}-{mx:,.0f} ha) — formula alternatif kerangka CPIT 27.7.26, "
            "asumsi kuadran nasional (bukan per-provinsi), belum dikonfirmasi pemilik kaidah."
        ),
    }


def _c2_kuadran_produksi_ctx() -> dict:
    """Batch MIN/MAX nasional produksi_ton (padi, tahun TERBARU per
    kabupaten -- bps_kabupaten_padi py data 2024 & 2025, ambil yang
    terbaru per kode_kab spy tidak mencampur 2 tahun beda dlm 1 rentang),
    dipakai _ijd_score_kemanfaatan_c2_produksi_v2. Dihitung ulang tiap
    dipanggil, sama pola dgn ctx kuadran C1/C2 lainnya."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (kode_kab) kode_kab, produksi_ton FROM bps_kabupaten_padi "
            "WHERE produksi_ton IS NOT NULL ORDER BY kode_kab, tahun DESC"
        )
        nilai_per_kab = [float(r["produksi_ton"]) for r in cur.fetchall()]
    if not nilai_per_kab:
        return None
    return (min(nilai_per_kab), max(nilai_per_kab))


def _ijd_score_kemanfaatan_c2_produksi_v2(row: dict, ctx: dict = None) -> dict:
    """Varian ALTERNATIF sub C.A2 "Produksi" (kerangka CPIT 27.7.26 sheet
    "Penilaian Teknokratis" baris C2, bobot 12% dari 35% C2, CONTOH BOBOT
    40 -> Persentase Bobot 4,8) -- BUKAN pengganti resmi.

    PENTING beda dari C.A2 resmi (_ijd_score_kemanfaatan, sub
    "Produktivitas Ton/Ha", ambang absolut Tabel 4 >6/5-6/4-4,9/3-3,9/<3
    ton/HA -- ukuran per-hektar): kerangka ini LABELNYA "Produksi", bukan
    "Produktivitas" -- dibaca di sini sbg VOLUME PRODUKSI TOTAL kabupaten
    (ton, `bps_kabupaten_padi.produksi_ton`), BUKAN produktivitas per
    hektar (`produktivitas_ku_ha`, kolom yang beda, sudah dipakai skorer
    resmi). Dua metrik yang secara konsep berbeda (kabupaten luas dgn
    produktivitas rendah bisa saja produksi totalnya tinggi krn luas
    lahannya besar, dan sebaliknya) -- INI JUGA ASUMSI PEMBACAAN nama
    kolom "Produksi" di kerangka, belum dikonfirmasi pemilik kaidah sama
    seperti Luas Lahan (lihat _ijd_score_kemanfaatan_c2_luas_lahan_v2).

    Kuadran NASIONAL (bukan per-provinsi, alasan sama dgn Luas Lahan --
    tidak ada qualifier "per provinsi" di catatan kerangka utk baris ini,
    beda dari C1/C3 yang eksplisit). Tahun dipakai: TERBARU per kabupaten
    (bps_kabupaten_padi py 2024 & 2025 campur, ambil yang terbaru per
    kode_kab spy konsisten dgn cara _ijd_score_kemanfaatan resmi baca
    tabel yang sama)."""
    kode_kec = row.get("kode_kecamatan")
    if kode_kec:
        kode_kab = kode_kec // 1000
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten FROM wilayah_mapping "
                "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
                (row.get("provinsi"), row.get("kabupaten_kota")),
            )
            r = cur.fetchone()
        kode_kab = r["kode_kabupaten"] if r else None
    if not kode_kab:
        return {"tersedia": False, "keterangan": "Kabupaten usulan tidak diketahui (wilayah_mapping tidak match)."}

    rentang = (ctx or {}).get("produksi_kuadran_nasional") if ctx else None
    if rentang is None and not (ctx and "produksi_kuadran_nasional" in ctx):
        rentang = _c2_kuadran_produksi_ctx()
    if not rentang:
        return {"tersedia": False, "keterangan": "Rentang nasional produksi_ton belum tersedia."}
    mn, mx = rentang

    produksi_by_kab = (ctx or {}).get("c2_produksi_by_kab") if ctx else None
    if produksi_by_kab is not None or (ctx and "c2_produksi_by_kab" in ctx):
        produksi = produksi_by_kab.get(kode_kab) if produksi_by_kab else None
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT produksi_ton FROM bps_kabupaten_padi WHERE kode_kab = %s "
                "ORDER BY tahun DESC LIMIT 1",
                (f"{kode_kab:04d}",),
            )
            r = cur.fetchone()
        produksi = float(r["produksi_ton"]) if r and r["produksi_ton"] is not None else None
    if produksi is None:
        return {"tersedia": False, "keterangan": f"Produksi padi kabupaten kode {kode_kab} tidak tersedia."}
    rentang_nilai = mx - mn
    if rentang_nilai <= 0:
        nilai, kuadran = 25.0, 1
    else:
        posisi = (produksi - mn) / rentang_nilai
        if posisi <= 0.25:
            nilai, kuadran = 25.0, 1
        elif posisi <= 0.5:
            nilai, kuadran = 50.0, 2
        elif posisi <= 0.75:
            nilai, kuadran = 75.0, 3
        else:
            nilai, kuadran = 100.0, 4

    return {
        "tersedia": True,
        "nilai": nilai,
        "keterangan": (
            f"Kuadran {kuadran}/4 (produksi padi kab. {produksi:,.0f} ton, rentang nasional "
            f"{mn:,.0f}-{mx:,.0f} ton) — formula alternatif kerangka CPIT 27.7.26, "
            "asumsi kuadran nasional dari VOLUME produksi (bukan produktivitas/ha), "
            "belum dikonfirmasi pemilik kaidah."
        ),
    }


def _c3_kuadran_kendaraan_ctx() -> dict:
    """Batch MIN/MAX PER PROVINSI rasio kepemilikan kendaraan/km jalan
    (bps_kabupaten_kendaraan.jumlah ÷ bps_kabupaten_jalan.panjang_total_km,
    SAMA metrik dgn C.A3 resmi _ijd_score_kemanfaatan -- cuma beda cara
    skoring: kuadran per provinsi, bukan ambang absolut Tabel 4), dipakai
    _ijd_score_kemanfaatan_c3_kendaraan_v2. "per provinsi" EKSPLISIT
    disebut di catatan kerangka CPIT baris ini ("dibagi 4 kuadran tapi
    per provinsi") -- dikonfirmasi user 27 Jul 2026, beda dari
    Produksi/Luas Lahan (C2) yang nasional. Satu ratio per kabupaten
    (tahun terbaru k.tahun, pola sama dgn query resmi), dikelompokkan
    kode_kab/100 = kode_provinsi."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (k.kode_kab) k.kode_kab, "
            "k.jumlah / j.panjang_total_km AS per_km "
            "FROM bps_kabupaten_kendaraan k JOIN bps_kabupaten_jalan j ON j.kode_kab = k.kode_kab "
            "WHERE j.panjang_total_km > 0 AND k.jumlah IS NOT NULL "
            "ORDER BY k.kode_kab, k.tahun DESC"
        )
        per_kab = {r["kode_kab"]: float(r["per_km"]) for r in cur.fetchall()}

    by_provinsi: dict = {}
    for kode_kab, per_km in per_kab.items():
        kode_prov = int(kode_kab) // 100
        by_provinsi.setdefault(kode_prov, []).append(per_km)
    return {prov: (min(vals), max(vals)) for prov, vals in by_provinsi.items()}


def _ijd_score_kemanfaatan_c3_kendaraan_v2(row: dict, ctx: dict = None) -> dict:
    """Varian ALTERNATIF sub C.A3 "Kepemilikan Kendaraan" (kerangka CPIT
    27.7.26 sheet "Penilaian Teknokratis" baris C3, bobot 30%, CONTOH
    BOBOT 60 -> Persentase Bobot 9) -- BUKAN pengganti resmi
    (_ijd_score_kemanfaatan A3 block, yang pakai ambang absolut Tabel 4
    >1000/600-1000/300-600/100-300/<100 per km).

    Metrik SAMA dgn resmi (kendaraan ÷ km jalan kabupaten, sumber BPS),
    HANYA cara skoringnya beda: kuadran equal-interval PER PROVINSI
    (dikonfirmasi eksplisit user 27 Jul 2026 dari catatan kerangka
    "dibagi 4 kuadran tapi per provinsi" -- BEDA dari C2 Produksi/Luas
    Lahan yang nasional, dan SAMA pola dgn C1 Jumlah Penduduk)."""
    kode_kec = row.get("kode_kecamatan")
    if kode_kec:
        kode_kab = kode_kec // 1000
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten FROM wilayah_mapping "
                "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
                (row.get("provinsi"), row.get("kabupaten_kota")),
            )
            r = cur.fetchone()
        kode_kab = r["kode_kabupaten"] if r else None
    if not kode_kab:
        return {"tersedia": False, "keterangan": "Kabupaten usulan tidak diketahui (wilayah_mapping tidak match)."}

    kode_prov = kode_kab // 100
    range_by_prov = (ctx or {}).get("c3_kuadran_by_provinsi") if ctx else None
    if range_by_prov is None and not (ctx and "c3_kuadran_by_provinsi" in ctx):
        range_by_prov = _c3_kuadran_kendaraan_ctx()
    range_prov = (range_by_prov or {}).get(kode_prov)
    if not range_prov:
        return {"tersedia": False, "keterangan": f"Rentang rasio kendaraan/km provinsi (kode {kode_prov}) belum tersedia."}
    mn, mx = range_prov

    kendaraan_by_kab = (ctx or {}).get("kendaraan_per_km_by_kab") if ctx else None
    if kendaraan_by_kab is not None or (ctx and "kendaraan_per_km_by_kab" in ctx):
        rasio = kendaraan_by_kab.get(kode_kab) if kendaraan_by_kab else None
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT k.jumlah / j.panjang_total_km AS per_km FROM bps_kabupaten_kendaraan k "
                "JOIN bps_kabupaten_jalan j ON j.kode_kab = k.kode_kab "
                "WHERE k.kode_kab = %s AND j.panjang_total_km > 0 AND k.jumlah IS NOT NULL "
                "ORDER BY k.tahun DESC LIMIT 1",
                (f"{kode_kab:04d}",),
            )
            r = cur.fetchone()
        rasio = float(r["per_km"]) if r and r["per_km"] is not None else None
    if rasio is None:
        return {"tersedia": False, "keterangan": f"Rasio kendaraan/km kabupaten kode {kode_kab} belum tersedia."}
    rentang_nilai = mx - mn
    if rentang_nilai <= 0:
        nilai, kuadran = 25.0, 1
    else:
        posisi = (rasio - mn) / rentang_nilai
        if posisi <= 0.25:
            nilai, kuadran = 25.0, 1
        elif posisi <= 0.5:
            nilai, kuadran = 50.0, 2
        elif posisi <= 0.75:
            nilai, kuadran = 75.0, 3
        else:
            nilai, kuadran = 100.0, 4

    return {
        "tersedia": True,
        "nilai": nilai,
        "keterangan": (
            f"Kuadran {kuadran}/4 (kepemilikan kendaraan kab. {rasio:,.1f}/km, rentang provinsi "
            f"{mn:,.1f}-{mx:,.1f}/km) — formula alternatif kerangka CPIT 27.7.26, "
            "kuadran PER PROVINSI (dikonfirmasi user)."
        ),
    }


# Bobot internal C versi kerangka CPIT 27.7.26 (beda dari Tabel 4 PDF
# resmi -- C1 Jumlah Penduduk 35%, C2 dipecah 3 sub 11%+12%+12%=35%, C3
# Kepemilikan Kendaraan 30%; total 100% pd skala internal C, sama pola
# dgn A yang nilainya disimpan sudah "internal 0-100 sblm dikali bobot_
# maks parameter" -- lihat _compute_ijd_score kontribusi = nilai/100*
# bobot_maks). Dikonfirmasi user 28 Jul 2026 dari contoh kerja kerangka
# ("JUMLAH NILAI AKHIR: 38,10" utk C1=17,5 + IP=4,4 + Produksi=4,8 +
# LuasLahan=2,4 + Kendaraan=9 -- persis penjumlahan nilai kuadran x
# bobot internal masing2 sub).
_C_V2_BOBOT_INTERNAL = {
    "c1": 0.35, "c2_ip": 0.11, "c2_produksi": 0.12, "c2_luas_lahan": 0.12, "c3": 0.30,
}


def _ijd_score_kemanfaatan_v2(row: dict, rules: dict, ctx: dict = None) -> dict:
    """Parameter C (Kemanfaatan) GABUNGAN -- **RESMI sejak 29 Jul 2026**
    (`_IJD_SCORERS["C"]`, promosi atas permintaan eksplisit user, sesi
    yang sama dengan penulisan `docs/validation-report/perhitungan_
    detail_5_ruas_per_provinsi_ijd2026.md`). Dibuat 28 Jul 2026:
    menjumlahkan kelima sub `_v2` (C1 Jumlah Penduduk, C2 Indeks
    Penanaman/Produksi/Luas Lahan, C3 Kepemilikan Kendaraan) persis pola
    kerangka CPIT 27.7.26 sheet "Penilaian Teknokratis" -- tiap sub
    dikali bobot internalnya (lihat _C_V2_BOBOT_INTERNAL) lalu dijumlah,
    sama persis mekanisme contoh kerja user ("JUMLAH NILAI AKHIR: 38,10"
    = 17,5 + 4,4 + 4,8 + 2,4 + 9,0). Menggantikan `_ijd_score_kemanfaatan`
    lama (ambang tetap Tabel 4 PDF, 4 sub bukan 5 -- tidak ada Produksi/
    Luas Lahan sama sekali) -- fungsi lama TETAP ada di kode sbg
    referensi/riwayat, tidak lagi dipanggil `_IJD_SCORERS`.

    **PENTING -- sifat "kuadran relatif" C1 tetap ada meski sudah resmi**
    (lihat catatan stabilitas di `_ijd_score_kemanfaatan_c1_v2`): batas
    kuadran C1 dihitung ULANG dari min/max total-penduduk-dilalui SEMUA
    usulan per provinsi setiap kali dipanggil (tidak konstan) -- skor C
    satu usulan bisa berubah semata krn usulan LAIN di provinsi yang sama
    dapat data baru, BUKAN cuma krn datanya sendiri berubah. Ini beda
    fundamental dari A/B/D/E yang sudah dipromosikan sebelumnya (semua
    berbasis ambang tetap/flag, stabil lintas waktu). Diterima sadar oleh
    user saat promosi ini (bukan oversight) -- jangan "perbaiki" jadi
    ambang tetap tanpa diminta.

    Sub C2-Produksi & C2-Luas Lahan (sumber `bps_kabupaten_padi.
    produksi_ton` & `bps_kabupaten_indeks_penanaman.lahan_baku_sawah_ha`)
    dan pembacaan "kuadran nasional" (bukan per-provinsi) utk keduanya
    masih berstatus ASUMSI PEMBACAAN kerangka CPIT, belum dikonfirmasi
    ulang scr eksplisit oleh pemilik kaidah pada tanggal promosi ini --
    lihat catatan di masing2 fungsi sub (`_ijd_score_kemanfaatan_c2_
    produksi_v2`/`_c2_luas_lahan_v2`).

    Nilai akhir disimpan pada skala INTERNAL 0-100 milik parameter C
    (sama pola dgn A -- lihat _ijd_score_tematik), BUKAN sudah dikali
    bobot_maks C (25) -- itu tugas _compute_ijd_score (kontribusi =
    nilai/100*bobot_maks).

    `tersedia: False` HANYA kalau seluruh 5 sub gagal dihitung -- kalau
    sebagian tersedia, nilai dijumlah dari yang ada saja dan keterangan
    mencantumkan sub mana yang hilang."""
    hasil_sub = {
        "c1": _ijd_score_kemanfaatan_c1_v2(row, ctx),
        "c2_ip": _ijd_score_kemanfaatan_c2_ip_v2(row, ctx),
        "c2_produksi": _ijd_score_kemanfaatan_c2_produksi_v2(row, ctx),
        "c2_luas_lahan": _ijd_score_kemanfaatan_c2_luas_lahan_v2(row, ctx),
        "c3": _ijd_score_kemanfaatan_c3_kendaraan_v2(row, ctx),
    }
    label_sub = {
        "c1": "C1 Jumlah Penduduk", "c2_ip": "C2 Indeks Penanaman",
        "c2_produksi": "C2 Produksi", "c2_luas_lahan": "C2 Luas Lahan",
        "c3": "C3 Kepemilikan Kendaraan",
    }

    nilai_total = 0.0
    detail_tersedia, detail_hilang = [], []
    for kode, hasil in hasil_sub.items():
        bobot = _C_V2_BOBOT_INTERNAL[kode]
        if hasil["tersedia"]:
            kontribusi = hasil["nilai"] * bobot
            nilai_total += kontribusi
            detail_tersedia.append(f"{label_sub[kode]}: {hasil['nilai']:.0f} x {bobot*100:.0f}% = {kontribusi:.2f}")
        else:
            detail_hilang.append(label_sub[kode])

    if not detail_tersedia:
        return {"tersedia": False, "keterangan": "Semua 5 sub-parameter C (v2) tidak tersedia untuk usulan ini."}

    keterangan = "; ".join(detail_tersedia)
    if detail_hilang:
        keterangan += f"; TIDAK TERSEDIA: {', '.join(detail_hilang)}"
    keterangan += f" — total {nilai_total:.2f} (skala internal C 0-100, formula kerangka CPIT 27.7.26)."

    return {"tersedia": True, "nilai": round(nilai_total, 2), "keterangan": keterangan}


def _ijd_score_penuntasan(row: dict, rules: dict, ctx: dict = None) -> dict:
    """Parameter E kaidah 2026: lanjutan/penuntasan IJD TA 2025 vs usulan baru.
    Flag usulan_inpres.lanjutan_ijd_2025 diisi scripts/import_dpp_ijd_2025.py
    (pencocokan nama ruas + wilayah terhadap tabel dpp_ijd_2025); NULL berarti
    pencocokan belum pernah dijalankan."""
    rule = rules.get("E")
    if not rule:
        return {"tersedia": False, "keterangan": "Kaidah penuntasan belum diset di database."}
    # Flag resmi hasil verifikasi kompetensi (kolom Penuntasan IJD Sebelumnya,
    # terisi mulai tarikan 15 Juli) diprioritaskan di atas hasil pencocokan
    # nama ruas kita sendiri.
    if (row.get("penuntasan_ijd_kompetensi") or "").strip().upper() == "YA":
        sub = rule["subs"]["LANJUTAN"]
        return {
            "tersedia": True,
            "nilai": sub["nilai"],
            "keterangan": sub["label"] + " (flag resmi verifikasi kompetensi SITIA).",
        }
    flag = row.get("lanjutan_ijd_2025")
    if flag is None:
        return {
            "tersedia": False,
            "keterangan": "Pencocokan DPP IJD 2025 belum dijalankan (scripts/import_dpp_ijd_2025.py).",
        }
    sub = rule["subs"]["LANJUTAN" if flag else "BARU"]
    return {
        "tersedia": True,
        "nilai": sub["nilai"],
        "keterangan": sub["label"] + " (pencocokan nama ruas + wilayah terhadap DPP IJD TA 2025, bukan penetapan resmi).",
    }


_IJD_SCORERS = {
    # A dipromosikan ke _ijd_score_tematik_v2 29 Jul 2026 (konfirmasi
    # eksplisit user, pemilik kaidah: A1 TEMATIK SiTIA (40%) dan A2 TEMATIK
    # KONEKTIVITAS (30%) HANYA membaca tematik_kawasan_kompetensi -- dokumen
    # kebijakan resmi 27.7.26 KERANGKA PENGGUNAAN DATA UNTUK APLIKASI CPIT.xlsx
    # cuma bilang "Kesesuaian Tematik diambil dari SiTIA pada kolom AL", TANPA
    # menyebut fallback apapun ke Balai/Pemda. _ijd_score_tematik lama (dengan
    # fallback kompetensi->balai->pemda) TETAP ada di kode (referensi/riwayat),
    # tidak dihapus, cuma tidak lagi didaftarkan di sini -- pola sama dgn
    # promosi D ke _ijd_score_koridor_v2 di bawah.
    "A": _ijd_score_tematik_v2,
    # B dipromosikan ke _ijd_score_kemantapan_v2 29 Jul 2026 (konfirmasi
    # eksplisit user: penyebut "panjang ruas total" pada kerangka CPIT
    # 27.7.26 berarti panjang_ruas_km, bukan jumlah kolom kondisi).
    # _ijd_score_kemantapan lama TETAP ada di kode (referensi/riwayat),
    # tidak dihapus, cuma tidak lagi didaftarkan di sini.
    "B": _ijd_score_kemantapan_v2, "C": _ijd_score_kemanfaatan_v2,
    # D dipromosikan ke _ijd_score_koridor_v2 28 Jul 2026 (request eksplisit
    # user) -- nambah tingkat "koridor tidak langsung" (75, radius <50m dari
    # map_layers layer 'PETA KORIDOR') yang tidak ada di _ijd_score_koridor
    # lama. _ijd_score_koridor lama TETAP ada di kode (referensi/riwayat),
    # tidak dihapus, cuma tidak lagi didaftarkan di sini.
    "D": _ijd_score_koridor_v2, "E": _ijd_score_penuntasan, "F": _ijd_score_rc,
}


def _compute_ijd_score(row: dict, tahun: int = 2026, rules: dict = None, ctx: dict = None) -> dict:
    if rules is None:
        rules = _load_ijd_rules(tahun)

    komponen = []
    skor_tertimbang = 0.0
    bobot_tersedia = 0.0

    # Daftar parameter mengikuti kaidah tahun terpilih: gabungan kode yang
    # punya rules di DB dan yang masih pending — F ada di kaidah 2025 tapi
    # dihapus dari penilaian 2026, jadi tidak boleh muncul (bahkan sebagai
    # "belum tersedia") saat tahun=2026.
    for kode in sorted(set(rules) | set(IJD_PENDING_PARAMETERS)):
        if kode in rules and kode in _IJD_SCORERS:
            rule = rules.get(kode, {})
            hasil = _IJD_SCORERS[kode](row, rules, ctx)
            bobot_maks = rule.get("bobot_maks", 0)
            entry = {
                "kode": kode,
                "label": rule.get("label", kode),
                "bobot_maks": bobot_maks,
                "tersedia": hasil["tersedia"],
                "keterangan": hasil["keterangan"],
            }
            if hasil["tersedia"]:
                kontribusi = hasil["nilai"] / 100 * bobot_maks
                entry["nilai"] = hasil["nilai"]
                entry["kontribusi"] = round(kontribusi, 2)
                skor_tertimbang += kontribusi
                bobot_tersedia += bobot_maks
            komponen.append(entry)
        else:
            pending = IJD_PENDING_PARAMETERS.get(kode, {})
            bobot_maks = rules.get(kode, {}).get("bobot_maks") or \
                pending.get("bobot_maks_per_tahun", {}).get(tahun, 0)
            komponen.append({
                "kode": kode,
                "label": pending.get("parameter_label") or rules.get(kode, {}).get("label", kode),
                "bobot_maks": bobot_maks,
                "tersedia": False,
                "keterangan": pending.get("alasan", "Parameter belum diimplementasikan."),
            })

    skor_ternormalisasi = round(skor_tertimbang / bobot_tersedia * 100, 1) if bobot_tersedia else None

    return {
        "tahun_berlaku": tahun,
        "komponen": komponen,
        "skor_tertimbang": round(skor_tertimbang, 2),
        "bobot_tersedia": bobot_tersedia,
        "skor_ternormalisasi_100": skor_ternormalisasi,
        "catatan": (
            "Skor 'Prioritisasi Teknokratik' perkiraan berdasarkan Tabel 1 dokumen Penentuan Parameter "
            f"Penilaian IJD No. 11/2025 (kaidah tahun {tahun}). skor_tertimbang dihitung hanya dari parameter yang datanya "
            f"tersedia (total bobot tersedia: {bobot_tersedia:.0f} dari 100); skor_ternormalisasi_100 "
            "menyetarakannya ke skala 0-100 seolah hanya parameter tersedia yang dinilai. Bukan skor "
            "resmi Bina Marga/Bappenas."
        ),
    }


def _ijd_ranking_sort_key(npr_skor: dict) -> tuple:
    """Kunci sort bersama utk ranking lintas-usulan (No. urutan nasional &
    peringkat per provinsi di _ijd_score_bulk_rows). SEJAK 22 Jul 2026 (request
    eksplisit user) basis ranking DIGANTI dari skor teknokratis A-E ke skor NPR
    (Nilai Prioritas Ruas -- metodologi ALTERNATIF/eksperimental, BELUM policy
    resmi, lihat _compute_npr) -- BUKAN lagi skor_ternormalisasi_100 dari
    _compute_ijd_score. Usulan yang NPR-nya belum bisa dihitung (SI/SC sama
    sekali tak tersedia) ditaruh paling bawah; dalam grup yang punya NPR, nilai
    NPR tertinggi dulu (sama pola sort dgn _npr_bulk_rows). skor_ternormalisasi_100
    (teknokratis A-E) tetap disertakan apa adanya sbg kolom export terpisah,
    jadi basis ranking lama masih bisa dibaca user, cuma tidak lagi dipakai
    utk mengurutkan baris/peringkat provinsi."""
    npr = npr_skor["npr"]
    return (npr is None, -(npr or 0))


@app.get("/api/usulan-inpres/{usulan_id}/ijd-score")
def usulan_inpres_ijd_score(usulan_id: int, tahun: int = 2026):
    with db_cursor() as cur:
        cur.execute("SELECT * FROM usulan_inpres WHERE id = %s", (usulan_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Usulan tidak ditemukan")
    return _compute_ijd_score(row, tahun)


IJD_EXPORT_IDENTITAS_COLS = [
    ("Nama Pengusul", "nama_pengusul"), ("Provinsi", "provinsi"),
    ("Kabupaten/Kota", "kabupaten_kota"), ("Nama Kegiatan", "nama_kegiatan"),
    ("Kode Koridor", "kode_koridor"), ("Nama Koridor", "nama_koridor"),
    ("Panjang Koridor", "panjang_koridor_km"), ("Kode Ruas", "kode_ruas"),
    ("Nama Ruas", "nama_ruas"), ("Panjang Ruas (KM)", "panjang_ruas_km"),
    ("Status Ruas", "status_ruas"), ("No. Jembatan", "no_jembatan"),
    ("Nama Jembatan", "nama_jembatan"), ("Panjang Jembatan (M)", "panjang_jembatan_m"),
    ("Komponen (Kompetensi)", "komponen_kompetensi"),
    ("Panjang Penanganan (Kompetensi)", "panjang_penanganan_kompetensi"),
    ("Satuan", "satuan"), ("Alokasi Usulan (Kompetensi)", "alokasi_usulan_kompetensi"),
    ("Tematik Kawasan (Kompetensi)", "tematik_kawasan_kompetensi"),
    ("Keterangan", "keterangan"), ("Seleksi Sistem (dipake yang lulus)", "seleksi_sistem"),
    ("Verifikasi Kompetensi", "verifikasi_kompetensi"),
    ("Catatan Pembahasan Kompetensi", "catatan_pembahasan_kompetensi"),
    ("Lebar Jalan (M)", "lebar_jalan_m"),
    ("Kondisi Ruas Jalan Baik (KM)", "kondisi_baik_km"),
    ("Kondisi Ruas Jalan Sedang (KM)", "kondisi_sedang_km"),
    ("Kondisi Ruas Jalan Ringan (KM)", "kondisi_ringan_km"),
    ("Kondisi Ruas Jalan Berat (KM)", "kondisi_berat_km"),
    ("Kondisi Jembatan", "kondisi_jembatan"), ("Kapasitas Fiskal", "kapasitas_fiskal"),
]
# Header lengkap (multi-baris, dipakai xlsx -- ikuti persis wording template
# Bappenas) vs pendek (satu baris, dipakai preview JSON di UI -- tabel data-
# viewer generik tidak dirancang utk header berparagraf).
IJD_EXPORT_BAPPENAS_HEADERS = [
    "ASPEK PRIORITAS DAN NILAI STRATEGIS\n"
    "(Menilai sejauh mana usulan berada di lokasi yang menjadi prioritas nasional "
    "dan membutuhkan afirmasi khusus dari pemerintah pusat.)\n\n"
    "Data referensi penilaian adalah di sheet Kumpulan Data, Row Penilaian Lokpri.",
    "TOTAL CHECKLIST ASPEK A\n"
    "(Jumlah kriteria yang tercentang [v] pada kolom sebelumnya -- angka mentah, "
    "BEDA dari \"Poin\" yang ditampilkan di dalam kolom itu sendiri, yang dikelompokkan "
    "3 kelas 0/1/2 dgn ambang 0 / 1-2 / >=3 kriteria.)",
    "DAYA UNGKIT EKONOMI & KINERJA SEKTORAL\n"
    "(Menilai kontribusi ruas terhadap ketahanan pangan nasional, kelancaran logistik, "
    "dan stimulasi pertumbuhan ekonomi lokal).\n\n"
    "Data referensi penilaian adalah di sheet Kumpulan Data, Row Penilaian Ruas.",
    "DAYA UNGKIT EKONOMI & KINERJA SEKTORAL - NARASI AI\n"
    "(Pelengkap kolom sebelumnya, narasi naratif hasil AI. Kosong bila usulan belum pernah "
    "digenerate lewat tombol \"Proses Narasi AI\" (bulk per provinsi) di preview atau fitur "
    "\"Draf Penilaian Bappenas (AI)\" per-usulan.)",
    "RANGKING DALAM PROVINSI\n"
    "(Urutan prioritas ruas dalam masing-masing provinsi merupakan kesimpulan integratif "
    "dari 2 aspek yaitu nilai strategis dan dampak ekonomi dan sektoral)",
    "KESIMPULAN PENILAIAN BAPPENAS",
    "TOTAL",
]
IJD_EXPORT_BAPPENAS_HEADERS_SHORT = [
    "Aspek A: Prioritas & Nilai Strategis",
    "Total Checklist Aspek A",
    "Aspek B: Daya Ungkit Ekonomi & Sektoral",
    "Aspek B: Narasi AI",
    "Ranking Bappenas (per Provinsi)",
    "Kesimpulan Penilaian Bappenas",
    "Total (Bappenas)",
]
IJD_EXPORT_TEKNOKRATIS_KODE = ["A", "B", "C", "D", "E"]
IJD_EXPORT_TEKNOKRATIS_HEADERS = {
    "A": "TEMATIK & DATA DUKUNG (A)", "B": "KONDISI KEMANTAPAN EKSISTING RUAS (B)",
    "C": "KEMANFAATAN (C)", "D": "KORIDOR (D)", "E": "KEBERLANJUTAN KEGIATAN INPRES SEBELUMNYA (E)",
}
IJD_EXPORT_RANKING_LABEL = "PENILAIAN PRIORITASI USULAN PER PROVINSI"
# SEJAK 22 Jul 2026 (request eksplisit user) kolom ranking ini diurutkan
# turun berdasar SKOR NPR (Nilai Prioritas Ruas, eksperimental/belum policy
# resmi -- lihat IJD_EXPORT_NPR_LABEL & _ijd_ranking_sort_key), BUKAN lagi
# skor_ternormalisasi_100 teknokratis A-E spt sebelumnya. Skor teknokratis
# tetap dihitung & ditampilkan apa adanya lewat IJD_EXPORT_SKOR_TEKNOKRATIS_100_LABEL
# (kolom terpisah), cuma tidak lagi jadi basis urutan baris/peringkat provinsi.
# Sebelum perubahan ini, ranking dibasiskan skor_ternormalisasi_100 dgn
# prioritas kelompok "data lengkap (bobot_tersedia=100) dulu" per keputusan
# 21 Jul 2026 (lihat docs/verifikasi_ijd_ciparay_cikumpay.md) -- aturan
# kelompok itu TIDAK dipertahankan di basis NPR krn _compute_npr sendiri
# sudah menormalisasi SI/SC masing2 thd bobot parameter yang tersedia
# (pola sama "belum tersedia, bukan 0"), jadi kolom Kelengkapan Data di
# bawah tetap merujuk kelengkapan skor TEKNOKRATIS, bukan NPR.
IJD_EXPORT_KELENGKAPAN_LABEL = "Kelengkapan Data Skor Teknokratis"
# Skor Prioritas Nasional (_skor_prioritas_nasional -- 70% Teknokratis + 10%
# Kementerian PU + 10% Bappenas + 10% Kemenko Infra, dokumen 14072026 bagian
# C) BEDA dari IJD_EXPORT_RANKING_LABEL di atas (itu ranking teknokratis A-E
# SAJA per provinsi) -- kolom ini rangkuman skor+peringkat NASIONAL lintas
# provinsi memakai formula gabungan 4-komponen itu. Ditambahkan 21 Jul 2026.
IJD_EXPORT_PRIORITAS_NASIONAL_LABEL = "PENILAIAN PRIORITASI USULAN NASIONAL"
# Kolom angka murah-sortir terpisah dari IJD_EXPORT_PRIORITAS_NASIONAL_LABEL
# (yang isinya teks deskriptif skor+peringkat+formula) -- pola sama dgn
# IJD_EXPORT_RANKING_LABEL (angka polos, bukan teks) supaya user bisa
# sort/filter Excel langsung tanpa parse teks. Ditambahkan 21 Jul 2026.
IJD_EXPORT_RANKING_NASIONAL_LABEL = "RANKING NASIONAL"
# Skor teknokratis A-E ternormalisasi (skor_ternormalisasi_100 dari
# _compute_ijd_score) sbg kolom ANGKA tersendiri -- sebelumnya cuma tersirat
# lewat kontribusi tiap komponen A-E, tidak ada satu kolom totalnya. Ditambah
# 22 Jul 2026 supaya "basis ranking lama" tetap kebaca stlh ranking
# (IJD_EXPORT_RANKING_LABEL) dipindah ke basis NPR (lihat _ijd_ranking_sort_key).
IJD_EXPORT_SKOR_TEKNOKRATIS_100_LABEL = "Skor Teknokratis A-E (Ternormalisasi 0-100)"
# NPR (Nilai Prioritas Ruas, _compute_npr) digabung ke export ini per request
# eksplisit user 22 Jul 2026 -- metodologi ALTERNATIF/eksperimental, BELUM
# policy resmi (lihat docs/kajian_metodologi_skala_prioritas_ruas.md), TETAP
# dilabeli begitu di header supaya tidak disalahartikan sbg skor resmi
# Bina Marga/Bappenas. Rincian 27-kolom per-komponen SI/SC tetap HANYA di
# export NPR sendiri (/api/usulan-inpres/npr/export/xlsx) -- di sini cuma
# total NPR + kategori, sesuai permintaan ("masukkan skor NPR").
IJD_EXPORT_NPR_LABEL = "Skor NPR (Eksperimental, Belum Policy Resmi)"
IJD_EXPORT_NPR_KATEGORI_LABEL = "Kategori NPR (Eksperimental)"
# Kolom INFORMASI dari program_ijd_riwayat (Riwayat Program IJD R1, DPP final
# 2023-2026; scripts/import_program_ijd_riwayat.py), ditambah 3 Okt 2026.
# TIDAK memengaruhi skor/ranking apa pun -- Parameter E tetap dari
# penuntasan_ijd_kompetensi / lanjutan_ijd_2025 sampai pemilik kaidah
# memutuskan apakah riwayat 2023-2024 ikut dihitung (lihat _program_ijd_info).
IJD_EXPORT_PROGRAM_2026_LABEL = "Diprogramkan 2026 (Program IJD R1, info)"
IJD_EXPORT_RIWAYAT_PROGRAM_LABEL = "Riwayat Program IJD 2023-2025 (info, cocok nama ruas)"

# Ambang heuristik "tidak masuk akal" per kolom produksi kecamatan
# (bps_kecamatan_potensi_tematik) -- BUKAN batas resmi apa pun, cuma jauh di
# atas produksi realistis 1 kecamatan (lihat docs/verifikasi_npr_ciparay_cikumpay.md
# §3 "Temuan Data Quality": Sanggau perkebunan_produksi_ton sampai 30,5 juta
# ton/kecamatan, Lombok Utara peternakan_produksi_telur_kg sampai 2,2 miliar
# kg, Sumba Timur pertanian_produksi_ton sampai 200 juta ton -- smua salah
# parse skala/kolom PDF BPS di extract_dalam_angka.py, BELUM diperbaiki per
# 21 Jul 2026). Dipakai utk nandai per-baris di export skor IJD supaya user
# tahu usulan mana yang kecamatan/kabupatennya bersumber dari data produksi
# yang diduga rusak -- bukan cuma 3 kabupaten yang sudah dikonfirmasi di
# atas, krn re-validasi menemukan kasus baru tiap kali dicek ulang.
IJD_OUTLIER_PRODUKSI_AMBANG = {
    "pertanian_produksi_ton": ("Pertanian (Padi/Jagung)", 1_000_000),
    "perkebunan_produksi_ton": ("Perkebunan", 1_000_000),
    "peternakan_produksi_daging_kg": ("Peternakan (daging)", 10_000_000),
    "peternakan_produksi_telur_kg": ("Peternakan (telur)", 10_000_000),
    "perikanan_produksi_ton": ("Perikanan", 1_000_000),
}
IJD_EXPORT_OUTLIER_LABEL = "Temuan Data Quality — Outlier Produksi Kecamatan"


def _outlier_produksi_keterangan(produksi: dict) -> str:
    """Bandingkan tiap kolom produksi kecamatan (bps_kecamatan_potensi_tematik)
    thd IJD_OUTLIER_PRODUKSI_AMBANG. Return keterangan temuan kalau ada yang
    kelewat ambang, atau None kalau tidak ada indikasi (termasuk kalau
    kecamatan ini tidak punya baris data sama sekali)."""
    if not produksi:
        return None
    temuan = []
    for kolom, (label, ambang) in IJD_OUTLIER_PRODUKSI_AMBANG.items():
        nilai = produksi.get(kolom)
        if nilai is not None and nilai > ambang:
            temuan.append(f"{label}: {nilai:,.0f} (ambang wajar ~{ambang:,.0f})".replace(",", "."))
    if not temuan:
        return None
    return ("⚠ Produksi kecamatan tidak masuk akal, kemungkinan salah parse skala/kolom PDF BPS "
            "(extract_dalam_angka.py, belum diperbaiki) — " + "; ".join(temuan))

# Cache hasil komputasi bulk (kunci: provinsi+tahun) -- skoring ±3.000 usulan
# makan waktu beberapa detik (query batch + loop scorer), jadi TIDAK dihitung
# ulang tiap kali user membuka/navigasi halaman preview. Di-invalidasi manual
# di titik-titik yang mengubah datanya (draf AI Bappenas baru, import lokus
# Aspek A) -- restart server juga membersihkannya (sama pola dgn cache Maps
# overlay di _map_layer_geojson_cache).
#
# TTL kadaluarsa (ditambahkan 30 Jul 2026, permintaan eksplisit user): entri
# tersimpan sbg (result, timestamp_dibuat) -- dianggap basi otomatis setelah
# _IJD_BULK_CACHE_TTL_DETIK, terlepas dari invalidasi manual di atas. Ini
# menutup celah yang TIDAK BISA ditutup invalidasi manual: perubahan data
# lewat skrip CLI (scripts/*.py, jalan di proses TERPISAH dari server yang
# sedang berjalan) tidak pernah bisa memicu .clear() di proses app ini --
# tanpa TTL, hasil bulk akan basi permanen sampai server di-restart manual
# (skenario nyata yang ditemukan saat validasi skor IJD 29-30 Jul 2026: data
# bps_kabupaten_padi disinkronkan via psql langsung, bukan lewat endpoint
# import). 10 menit dipilih sbg jaring pengaman -- cukup pendek utk staff
# tidak perlu restart manual demi lihat data barunya, cukup panjang supaya
# navigasi berulang ke halaman preview/export dalam sesi kerja yang sama
# tetap kena cache (biaya bulk nasional masih puluhan detik, lihat docstring
# _ijd_score_bulk_rows).
#
# 3 Okt 2026: dipindah ke shared_cache.SharedCache -- hasil dibagi antar worker
# lewat disk (staging 2 worker dulu menghitung masing-masing), dan lewat TTL nilai
# lama tetap tersaji sambil dihitung ulang di background, jadi user tidak menunggu
# hitung ulang bulk nasional. .clear() tetap dipanggil di titik yang sama dan kini
# berlaku utk SEMUA worker (penanda generasi di disk); setelah clear, permintaan
# berikutnya menunggu hitungan baru (tidak menyajikan nilai lama).
_IJD_BULK_CACHE_TTL_DETIK = 600
_ijd_bulk_cache = SharedCache("ijd_bulk", _IJD_BULK_CACHE_TTL_DETIK)


def _normalisasi_provinsi_multi(provinsi) -> tuple:
    """str tunggal (kompatibilitas lama) / list / tuple nama provinsi ->
    tuple TERURUT tanpa string kosong (urutan disamakan supaya cache key
    _ijd_bulk_cache konsisten terlepas urutan pilihan user di UI). Tuple
    kosong = nasional (tanpa filter)."""
    if isinstance(provinsi, str):
        provinsi = [provinsi] if provinsi else []
    return tuple(sorted({p for p in provinsi if p}))


_PROGRAM_IJD_AWALAN = re.compile(
    r"^(PRESERVASI|PENINGKATAN|PEMBANGUNAN|PERBAIKAN|REHABILITASI|REKONSTRUKSI|PELEBARAN|"
    r"PEMELIHARAAN BERKALA|PENGGANTIAN)\b(\s+(JALAN|JL)\.?)?(\s+BARU)?(\s+(JALAN|JL|RUAS JALAN|RUAS)\.?)*\s*")


def _program_ijd_kunci(nama) -> str:
    """Kunci nama ruas utk mencocokkan nama kegiatan Program IJD ("Preservasi Jalan
    X - Y (Segmen 2)") dgn nama ruas usulan ("X - Y"): buang kata kerja penanganan
    di depan, isi kurung, dan ekor segmen/STA/tahap; sisakan huruf+angka."""
    s = _PROGRAM_IJD_AWALAN.sub("", str(nama or "").upper().strip())
    s = re.sub(r"\(.*?\)", "", s)
    s = re.split(r"\bSEGMEN\b|\bSTA\b|\bTAHAP\b", s)[0]
    return re.sub(r"[^A-Z0-9]", "", s)


def _program_ijd_info(rows) -> dict:
    """id usulan -> (teks kolom Diprogramkan 2026, teks kolom Riwayat 2023-2025).
    2026: tautan usulan_inpres_id hasil importer (alokasi Kompetensi persis &
    tunggal). 2023-2025: kunci nama ruas/kegiatan di kab/kota yang sama (kegiatan
    Program milik provinsi -> provinsi yang sama). Pencocokan nama persis setelah
    dinormalisasi -- ruas yg namanya ditulis lain bisa terlewat (tidak dikarang)."""
    def _rp(v):
        return f"Rp {v / 1e9:,.2f} M".replace(",", "X").replace(".", ",").replace("X", ".")

    with db_cursor() as cur:
        cur.execute("SELECT to_regclass('public.program_ijd_riwayat') AS t")
        if cur.fetchone()["t"] is None:
            kosong = "Data Program IJD belum diimpor (scripts/import_program_ijd_riwayat.py)"
            return {r["id"]: (kosong, kosong) for r in rows}
        cur.execute("SELECT tahun, kode_provinsi, kode_kabupaten, nama_kegiatan, kategori, "
                    "panjang_jalan_km, alokasi_rp, usulan_inpres_id FROM program_ijd_riwayat")
        program = cur.fetchall()

    per_usulan_2026, per_kab, per_prov = {}, {}, {}
    for p in program:
        if p["tahun"] == 2026:
            if p["usulan_inpres_id"]:
                per_usulan_2026.setdefault(p["usulan_inpres_id"], []).append(p)
            continue
        k = _program_ijd_kunci(p["nama_kegiatan"])
        if len(k) < 6:  # nama terlalu pendek -> rawan salah cocok
            continue
        if p["kode_kabupaten"]:
            per_kab.setdefault((p["kode_kabupaten"], k), []).append(p)
        else:
            per_prov.setdefault((p["kode_provinsi"], k), []).append(p)

    out = {}
    for r in rows:
        p26 = per_usulan_2026.get(r["id"])
        if p26:
            p = p26[0]
            teks26 = (f"Ya — {_rp(float(p['alokasi_rp'] or 0))}"
                      + (f" · {float(p['panjang_jalan_km']):.2f} km".replace(".", ",") if p["panjang_jalan_km"] else "")
                      + f" · {(p['kategori'] or '').capitalize()}")
        else:
            teks26 = "Tidak tercatat"
        kunci = {_program_ijd_kunci(r.get("nama_ruas")), _program_ijd_kunci(r.get("nama_kegiatan"))} - {""}
        cocok = {id(p): p for k in kunci
                 for p in per_kab.get((r.get("kode_kabupaten"), k), []) + per_prov.get((r.get("kode_provinsi"), k), [])}
        if cocok:
            ps = sorted(cocok.values(), key=lambda p: p["tahun"])
            tahun = ", ".join(str(t) for t in sorted({p["tahun"] for p in ps}))
            teks_riw = (f"{tahun} — {len(ps)} kegiatan, total {_rp(sum(float(p['alokasi_rp'] or 0) for p in ps))}"
                        f" ({ps[-1]['nama_kegiatan']})")
        else:
            teks_riw = "Tidak tercatat"
        out[r["id"]] = (teks26, teks_riw)
    return out


def _ijd_score_bulk_rows(provinsi, tahun: int):
    """Hasil _ijd_score_bulk_rows_hitung lewat _ijd_bulk_cache (dibagi antar
    worker, basi-sambil-diperbarui) -- semua pemanggil memakai fungsi ini."""
    provinsi = _normalisasi_provinsi_multi(provinsi)
    return _ijd_bulk_cache.get((provinsi, tahun), lambda: _ijd_score_bulk_rows_hitung(provinsi, tahun))


def _ijd_score_bulk_rows_hitung(provinsi: tuple, tahun: int):
    """Skoring IJD massal (opsional difilter per provinsi, BISA lebih dari
    satu -- provinsi: tuple/list nama provinsi, tuple/list kosong = nasional,
    lihat _normalisasi_provinsi_multi): identitas usulan + penilaian
    Bappenas (Aspek A/B rule-based) + penilaian Teknokratis (A-E) + ranking,
    satu baris per usulan. Dipakai bareng oleh endpoint preview JSON (paged)
    dan export xlsx supaya logikanya cuma ditulis sekali.

    _ijd_score_tematik (A3) dan _ijd_score_kemanfaatan (C) biasanya query DB
    per-usulan — untuk cakupan nasional (±3.000 usulan) itu berarti ribuan
    koneksi kecil. Di sini semua lookup dibatch di muka (kepadatan per
    kecamatan, kawasan tematik per kabupaten, fallback kode kabupaten dari
    wilayah_mapping) lalu dioper lewat `ctx` supaya scorer tidak query per baris.

    Return (header_row_full, header_row_short, data_rows) — data_rows berupa
    list of list, urutan kolom SAMA dgn header_row_*. provinsi sudah
    dinormalisasi (_normalisasi_provinsi_multi) oleh _ijd_score_bulk_rows.
    """
    with db_cursor() as cur:
        if provinsi:
            cur.execute("SELECT * FROM usulan_inpres WHERE provinsi = ANY(%s)", (list(provinsi),))
        else:
            cur.execute("SELECT * FROM usulan_inpres")
        rows = cur.fetchall()
    if not rows:
        raise HTTPException(404, "Tidak ada usulan yang cocok filter provinsi tsb.")

    rules = _load_ijd_rules(tahun)

    with db_cursor() as cur:
        cur.execute("SELECT provinsi_sitia, kabupaten_kota_sitia, kode_kabupaten FROM wilayah_mapping")
        kab_by_wilayah = {(r["provinsi_sitia"], r["kabupaten_kota_sitia"]): r["kode_kabupaten"]
                           for r in cur.fetchall()}

    kode_kab_set = set()
    for r in rows:
        if r.get("kode_kecamatan"):
            kode_kab_set.add(r["kode_kecamatan"] // 1000)
        else:
            kab = kab_by_wilayah.get((r.get("provinsi"), r.get("kabupaten_kota")))
            if kab:
                kode_kab_set.add(kab)
    # String version -- sejumlah tabel bps_kabupaten_*/bps_kecamatan_demografi
    # menyimpan kode_kab sbg CHAR(4) (lihat scripts/schema_bps_kemanfaatan.sql
    # dkk.), BEDA dari kode_kabupaten INT di tabel lain (kawasan_tematik,
    # bappenas_lokus_a, dst.) -- MySQL membiarkan int vs varchar dibandingkan
    # diam-diam, PostgreSQL tidak (butuh tipe persis sama utk operator "=").
    kode_kab_str = [str(k) for k in kode_kab_set]
    kawasan_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten, kode_kecamatan, kategori FROM kawasan_tematik "
                "WHERE kode_kabupaten = ANY(%s)", (list(kode_kab_set),),
            )
            for r in cur.fetchall():
                kawasan_by_kab.setdefault(r["kode_kabupaten"], []).append(r)

    kode_kec_set = {r["kode_kecamatan"] for r in rows if r.get("kode_kecamatan")}
    kepadatan_by_kec = {}
    if kode_kec_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kecamatan, kecamatan, kepadatan_per_km2, jumlah_penduduk, "
                "kendaraan_total, potensi_pertanian, potensi_perkebunan, potensi_peternakan, "
                "potensi_perikanan FROM kecamatan_data_turunan WHERE kode_kecamatan = ANY(%s) ORDER BY tahun DESC",
                (list(kode_kec_set),),
            )
            for r in cur.fetchall():
                kepadatan_by_kec.setdefault(r["kode_kecamatan"], r)  # tahun terbaru menang (ORDER BY di atas)

    # Angka produksi riil (bukan sekadar flag ada/tidak) utk narasi Aspek B --
    # sumbernya bps_kecamatan_potensi_tematik (kolom *_produksi_*), BEDA dari
    # kepadatan_by_kec di atas (yang cuma simpan boolean potensi_* dari
    # kecamatan_data_turunan). Lihat _bappenas_aspek_b_ekonomi.
    potensi_produksi_by_kec = {}
    if kode_kec_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kecamatan, pertanian_produksi_ton, perkebunan_produksi_ton, "
                "peternakan_produksi_daging_kg, peternakan_produksi_telur_kg, perikanan_produksi_ton "
                "FROM bps_kecamatan_potensi_tematik WHERE kode_kecamatan = ANY(%s) ORDER BY tahun DESC",
                (list(kode_kec_set),),
            )
            for r in cur.fetchall():
                potensi_produksi_by_kec.setdefault(r["kode_kecamatan"], r)  # tahun terbaru menang

    # Batch utk Aspek A/B Bappenas (rule-based, lihat _bappenas_aspek_a_lokus/
    # _bappenas_aspek_b_ekonomi) — sama alasan: hindari query per baris.
    bappenas_lokus_by_kab, bappenas_lokus_by_prov = {}, {}
    kode_prov_set = {k // 100 for k in kode_kab_set}
    if kode_kab_set or kode_prov_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kriteria, level, kode_provinsi, kode_kabupaten, kode_kecamatan "
                "FROM bappenas_lokus_a WHERE kode_kabupaten = ANY(%s) OR kode_provinsi = ANY(%s)",
                (list(kode_kab_set) or [0], list(kode_prov_set) or [0]),
            )
            for r in cur.fetchall():
                if r["level"] == "PROVINSI" and r["kode_provinsi"]:
                    bappenas_lokus_by_prov.setdefault(r["kode_provinsi"], []).append(r["kriteria"])
                elif r["kode_kabupaten"]:
                    bappenas_lokus_by_kab.setdefault(r["kode_kabupaten"], []).append(r)
    kemantapan_kab_set = set()
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT DISTINCT kode_wilayah FROM kemantapan_ijd_2026 WHERE kode_wilayah = ANY(%s) "
                "AND jenis_adm IN ('Kab.','Kota')",
                (list(kode_kab_set),),
            )
            kemantapan_kab_set = {r["kode_wilayah"] for r in cur.fetchall()}

    # Produktivitas padi kabupaten (C.A2, proksi "Produktivitas Ton/Ha" Tabel 4
    # — hanya komoditas padi & level kabupaten, lihat _ijd_score_kemanfaatan).
    produktivitas_padi_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kab, nama_kab, produktivitas_ku_ha FROM bps_kabupaten_padi "
                "WHERE kode_kab = ANY(%s) ORDER BY tahun DESC",
                (kode_kab_str,),
            )
            for r in cur.fetchall():
                produktivitas_padi_by_kab.setdefault(int(r["kode_kab"]), r)  # tahun terbaru menang

    # Kepadatan kabupaten (C.A1 fallback PROKSI saat kode_kecamatan NULL —
    # rata-rata tertimbang penduduk/luas seluruh kecamatan kabupaten, BUKAN
    # kepadatan kecamatan usulan sebenarnya; lihat _ijd_score_kemanfaatan).
    kepadatan_kab_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kab, SUM(jumlah_penduduk) AS total_penduduk, "
                "SUM(luas_km2_derived) AS total_luas FROM bps_kecamatan_demografi "
                "WHERE kode_kab = ANY(%s) AND jumlah_penduduk IS NOT NULL "
                "AND luas_km2_derived IS NOT NULL AND luas_km2_derived > 0 "
                "GROUP BY kode_kab",
                (kode_kab_str,),
            )
            for r in cur.fetchall():
                if r["total_luas"]:
                    kepadatan_kab_by_kab[int(r["kode_kab"])] = float(r["total_penduduk"]) / float(r["total_luas"])

    # Kepemilikan kendaraan per km jalan kabupaten (C.A3, substitusi LHR —
    # lihat _ijd_score_kemanfaatan).
    kendaraan_per_km_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT k.kode_kab, k.jumlah / j.panjang_total_km AS per_km FROM bps_kabupaten_kendaraan k "
                "JOIN bps_kabupaten_jalan j ON j.kode_kab = k.kode_kab "
                "WHERE k.kode_kab = ANY(%s) AND j.panjang_total_km > 0 AND k.jumlah IS NOT NULL "
                "ORDER BY k.tahun DESC",
                (kode_kab_str,),
            )
            for r in cur.fetchall():
                kendaraan_per_km_by_kab.setdefault(int(r["kode_kab"]), float(r["per_km"]))  # tahun terbaru menang

    # Indeks Penanaman kabupaten (C.A2 IP, lihat _ijd_score_kemanfaatan).
    indeks_penanaman_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kab, indeks_penanaman_pct FROM bps_kabupaten_indeks_penanaman "
                "WHERE kode_kab = ANY(%s) AND indeks_penanaman_pct IS NOT NULL ORDER BY tahun DESC",
                (kode_kab_str,),
            )
            for r in cur.fetchall():
                indeks_penanaman_by_kab.setdefault(int(r["kode_kab"]), float(r["indeks_penanaman_pct"]))  # tahun terbaru menang

    # Luas Lahan Baku Sawah (LBS) 2024 kabupaten -- tabel SAMA dgn
    # indeks_penanaman_by_kab di atas (bps_kabupaten_indeks_penanaman), kolom
    # beda; dipakai checklist Aspek B "LBS" (_bappenas_aspek_b_ekonomi).
    lbs_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kab, lahan_baku_sawah_ha FROM bps_kabupaten_indeks_penanaman "
                "WHERE kode_kab = ANY(%s) AND lahan_baku_sawah_ha IS NOT NULL AND lahan_baku_sawah_ha > 0 "
                "ORDER BY tahun DESC",
                (kode_kab_str,),
            )
            for r in cur.fetchall():
                lbs_by_kab.setdefault(int(r["kode_kab"]), float(r["lahan_baku_sawah_ha"]))

    # C (v2, promosi resmi 29 Jul 2026) — Produksi padi & Luas Baku Sawah
    # per-kabupaten dibatch di sini (bukan query per-usulan) supaya bulk
    # export tidak N+1 -- sama alasan dgn kepadatan_kab_by_kab/kendaraan_
    # per_km_by_kab di atas. Query PERSIS sama dgn live-query fallback di
    # _ijd_score_kemanfaatan_c2_produksi_v2/_c2_luas_lahan_v2 (termasuk
    # TANPA filter "> 0" pada luas -- beda dari lbs_by_kab di atas yang
    # sengaja exclude 0 ha utk checklist Aspek B, di sini 0 ha valid krn
    # rentang kuadran nasional dimulai dari 0).
    # TIDAK difilter "produksi_ton IS NOT NULL" di WHERE -- harus match persis
    # semantik live-query fallback (_c2_kuadran_produksi_ctx/_ijd_score_kemanfaatan_
    # c2_produksi_v2): DISTINCT ON mengambil baris TAHUN TERBARU per kabupaten,
    # baru dicek NULL sesudahnya. Kabupaten dengan baris tahun terbaru yg
    # produksi_ton-nya NULL (mis. baris 2025 kosong menaungi baris 2024 berisi)
    # harus tetap "tidak tersedia", bukan diam2 jatuh ke tahun lama yg berisi --
    # filter NULL di WHERE (versi awal fungsi ini) salah memilih baris tahun lama
    # kalau baris tahun terbaru NULL, ditemukan lewat validasi export vs laporan
    # (ID 241390/241720, kab. Supiori) 29 Jul 2026.
    c2_produksi_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (kode_kab) kode_kab, produksi_ton FROM bps_kabupaten_padi "
                "WHERE kode_kab = ANY(%s) "
                "ORDER BY kode_kab, tahun DESC",
                (kode_kab_str,),
            )
            for r in cur.fetchall():
                if r["produksi_ton"] is not None:
                    c2_produksi_by_kab[int(r["kode_kab"])] = float(r["produksi_ton"])

    c2_luas_lahan_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kab, lahan_baku_sawah_ha FROM bps_kabupaten_indeks_penanaman "
                "WHERE kode_kab = ANY(%s) AND tahun = 2024 AND lahan_baku_sawah_ha IS NOT NULL",
                (kode_kab_str,),
            )
            for r in cur.fetchall():
                c2_luas_lahan_by_kab[int(r["kode_kab"])] = float(r["lahan_baku_sawah_ha"])

    # Indeks Penanaman kabupaten — sumber PRIMER (raster resmi Dit. SDA,
    # lihat _A2IP_RASTER_BUCKET_TO_SUB); indeks_penanaman_by_kab di atas
    # (Kertas Kerja.xlsx) jadi fallback SEKUNDER kalau kabupaten tak tercakup.
    ip_raster_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kab, bucket_ip FROM bps_kabupaten_indeks_penanaman_raster "
                "WHERE kode_kab = ANY(%s) ORDER BY tahun DESC",
                (kode_kab_str,),
            )
            for r in cur.fetchall():
                ip_raster_by_kab.setdefault(int(r["kode_kab"]), r["bucket_ip"])

    # D Koridor (_ijd_score_koridor_v2) match "langsung": 1 query utk seluruh
    # kaset no_koridor Bappenas, dipakai ulang tiap baris lewat ctx (hook ini
    # sudah lama ada di fungsi tapi baru diisi 28 Jul 2026). Tingkat "tidak
    # langsung" (radius <50m) TIDAK dibatch di sini lagi -- sempat begitu
    # (280 detik -> ~55 detik via ST_DWithin planar batch), tapi 28 Jul 2026
    # (sesi yang sama) dipindah jadi PRECOMPUTED: usulan_inpres.koridor_
    # radius_50m diisi sekali oleh scripts/spatial_join_koridor_radius.py,
    # _ijd_score_koridor_v2 tinggal baca kolom itu (O(1), sudah ada di `row`
    # dari SELECT * di atas) -- tidak perlu ctx/query spasial apapun lagi di
    # sini, biaya query hilang total dari jalur ini.
    with db_cursor() as cur:
        cur.execute("SELECT DISTINCT no_koridor FROM bappenas_koridor")
        bappenas_koridor_no_koridor_set = {r["no_koridor"] for r in cur.fetchall()}

    # C (v2, resmi 29 Jul 2026) — rentang kuadran & dict nasional dibatch SATU
    # kali per request bulk (bukan per-usulan): _c1_kuadran_penduduk_ctx()/
    # _c2_ip_by_kab_ctx()/_c2_kuadran_produksi_ctx()/_c2_kuadran_luas_lahan_ctx()/
    # _c3_kuadran_kendaraan_ctx() semuanya query NASIONAL (tidak difilter
    # kode_kab_set batch ini) krn kuadran equal-interval harus dibanding thd
    # seluruh Indonesia (C1/C3 per-provinsi, C2-IP/Produksi/LuasLahan nasional),
    # bukan cuma provinsi yang sedang di-export. c2_ip_by_kab TIDAK boleh dituker
    # dgn indeks_penanaman_by_kab di atas (itu sudah difilter kode_kab_set --
    # dipakai official C2-IP yang cuma butuh nilai kabupaten usulan sendiri,
    # sedangkan v2 butuh MAX nasional buat rasio, jadi harus dict lengkap).
    c1_total_penduduk_dilalui = _c1_total_penduduk_dilalui_per_usulan()
    c1_kuadran_by_provinsi: dict = {}
    for _total, _prov in c1_total_penduduk_dilalui.values():
        c1_kuadran_by_provinsi.setdefault(_prov, []).append(_total)
    c1_kuadran_by_provinsi = {p: (min(v), max(v)) for p, v in c1_kuadran_by_provinsi.items()}

    # kepadatan_by_kec juga menyimpan kolom potensi_* (satu query, satu tabel
    # sumber) — dipakai ulang sebagai ctx["potensi_by_kec"] utk A3.
    ctx = {"kab_by_wilayah": kab_by_wilayah, "kawasan_by_kab": kawasan_by_kab,
           "bappenas_koridor_no_koridor_set": bappenas_koridor_no_koridor_set,
           "kepadatan_by_kec": kepadatan_by_kec, "potensi_by_kec": kepadatan_by_kec,
           "potensi_produksi_by_kec": potensi_produksi_by_kec,
           "bappenas_lokus_by_kab": bappenas_lokus_by_kab, "bappenas_lokus_by_prov": bappenas_lokus_by_prov,
           "kemantapan_kab_set": kemantapan_kab_set,
           "produktivitas_padi_by_kab": produktivitas_padi_by_kab,
           "kepadatan_kab_by_kab": kepadatan_kab_by_kab,
           "ip_raster_by_kab": ip_raster_by_kab,
           "kendaraan_per_km_by_kab": kendaraan_per_km_by_kab,
           "indeks_penanaman_by_kab": indeks_penanaman_by_kab, "lbs_by_kab": lbs_by_kab,
           "c1_total_penduduk_dilalui": c1_total_penduduk_dilalui,
           "c1_kuadran_by_provinsi": c1_kuadran_by_provinsi,
           "c2_ip_by_kab": _c2_ip_by_kab_ctx(),
           "produksi_kuadran_nasional": _c2_kuadran_produksi_ctx(),
           "c2_produksi_by_kab": c2_produksi_by_kab,
           "luas_lahan_kuadran_nasional": _c2_kuadran_luas_lahan_ctx(),
           "c2_luas_lahan_by_kab": c2_luas_lahan_by_kab,
           "c3_kuadran_by_provinsi": _c3_kuadran_kendaraan_ctx()}
    # NPR (Nilai Prioritas Ruas) per usulan -- dibatch sama pola dgn ctx
    # teknokratis di atas (lihat _npr_bulk_ctx), dipakai SEJAK 22 Jul 2026
    # (request eksplisit user) sbg basis ranking export ini (gantikan
    # skor_ternormalisasi_100 teknokratis, lihat _ijd_ranking_sort_key) dan
    # jadi kolom export tersendiri (Skor NPR/Kategori NPR). Key
    # "jaringan_jalan_by_kab"/"simpul_by_kab"/"spasial_terhubung_by_usulan"
    # dari ctx ini di-reuse (bukan query ulang) oleh checklist Aspek B
    # JARINGAN_JALAN/SIMPUL_TRANSPORTASI (_bappenas_aspek_b_ekonomi),
    # ditambah 23 Jul 2026 -- lihat merge ke `ctx` di bawah.
    npr_ctx = _npr_bulk_ctx(rows)
    npr_by_id = {row["id"]: _compute_npr(row, npr_ctx) for row in rows}
    ctx["jaringan_jalan_by_kab"] = npr_ctx["jaringan_jalan_by_kab"]
    ctx["simpul_by_kab"] = npr_ctx["simpul_by_kab"]
    ctx["spasial_terhubung_by_usulan"] = npr_ctx["spasial_terhubung_by_usulan"]

    hasil = [(row, _compute_ijd_score(row, tahun, rules, ctx)) for row in rows]
    hasil.sort(key=lambda x: _ijd_ranking_sort_key(npr_by_id[x[0]["id"]]))

    # Peringkat per provinsi (kolom 43 template) dihitung terpisah dari urutan
    # baris utama (yang dalam cakupan filter, bisa nasional) supaya tetap
    # benar walau ekspor mencakup >1 provinsi sekaligus.
    by_provinsi: dict = {}
    for row, skor in hasil:
        by_provinsi.setdefault(row.get("provinsi"), []).append((row, skor))
    rank_in_provinsi = {}
    for items in by_provinsi.values():
        items_sorted = sorted(items, key=lambda x: _ijd_ranking_sort_key(npr_by_id[x[0]["id"]]))
        for i, (row, _) in enumerate(items_sorted, start=1):
            rank_in_provinsi[row["id"]] = i

    # Aspek A/B Bappenas (rule-based, lihat _bappenas_aspek_a_lokus/
    # _bappenas_aspek_b_ekonomi) — dihitung skr karena ctx sudah dibatch di
    # atas, jadi murah (tanpa query per baris). "Kesimpulan" TETAP kosong
    # kecuali usulan itu sudah pernah digenerate satu-per-satu lewat
    # POST /api/usulan-inpres/{id}/penilaian-bappenas (AI, di-cache) — bulk
    # export tidak memanggil LLM ribuan kali.
    usulan_ids = [row["id"] for row in rows]
    kesimpulan_cache = {}
    aspek_b_narasi_ai_cache = {}
    if usulan_ids:
        with db_cursor() as cur:
            cur.execute(
                "SELECT usulan_id, kesimpulan, aspek_b_narasi_ai FROM penilaian_bappenas_ai "
                "WHERE usulan_id = ANY(%s)",
                (list(usulan_ids),),
            )
            for r in cur.fetchall():
                kesimpulan_cache[r["usulan_id"]] = r["kesimpulan"]
                aspek_b_narasi_ai_cache[r["usulan_id"]] = r["aspek_b_narasi_ai"]

    bappenas_hasil = {}
    for row in rows:
        aspek_a = _bappenas_aspek_a_lokus(row, ctx)
        aspek_b = _bappenas_aspek_b_ekonomi(row, ctx)
        poin_a = _bappenas_poin_from_total(aspek_a["total_kriteria"])
        poin_b = _bappenas_poin_b_from_total(aspek_b["total_indikator"])
        bappenas_hasil[row["id"]] = {"aspek_a": aspek_a, "aspek_b": aspek_b,
                                      "poin_a": poin_a, "poin_b": poin_b, "total": poin_a + poin_b}

    # Peringkat Bappenas per provinsi (kolom "RANGKING DALAM PROVINSI
    # (Bappenas)") — total poin A+B, terpisah dari peringkat teknokratis.
    rank_bappenas_in_provinsi = {}
    for items in by_provinsi.values():
        items_sorted = sorted(items, key=lambda x: -bappenas_hasil[x[0]["id"]]["total"])
        for i, (row, _) in enumerate(items_sorted, start=1):
            rank_bappenas_in_provinsi[row["id"]] = i

    # Skor & peringkat PRIORITAS NASIONAL (_skor_prioritas_nasional, 70%
    # teknokratis + 10% PU + 10% Bappenas + 10% Kemenko Infra) — BEDA dari
    # rank_in_provinsi di atas (itu ranking teknokratis A-E SAJA, per
    # provinsi). Peringkat dihitung thd SEMUA usulan nasional yang sudah
    # py urutan_prioritas_kompetensi (basis komponen 70%), TERLEPAS dari
    # filter provinsi export ini, sama semantik dgn endpoint tunggal
    # /api/usulan-inpres/{id}/skor-prioritas-nasional — dibatch sekali di
    # sini (bukan query per baris) krn dipanggil utk ekspor massal.
    with db_cursor() as cur:
        cur.execute(f"SELECT {_SPN_FIELDS} FROM usulan_inpres WHERE prioritas_kompetensi IS NOT NULL")
        spn_semua_rows = cur.fetchall()
    spn_by_id = {r["id"]: _skor_prioritas_nasional(r) for r in spn_semua_rows}
    spn_sorted_scores = sorted((s["skor_total"] for s in spn_by_id.values() if s["skor_total"] is not None),
                                reverse=True)
    # peringkat = posisi kemunculan PERTAMA nilai itu di daftar terurut —
    # usulan dgn skor sama dapat peringkat yang sama, persis semantik
    # `semua.index(skor) + 1` di endpoint tunggal, tapi dihitung sekali
    # (bukan O(n) per baris) supaya tetap murah utk ekspor ribuan usulan.
    spn_rank_by_score: dict = {}
    for i, sk in enumerate(spn_sorted_scores, start=1):
        spn_rank_by_score.setdefault(sk, i)
    spn_jumlah_ternilai = len(spn_sorted_scores)
    program_info = _program_ijd_info(rows)  # 2 kolom informasi, tidak masuk skor

    # Struktur & label kolom mengikuti sheet "Output Penilaian" di
    # docs/docs/2_Analisis Prioritas untuk Bappenas dan Teknokratis
    # 15.7.2026.xlsx (template kosong dari Bappenas) — kolom 1-32 identitas/
    # administratif dari usulan_inpres, 33-38 penilaian Bappenas (Aspek A/B
    # rule-based + narasi AI Aspek B + ranking + total; kesimpulan cuma
    # terisi kalau sudah pernah digenerate AI per-usulan), 39-44 penilaian
    # Teknokratis (A-E dari _compute_ijd_score + peringkat per provinsi).
    header_row = (["No.", "ID"] + [label for label, _ in IJD_EXPORT_IDENTITAS_COLS]
                  + IJD_EXPORT_BAPPENAS_HEADERS
                  + [IJD_EXPORT_TEKNOKRATIS_HEADERS[k] for k in IJD_EXPORT_TEKNOKRATIS_KODE]
                  + [IJD_EXPORT_RANKING_LABEL, IJD_EXPORT_KELENGKAPAN_LABEL, IJD_EXPORT_OUTLIER_LABEL,
                     IJD_EXPORT_PRIORITAS_NASIONAL_LABEL, IJD_EXPORT_RANKING_NASIONAL_LABEL,
                     IJD_EXPORT_SKOR_TEKNOKRATIS_100_LABEL, IJD_EXPORT_NPR_LABEL, IJD_EXPORT_NPR_KATEGORI_LABEL,
                     IJD_EXPORT_PROGRAM_2026_LABEL, IJD_EXPORT_RIWAYAT_PROGRAM_LABEL])
    header_row_short = (["No.", "ID"] + [label for label, _ in IJD_EXPORT_IDENTITAS_COLS]
                         + IJD_EXPORT_BAPPENAS_HEADERS_SHORT
                         + [IJD_EXPORT_TEKNOKRATIS_HEADERS[k] for k in IJD_EXPORT_TEKNOKRATIS_KODE]
                         + [IJD_EXPORT_RANKING_LABEL, IJD_EXPORT_KELENGKAPAN_LABEL, IJD_EXPORT_OUTLIER_LABEL,
                            IJD_EXPORT_PRIORITAS_NASIONAL_LABEL, IJD_EXPORT_RANKING_NASIONAL_LABEL,
                            IJD_EXPORT_SKOR_TEKNOKRATIS_100_LABEL, IJD_EXPORT_NPR_LABEL, IJD_EXPORT_NPR_KATEGORI_LABEL,
                     IJD_EXPORT_PROGRAM_2026_LABEL, IJD_EXPORT_RIWAYAT_PROGRAM_LABEL])

    data_rows = []
    for i, (row, skor) in enumerate(hasil, start=1):
        komponen_by_kode = {k["kode"]: k for k in skor["komponen"]}
        bh = bappenas_hasil[row["id"]]
        data_row = [i, row["id"]] + [row.get(field) for _, field in IJD_EXPORT_IDENTITAS_COLS]
        data_row += [
            # Kolom "ASPEK PRIORITAS.../DAYA UNGKIT..." -- HANYA baris yang
            # TERCENTANG ([v]), baris [ ] (tidak cocok) DIBUANG -- request
            # eksplisit user 21 Jul 2026, supaya kolom export ringkas &
            # gampang di-scan, bukan daftar 11-14 kriteria penuh per sel.
            # Angka "[Poin N]" DALAM SEL ini = jumlah checklist mentah
            # (total_kriteria, PERSIS sama dgn kolom "Total Checklist Aspek
            # A" di sebelahnya) -- BUKAN skala 0/1/2 (bh['poin_a']) yang
            # dipakai kolom terpisah "Total (Bappenas)"/"Ranking Bappenas
            # per Provinsi" di bawah; user 21 Jul 2026 menandai angka di
            # dalam sel checklist ini seharusnya cocok jumlah tercentang,
            # bukan skala poin itu -- skala 0/1/2 TETAP dipakai apa adanya
            # utk ranking/total (tidak diubah, beda tujuan/kolom).
            f"[Poin {bh['aspek_a']['total_kriteria']}] "
            + "\n".join(l for l in bh['aspek_a']['checklist_lines'] if l.startswith("[v]")),
            bh['aspek_a']['total_kriteria'],
            # Badge "[Poin N]" DIHILANGKAN dari sel Aspek B (beda dari Aspek
            # A di atas) -- request eksplisit user 21 Jul 2026: skala 0/1/2
            # (bh['poin_b']) selalu tampil sama ("POIN 2") utk usulan dgn
            # jumlah checklist berbeda-beda (3, 4, 5 kriteria dst.), jadi
            # membingungkan drpd informatif di dalam sel checklist ini --
            # skala poin TETAP dipakai apa adanya di kolom "Total
            # (Bappenas)"/"Ranking Bappenas per Provinsi" terpisah, cuma
            # tidak lagi ditampilkan sbg prefix di sini.
            "\n".join(l for l in bh['aspek_b']['checklist_lines'] if l.startswith("[v]")),
            aspek_b_narasi_ai_cache.get(row["id"]),
            rank_bappenas_in_provinsi[row["id"]],
            kesimpulan_cache.get(row["id"]),
            bh["total"],
        ]
        data_row += [komponen_by_kode.get(k, {}).get("kontribusi") for k in IJD_EXPORT_TEKNOKRATIS_KODE]
        kode_hilang = [k for k in IJD_EXPORT_TEKNOKRATIS_KODE if not komponen_by_kode.get(k, {}).get("tersedia")]
        kelengkapan = (
            f"Lengkap ({skor['bobot_tersedia']:.0f}/100)" if not kode_hilang
            else f"PARSIAL ({skor['bobot_tersedia']:.0f}/100) — {'/'.join(kode_hilang)} belum tersedia; "
                 "skor dinormalisasi cuma dari parameter tersedia, bisa terlihat lebih tinggi drpd usulan berdata lengkap"
        )
        produksi_kec = ctx["potensi_produksi_by_kec"].get(row.get("kode_kecamatan"))
        outlier_keterangan = _outlier_produksi_keterangan(produksi_kec) or "Tidak ada indikasi outlier"

        spn = spn_by_id.get(row["id"])
        if spn and spn["skor_total"] is not None:
            peringkat_nasional = spn_rank_by_score[spn["skor_total"]]
            prioritas_nasional_ket = (
                f"{spn['skor_total']:.2f} — Peringkat {peringkat_nasional}/{spn_jumlah_ternilai} nasional "
                "(70% Prioritisasi Teknokratis + 10% Prioritisasi Kementerian PU + "
                "10% Indikasi Prioritas Bappenas + 10% Indikasi Prioritas Kemenko Infra)"
            )
        else:
            peringkat_nasional = None
            prioritas_nasional_ket = ("Belum tersedia — usulan belum punya urutan prioritas kompetensi "
                                       "(basis komponen 70% Prioritisasi Teknokratis).")

        npr_skor = npr_by_id[row["id"]]
        data_row += [rank_in_provinsi[row["id"]], kelengkapan, outlier_keterangan,
                     prioritas_nasional_ket, peringkat_nasional,
                     skor["skor_ternormalisasi_100"], npr_skor["npr"], npr_skor["kategori"],
                     *program_info[row["id"]]]
        data_rows.append(data_row)

    return (header_row, header_row_short, data_rows)


@app.get("/api/usulan-inpres/ijd-score/preview")
def usulan_inpres_ijd_score_preview(provinsi: list[str] = Query(default=[]), tahun: int = 2026,
                                     limit: int = 50, offset: int = 0):
    """Versi JSON, dipaging, dari _ijd_score_bulk_rows — dipakai modal preview
    di UI (tabel gaya "Data") supaya user bisa cek isi sebelum benar-benar
    unduh xlsx. Kontrak responsnya sengaja mengikuti GET /api/data/{table}
    supaya bisa pakai styling/komponen tabel yang sama di frontend.
    provinsi BISA berulang (?provinsi=A&provinsi=B, multi-select combo di
    UI, 21 Jul 2026) -- kosong = nasional, satu = provinsi itu saja."""
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    provinsi = _normalisasi_provinsi_multi(provinsi)
    _header_full, header_short, data_rows = _ijd_score_bulk_rows(provinsi, tahun)
    page = data_rows[offset:offset + limit]
    # Kolom prosa AI: kirim utuh (batas longgar) — frontend menampilkannya
    # terpotong tapi memberi tooltip berisi teks lengkap saat hover.
    prose_cols = {i for i, h in enumerate(header_short)
                  if h in ("Aspek B: Narasi AI", "Kesimpulan Penilaian Bappenas")}

    def _trim(v, i):
        if not isinstance(v, str):
            return v
        # Sel checklist Aspek A/B: JANGAN potong di 200 char — butir tercentang
        # ([v]) sering di urutan bawah daftar (mis. Kemantapan baris 39) dan
        # ikut terpotong, membuat poinnya tampak tidak cocok dgn centangnya.
        # Tinggi sel dikendalikan CSS (.checklist-cell), bukan pemotongan.
        limit_chars = 1500 if (i in prose_cols or "[v]" in v or "[ ]" in v) else 200
        return (v[:limit_chars] + "…") if len(v) > limit_chars else v

    trimmed = [[_trim(v, i) for i, v in enumerate(r)] for r in page]
    if not provinsi:
        scope = "Nasional"
    elif len(provinsi) == 1:
        scope = provinsi[0]
    elif len(provinsi) <= 3:
        scope = ", ".join(provinsi)
    else:
        scope = f"{len(provinsi)} Provinsi"
    return jsonable_encoder({
        "table": "ijd_skor_preview", "label": f"Preview Export Skor IJD — {scope} ({tahun})",
        "columns": header_short, "rows": trimmed, "total": len(data_rows),
        "limit": limit, "offset": offset,
    })


@app.get("/api/usulan-inpres/ijd-score/export/xlsx")
def usulan_inpres_ijd_score_bulk_export(provinsi: list[str] = Query(default=[]), tahun: int = 2026):
    provinsi = _normalisasi_provinsi_multi(provinsi)
    header_row, _header_short, data_rows = _ijd_score_bulk_rows(provinsi, tahun)

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("Output Penilaian")
    group_row = [None] * (2 + len(IJD_EXPORT_IDENTITAS_COLS))
    group_row += ["FORMAT PENILAIAN BAPPENAS"] + [None] * (len(IJD_EXPORT_BAPPENAS_HEADERS) - 1)
    # Sisa kolom (komponen A-E + ranking per-provinsi + Kelengkapan Data +
    # Temuan Data Quality Outlier + Prioritisasi Nasional) semua di bawah
    # payung grup "TEKNOKRATIS" walau sebagian bukan komponen A-E sendiri --
    # dihitung DINAMIS dari total len(header_row) (bukan hardcode jumlah
    # kolom trailing) supaya tidak drift lagi tiap kali kolom baru
    # ditambahkan di akhir (pernah kelewat off-by-one sebelum 21 Jul 2026
    # saat kolom Prioritas Nasional ditambahkan -- ditemukan & diperbaiki
    # sekalian di sini).
    n_teknokratis_group = len(header_row) - len(group_row) - 1
    group_row += ["FORMAT PENILAIAN TEKNOKRATIS"] + [None] * n_teknokratis_group
    ws.append(group_row)
    ws.append(header_row)
    for data_row in data_rows:
        ws.append(data_row)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    if not provinsi:
        scope = "Nasional"
    elif len(provinsi) <= 3:
        scope = re.sub(r"[^\w]+", "_", "_".join(provinsi))
    else:
        scope = f"{len(provinsi)}Provinsi"
    fname = f"ijd_skor_{scope}_{tahun}_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# --- Preview & Export Skor CER AWP-1 (bahan reviu pemilihan koridor) --------
# Pola sama dgn Export Skor IJD di atas (kontrak /preview = GET /api/data/{table}
# + "grup" per kolom). Logika kolom/xlsx di cer_awp1.py. Endpoint penilaian:
# ditolak utk role umum (_PATH_PENILAIAN).

def _cer_cakupan_label(provinsi: list[str]) -> str:
    if not provinsi:
        return "Nasional"
    if len(provinsi) <= 3:
        return ", ".join(provinsi)
    return f"{len(provinsi)} Provinsi"


@app.get("/api/cer-awp1/provinsi")
def cer_awp1_provinsi():
    with db_cursor() as cur:
        return cer_awp1.daftar_provinsi(cur)


@app.get("/api/cer-awp1/preview")
def cer_awp1_preview(provinsi: list[str] = Query(default=[]), urut: str = "cer",
                     limit: int = 50, offset: int = 0):
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    provinsi = [p for p in provinsi if p]
    with db_cursor() as cur:
        rows = cer_awp1.baris_export(cur, provinsi, urut)
    page = [cer_awp1.nilai_baris(r, offset + i + 1, bulatkan=True)
            for i, r in enumerate(rows[offset:offset + limit])]
    return jsonable_encoder({
        "table": "cer_awp1_preview",
        "label": f"Preview Export Skor CER AWP-1 — {_cer_cakupan_label(provinsi)}",
        "columns": [k[1] for k in cer_awp1.EXPORT_KOLOM],
        "grup": [k[0] for k in cer_awp1.EXPORT_KOLOM],
        "rows": page, "total": len(rows), "limit": limit, "offset": offset,
        "ringkasan": cer_awp1.ringkasan(rows, provinsi, urut),
    })


@app.get("/api/cer-awp1/export/xlsx")
def cer_awp1_export_xlsx(provinsi: list[str] = Query(default=[]), urut: str = "cer"):
    provinsi = [p for p in provinsi if p]
    with db_cursor() as cur:
        rows = cer_awp1.baris_export(cur, provinsi, urut)
    isi = cer_awp1.tulis_xlsx(rows, cer_awp1.ringkasan(rows, provinsi, urut))
    cakupan = re.sub(r"[^\w]+", "_", _cer_cakupan_label(provinsi)).strip("_")
    fname = f"skor_cer_awp1_{cakupan}_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        io.BytesIO(isi),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# ---------------------------------------------------------------------------
# Koridor Komoditas / rute rantai pasok (pilot Sumut, eksperimental). Logika di
# rantai_pasok.py; kajian & checklist di docs/VfM koridor/. Masuk _PATH_PENILAIAN
# karena bagian dari alur pemilihan koridor CER.
# ---------------------------------------------------------------------------
@app.get("/api/rantai-pasok/templat")
def rantai_pasok_templat():
    with db_cursor() as cur:
        cur.execute("SELECT to_regclass('simpul_rantai_pasok') IS NOT NULL AS ada")
        ada = cur.fetchone()["ada"]
        jml = {}
        if ada:
            cur.execute("SELECT provinsi, jenis, COUNT(*) AS n FROM simpul_rantai_pasok GROUP BY 1, 2")
            for r in cur.fetchall():
                jml.setdefault(r["provinsi"], {})[r["jenis"]] = r["n"]
    jenis_ada = {p: set(j) for p, j in jml.items()}
    siap = {}
    for k in rantai_pasok.TEMPLAT:
        ok, kosong = rantai_pasok.templat_siap(jenis_ada.get("Sumatera Utara", set()), k)
        siap[k] = {"siap": ok, "tahap_tanpa_simpul": kosong}
    return {
        "provinsi": list(rantai_pasok.PROVINSI_PILOT),
        "templat": rantai_pasok.TEMPLAT,
        "templat_siap": siap,
        "simpul_per_provinsi": jml,
        "simpul_tersedia": ada,
        "kategori": {"sitia": "Ruas koridor SITIA", "jalan_lain": "Jalan lain (di luar koridor SITIA)",
                     "tanpa_data": "Tanpa data jalan (garis lurus)"},
    }


@app.get("/api/rantai-pasok/rute")
def rantai_pasok_rute(lon: float, lat: float, komoditas: str = "", jenis_prod: str = "",
                      provinsi: str = "Sumatera Utara", volume_ton: Optional[float] = None,
                      volume_otomatis: bool = True):
    """komoditas kosong -> disimpulkan dari jenis_prod (JENIS_PROD ruas PETA KORIDOR yang diklik)."""
    if not komoditas:
        komoditas = rantai_pasok.komoditas_dari_jenis_prod(jenis_prod) or ""
        if not komoditas:
            raise HTTPException(400, f"Komoditas tidak bisa disimpulkan dari jenis produksi '{jenis_prod or '-'}'"
                                     "; pilih komoditas secara manual")
    with db_cursor() as cur:
        cur.execute("SELECT to_regclass('simpul_rantai_pasok') IS NOT NULL AS ada")
        if not cur.fetchone()["ada"]:
            raise HTTPException(503, "Tabel simpul_rantai_pasok belum ada: jalankan scripts/import_simpul_rantai_pasok.py")
    try:
        hasil = rantai_pasok.rute(provinsi, komoditas, lon, lat, volume_ton=volume_ton, volume_otomatis=volume_otomatis)
        hasil["jenis_prod_asal"] = jenis_prod or None
        return jsonable_encoder(hasil)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/rantai-pasok/rekap")
def rantai_pasok_rekap(komoditas: str = "", provinsi: str = "Sumatera Utara"):
    """Baca hasil scripts/build_rekap_koridor_rantai_pasok.py (tidak menghitung ulang)."""
    with db_cursor() as cur:
        cur.execute("SELECT to_regclass('rantai_pasok_rekap_koridor') IS NOT NULL AS ada")
        if not cur.fetchone()["ada"]:
            raise HTTPException(503, "Rekap belum dihitung: jalankan scripts/build_rekap_koridor_rantai_pasok.py")
        cur.execute("""SELECT komoditas, COUNT(*) FILTER (WHERE status='dilalui') AS dilalui, COUNT(*) AS total,
                              MAX(asal_dihitung) AS asal, BOOL_OR(bobot_volume) AS bobot, MAX(dihitung_pada) AS waktu
                       FROM rantai_pasok_rekap_koridor WHERE provinsi=%s GROUP BY 1 ORDER BY 1""", (provinsi,))
        per_komoditas = cur.fetchall()
        cur.execute("""SELECT id_koridor, MAX(no_koridor) AS no_koridor, MAX(nama_koridor) AS nama_koridor,
                              MAX(kabupaten) AS kabupaten, MAX(jenis_produksi_koridor) AS jenis_produksi_koridor,
                              MAX(panjang_koridor_km) AS panjang_koridor_km
                       FROM rantai_pasok_rekap_koridor WHERE provinsi=%s
                       GROUP BY id_koridor HAVING BOOL_AND(status='tidak dilalui') ORDER BY 2""", (provinsi,))
        tidak_mana_pun = cur.fetchall()
        baris = []
        if komoditas:
            cur.execute("""SELECT * FROM rantai_pasok_rekap_koridor WHERE provinsi=%s AND komoditas=%s
                           ORDER BY status DESC, jumlah_kecamatan_asal DESC, no_koridor""", (provinsi, komoditas))
            baris = cur.fetchall()
    return jsonable_encoder({"provinsi": provinsi, "komoditas": komoditas or None, "per_komoditas": per_komoditas,
                             "tidak_dilalui_rantai_pasok_mana_pun": tidak_mana_pun, "baris": baris})


@app.get("/api/rantai-pasok/rute/export/xlsx")
def rantai_pasok_rute_export(lon: float, lat: float, komoditas: str = "", jenis_prod: str = "",
                             provinsi: str = "Sumatera Utara", volume_ton: Optional[float] = None,
                             volume_otomatis: bool = True):
    hasil = rantai_pasok_rute(lon, lat, komoditas, jenis_prod, provinsi, volume_ton, volume_otomatis)
    isi = rantai_pasok.tulis_xlsx(hasil)
    fname = f"koridor_komoditas_{hasil['komoditas']}_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        io.BytesIO(isi),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


def _ijd_score_dashboard(provinsi: str = "", tahun: int = 2026) -> dict:
    """Ringkasan siap-pakai skor IJD Prioritisasi Teknokratik A-E (KPI,
    peringkat, cakupan tiap komponen, komposisi kategori) -- pola SAMA dgn
    _laporan_prioritas_dashboard (Laporan Prioritas), reuse
    _ijd_score_bulk_rows yang sudah ada & di-cache (_ijd_bulk_cache) drpd
    query/skoring baru. Ditambahkan 21 Jul 2026 (request eksplisit user).

    PAKAI skor_tertimbang MENTAH (sum kontribusi A-E yang tersedia), BUKAN
    skor_ternormalisasi_100 spt /ijd-score -- utk avg_total/komposisi/cakupan
    komponen di bawah, angka mentah lebih adil (renormalisasi thd
    bobot_tersedia bisa menaikkan usulan yg datanya sedikit-tapi-kebetulan-
    bagus, lihat docs/analisis_keadilan_kemanfaatan_skoring.md §2). Label
    jelas "skor_tertimbang" di respons supaya tidak tertukar dgn endpoint
    lain.

    "top10" (peringkat) SEJAK 22 Jul 2026 (request eksplisit user) diurutkan
    berdasar skor NPR -- BUKAN lagi skor_tertimbang A-E -- supaya konsisten
    dgn ranking di export Skor IJD (IJD_EXPORT_RANKING_LABEL, lihat
    _ijd_ranking_sort_key) yang sudah dipindah ke basis NPR lebih dulu. NPR
    tetap metodologi eksperimental/belum policy resmi (lihat _compute_npr) --
    avg_total/komposisi/cakupan_komponen TIDAK ikut berubah, tetap basis
    skor_tertimbang teknokratis A-E apa adanya."""
    header_full, header_short, data_rows = _ijd_score_bulk_rows(provinsi, tahun)
    npr_by_id = {r["id"]: r["npr"] for r in _npr_bulk_rows(provinsi)}
    idx_prov = header_short.index("Provinsi")
    idx_kab = header_short.index("Kabupaten/Kota")
    idx_ruas = header_short.index("Nama Ruas")
    # Dicari lewat label (BUKAN offset tetap dari akhir header_short) --
    # offset tetap ("N kolom dari belakang") jadi salah tiap kali kolom
    # trailing baru ditambahkan (Prioritas Nasional/Ranking Nasional dkk.,
    # 21-22 Jul 2026) krn asumsi "cuma 1 kolom di belakang komponen E" jadi
    # basi; ditemukan lewat crash TypeError float+str (idx_komponen
    # kebablasan ikut kolom teks) saat verifikasi combo provinsi multi-
    # select, diperbaiki sekalian di sini.
    idx_komponen = [header_short.index(IJD_EXPORT_TEKNOKRATIS_HEADERS[k]) for k in IJD_EXPORT_TEKNOKRATIS_KODE]

    items = []
    for r in data_rows:
        nilai_komponen = [r[i] for i in idx_komponen]
        n_tersedia = sum(1 for v in nilai_komponen if v is not None)
        total = round(sum(v for v in nilai_komponen if v is not None), 2)
        items.append({"id": r[1], "nama_ruas": r[idx_ruas], "provinsi": r[idx_prov],
                       "kabupaten_kota": r[idx_kab], "total": total, "n_komponen_tersedia": n_tersedia,
                       "npr": npr_by_id.get(r[1])})

    n = len(items)
    n_tanpa_data = sum(1 for it in items if it["n_komponen_tersedia"] == 0)
    avg_total = round(sum(it["total"] for it in items) / n, 2) if n else 0

    ranked = sorted(items, key=lambda it: (it["npr"] is None, -(it["npr"] or 0)))
    top10 = ranked[:10]

    def _kategori(it):
        if it["n_komponen_tersedia"] == 0:
            return "Tidak ada data"
        if it["total"] <= 25:
            return "Rendah"
        if it["total"] <= 50:
            return "Sedang"
        return "Tinggi"
    komposisi_count = {"Tinggi": 0, "Sedang": 0, "Rendah": 0, "Tidak ada data": 0}
    for it in items:
        komposisi_count[_kategori(it)] += 1
    komposisi = [{"label": k, "count": komposisi_count[k]} for k in ("Tinggi", "Sedang", "Rendah", "Tidak ada data")]

    cakupan_komponen = []
    for kode, idx in zip(IJD_EXPORT_TEKNOKRATIS_KODE, idx_komponen):
        n_match = sum(1 for r in data_rows if r[idx] is not None)
        cakupan_komponen.append({"label": IJD_EXPORT_TEKNOKRATIS_HEADERS[kode], "count": n_match,
                                  "pct": round(n_match / n * 100, 1) if n else 0})

    # KPI & komposisi kategori NPR -- ditambah 22 Jul 2026 (request user,
    # "apakah ada masukan agar lebih informatif") supaya dashboard tidak
    # cuma nampilin top10 berbasis NPR tanpa konteks sebaran/cakupan NPR
    # nasionalnya. "Belum Tersedia" (NPR None, SI & SC sama sekali tak bisa
    # dihitung) DIPISAH dari "Sangat Rendah" (NPR < 50 tapi terhitung) --
    # pola "belum tersedia, bukan 0" yang sama dipakai di seluruh app ini.
    n_dengan_npr = sum(1 for it in items if it["npr"] is not None)
    avg_npr = round(sum(it["npr"] for it in items if it["npr"] is not None) / n_dengan_npr, 2) if n_dengan_npr else None

    def _kategori_npr(it):
        if it["npr"] is None:
            return "Belum Tersedia"
        for ambang, label in _NPR_KATEGORI:
            if it["npr"] >= ambang:
                return label
        return _NPR_KATEGORI_TERENDAH
    urutan_kategori_npr = [label for _, label in _NPR_KATEGORI] + [_NPR_KATEGORI_TERENDAH, "Belum Tersedia"]
    komposisi_npr_count = {label: 0 for label in urutan_kategori_npr}
    for it in items:
        komposisi_npr_count[_kategori_npr(it)] += 1
    komposisi_npr = [{"label": k, "count": komposisi_npr_count[k],
                       "pct": round(komposisi_npr_count[k] / n * 100, 1) if n else 0}
                      for k in urutan_kategori_npr]

    return {
        "n_usulan": n, "avg_total": avg_total, "maks_total": 100, "n_tanpa_data": n_tanpa_data,
        "top10": top10, "komposisi": komposisi, "cakupan_komponen": cakupan_komponen,
        "avg_npr": avg_npr, "n_dengan_npr": n_dengan_npr, "komposisi_npr": komposisi_npr,
        "provinsi": provinsi or None, "tahun": tahun,
        "catatan": (
            "avg_total/komposisi/cakupan komponen = jumlah kontribusi komponen A-E (skor_tertimbang) yang "
            "datanya tersedia -- BUKAN skor_ternormalisasi_100 (yang dipakai /ijd-score per-usulan). "
            "Renormalisasi sengaja tidak dipakai di sini krn bisa menaikkan usulan yang datanya sedikit "
            "tapi kebetulan bagus, kurang adil utk ranking lintas-usulan skala nasional. Peringkat 10 "
            "usulan (top10), avg_npr, & komposisi_npr TERPISAH -- semuanya berbasis skor NPR (Nilai "
            "Prioritas Ruas, metodologi eksperimental/belum policy resmi), konsisten dgn ranking di "
            "export Skor IJD, BUKAN skor_tertimbang A-E yang dipakai avg_total/komposisi/cakupan_komponen."
        ),
    }


@app.get("/api/usulan-inpres/ijd-score/dashboard")
def usulan_inpres_ijd_score_dashboard(provinsi: str = "", tahun: int = 2026):
    return jsonable_encoder(_ijd_score_dashboard(provinsi, tahun))


# Profil Road Safety per kab/kota (moda Darat, 24 Sep 2026) -- preview + export
# xlsx, kerangka docs/24092026/Kerangka Berpikir - Road Safety.pptx. Sengaja
# TANPA data kecelakaan/fatalitas (hanya ada level POLDA); logika di
# road_safety.py, kajian di docs/kajian_road_safety_ketersediaan_data.md.
# Kontrak respons /preview sama dgn /npr/preview (GET /api/data/{table}-compatible).
@app.get("/api/road-safety/kabupaten/preview")
def road_safety_kabupaten_preview(provinsi: str = "", q: str = "", limit: int = 50, offset: int = 0):
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    df = road_safety.filter_sheets(road_safety.get_sheets(), provinsi, q)["Profil Kab-Kota"]
    page = df.iloc[offset:offset + limit]
    return jsonable_encoder({
        "table": "road_safety_kabupaten",
        "label": f"Profil Road Safety per Kab/Kota — {provinsi or 'Nasional'} (tanpa data kecelakaan)",
        "columns": list(df.columns), "rows": road_safety.to_json_rows(page),
        "total": len(df), "limit": limit, "offset": offset,
    })


@app.get("/api/road-safety/kabupaten/export/xlsx")
def road_safety_kabupaten_export(provinsi: str = "", q: str = ""):
    scope = re.sub(r"[^\w]+", "_", provinsi) if provinsi else "Nasional"
    fname = f"road_safety_kabupaten_{scope}_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        road_safety.export_bytes(provinsi, q),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# Profil Urban & Darat (moda Darat, 24 Sep 2026) -- preview per sheet + export
# xlsx, kerangka docs/24092026/Kerangka Berpikir Tim Urban dan Darat.pptx
# (tahap 1: Penyeberangan, Perintis, Integrasi Antarmoda, Terminal Tipe A).
# Logika di urban_darat.py, kajian di docs/kajian_tim_urban_darat_ketersediaan_data.md.
@app.get("/api/urban-darat/preview")
def urban_darat_preview(sheet: str = "", provinsi: str = "", q: str = "", limit: int = 50, offset: int = 0):
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    sheet = sheet or urban_darat.SHEETS[0]
    if sheet not in urban_darat.SHEETS:
        raise HTTPException(status_code=400, detail=f"Sheet tidak dikenal: {sheet}")
    df = urban_darat.filter_sheets(urban_darat.get_sheets(), provinsi, q)[sheet]
    page = df.iloc[offset:offset + limit]
    return jsonable_encoder({
        "table": "urban_darat", "sheet": sheet, "sheets": urban_darat.SHEETS,
        "label": f"Profil Urban & Darat — {sheet} — {provinsi or 'Nasional'}",
        "columns": list(df.columns), "rows": road_safety.to_json_rows(page),
        "total": len(df), "limit": limit, "offset": offset,
    })


@app.get("/api/urban-darat/export/xlsx")
def urban_darat_export(provinsi: str = "", q: str = ""):
    scope = re.sub(r"[^\w]+", "_", provinsi) if provinsi else "Nasional"
    fname = f"urban_darat_{scope}_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        urban_darat.export_bytes(provinsi, q),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# Skor Prioritas Pendampingan RAK LLAJ -- level provinsi, PARSIAL (aspek a & e = 50% bobot;
# b Status RAK & d Kelembagaan belum ada datanya). Skema docs/30092026/Skema Prioritas
# Pendampingan RAK LLAJ Daerah.pptx; logika & keputusan metode di rak_llaj.py. Kontrak
# respons sama dgn /api/urban-darat/* (modal preview dipakai bersama di frontend).
@app.get("/api/rak-llaj/preview")
def rak_llaj_preview(sheet: str = "", provinsi: str = "", q: str = "", limit: int = 50, offset: int = 0):
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    sheet = sheet or rak_llaj.SHEETS[0]
    if sheet not in rak_llaj.SHEETS:
        raise HTTPException(status_code=400, detail=f"Sheet tidak dikenal: {sheet}")
    df = rak_llaj.filter_sheets(rak_llaj.get_sheets(PROVINSI_POLDA_MAP), provinsi, q)[sheet]
    page = df.iloc[offset:offset + limit]
    return jsonable_encoder({
        "table": "rak_llaj", "sheet": sheet, "sheets": rak_llaj.SHEETS,
        "label": f"Prioritas Pendampingan RAK LLAJ (parsial, provinsi) — {sheet}",
        "columns": list(df.columns), "rows": road_safety.to_json_rows(page),
        "total": len(df), "limit": limit, "offset": offset,
    })


@app.get("/api/rak-llaj/export/xlsx")
def rak_llaj_export(provinsi: str = "", q: str = ""):
    fname = f"prioritas_rak_llaj_provinsi_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        rak_llaj.export_bytes(PROVINSI_POLDA_MAP, provinsi, q),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# Dashboard ringkasan nasional utk tabel referensi Darat/Laut/Udara
# (docs/New/, lihat LAPORAN_MODA_TABLE) + Keselamatan (anev_laka_lantas_polda,
# lihat PROVINSI_POLDA_MAP di bawah) -- panel "7. Jelajahi Usulan Inpres" tab
# "Dashboard". TIDAK terkait skor IJD/usulan_inpres (beda dari dashboard di
# atas), murni ringkasan/sebaran atas data referensi lepas-IJD itu sendiri.
@app.get("/api/usulan-inpres/moda/dashboard")
def usulan_moda_dashboard():
    with db_cursor() as cur:
        # Penumpang AKTUAL (bandara_kemenhub, data tahunan Ditjen Hubud) vs kapasitas, dibandingkan
        # hanya pada bandara yg punya KEDUA angka. Bukan SUM(demand_pax): satuannya tidak seragam
        # antarbandara (sebagian per hari/penerbangan, sebagian proyeksi; hanya 7/100 sebanding dgn
        # penumpang aktual) -- lihat docs/kajian_data_udara_bandara.md §5. Kapasitas = data valid,
        # kecuali yg ditandai salah ketik oleh import_bps_data_bandara.py -> pakai estimasi.
        cur.execute(
            "WITH b AS ("
            "  SELECT d.lat, d.lon, k.lalu_lintas_tahun, k.lalu_lintas_penumpang AS penumpang, "
            "         COALESCE(CASE WHEN d.catatan_data ILIKE '%%kapasitas valid%%' THEN NULL "
            "                       ELSE d.kapasitas_eksisting_valid END, d.kapasitas_eksisting_estimasi) AS kapasitas "
            "  FROM bps_data_bandara d LEFT JOIN bandara_kemenhub k ON k.bandara_id = d.bandara_kemenhub_id) "
            "SELECT COUNT(*) AS total, "
            "COUNT(*) FILTER (WHERE lat IS NOT NULL AND lon IS NOT NULL) AS dengan_koordinat, "
            "SUM(penumpang) FILTER (WHERE penumpang > 0 AND kapasitas > 0) AS penumpang_aktual, "
            "SUM(kapasitas) FILTER (WHERE penumpang > 0 AND kapasitas > 0) AS kapasitas, "
            "COUNT(*) FILTER (WHERE penumpang > 0 AND kapasitas > 0) AS n_pembanding, "
            "MAX(lalu_lintas_tahun) AS tahun_penumpang "
            "FROM b"
        )
        udara_summary = cur.fetchone()
        cur.execute(
            "SELECT COALESCE(hirarki, 'Tidak diketahui') AS label, COUNT(*) AS count "
            "FROM bps_data_bandara GROUP BY 1 ORDER BY count DESC"
        )
        udara_hirarki = cur.fetchall()
        cur.execute(
            "SELECT COALESCE(provinsi, 'Tidak diketahui') AS label, COUNT(*) AS count "
            "FROM bps_data_bandara GROUP BY 1 ORDER BY count DESC LIMIT 10"
        )
        udara_provinsi = cur.fetchall()

        cur.execute("SELECT COUNT(*) AS total FROM angkutan_perintis")
        darat_total = cur.fetchone()["total"]
        cur.execute("SELECT jenis AS label, COUNT(*) AS count FROM angkutan_perintis GROUP BY 1 ORDER BY count DESC")
        darat_jenis = cur.fetchall()
        cur.execute(
            "SELECT COALESCE(provinsi, 'Tidak diketahui') AS label, COUNT(*) AS count "
            "FROM angkutan_perintis GROUP BY 1 ORDER BY count DESC LIMIT 10"
        )
        darat_provinsi = cur.fetchall()
        cur.execute(
            "SELECT COUNT(*) AS total_ruas, AVG(vcr) AS avg_vcr, "
            "COUNT(*) FILTER (WHERE vcr >= 0.8) AS ruas_padat "
            "FROM bps_lhr_ruas_nasional WHERE vcr IS NOT NULL"
        )
        darat_kemacetan = cur.fetchone()
        cur.execute(
            "SELECT linkname AS label, vcr AS count, aadt_total "
            "FROM bps_lhr_ruas_nasional WHERE vcr IS NOT NULL "
            "ORDER BY vcr DESC LIMIT 10"
        )
        darat_top_vcr = cur.fetchall()
        cur.execute(
            "SELECT nama_layanan AS label, realisasi_penumpang AS count "
            "FROM ka_perkotaan_layanan WHERE tahun = 2024 AND realisasi_penumpang IS NOT NULL "
            "ORDER BY realisasi_penumpang DESC LIMIT 10"
        )
        darat_ka_perkotaan = cur.fetchall()

        cur.execute("SELECT COUNT(DISTINCT pelabuhan) AS total_pelabuhan, MAX(tahun) AS tahun_terakhir FROM bps_kinerja_pelabuhan")
        laut_summary = cur.fetchone()
        tahun_terakhir = laut_summary["tahun_terakhir"]
        cur.execute(
            "SELECT pelabuhan AS label, provinsi, "
            "(COALESCE(bongkar_dn_ton, 0) + COALESCE(muat_dn_ton, 0) + COALESCE(bongkar_ln_ton, 0) + COALESCE(muat_ln_ton, 0)) AS count "
            "FROM bps_kinerja_pelabuhan WHERE tahun = %s ORDER BY count DESC LIMIT 10",
            (tahun_terakhir,),
        )
        laut_top_arus = cur.fetchall()
        cur.execute(
            "SELECT COALESCE(provinsi, 'Tidak diketahui') AS label, COUNT(DISTINCT pelabuhan) AS count "
            "FROM bps_kinerja_pelabuhan GROUP BY 1 ORDER BY count DESC LIMIT 10"
        )
        laut_provinsi = cur.fetchall()
        cur.execute(
            "SELECT tahun, "
            "SUM(COALESCE(bongkar_dn_ton, 0) + COALESCE(muat_dn_ton, 0) + COALESCE(bongkar_ln_ton, 0) + COALESCE(muat_ln_ton, 0)) AS arus_barang_ton, "
            "SUM(COALESCE(penumpang_datang_dn, 0) + COALESCE(penumpang_berangkat_dn, 0) + COALESCE(penumpang_datang_ln, 0) + COALESCE(penumpang_berangkat_ln, 0)) AS arus_penumpang "
            "FROM bps_kinerja_pelabuhan GROUP BY tahun ORDER BY tahun"
        )
        laut_tren_tahun = cur.fetchall()

        cur.execute(
            "SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE lat IS NOT NULL AND lon IS NOT NULL) AS dengan_koordinat "
            "FROM pelabuhan_daerah"
        )
        pelabuhan_daerah_summary = cur.fetchone()
        cur.execute(
            "SELECT COALESCE(kondisi_pelabuhan, 'Tidak diketahui') AS label, COUNT(*) AS count "
            "FROM pelabuhan_daerah GROUP BY 1 ORDER BY count DESC"
        )
        pelabuhan_daerah_kondisi = cur.fetchall()
        cur.execute(
            "SELECT COALESCE(kewenangan, 'Tidak diketahui') AS label, COUNT(*) AS count "
            "FROM pelabuhan_daerah GROUP BY 1 ORDER BY count DESC"
        )
        pelabuhan_daerah_kewenangan = cur.fetchall()

        cur.execute(
            "SELECT tahun, SUM(kejadian) AS kejadian, SUM(korban_md) AS korban_md, "
            "SUM(korban_lb) AS korban_lb, SUM(korban_lr) AS korban_lr "
            "FROM anev_laka_lantas_polda GROUP BY tahun ORDER BY tahun"
        )
        tren_nasional = cur.fetchall()
        cur.execute(
            "SELECT polda, kejadian, korban_md FROM anev_laka_lantas_polda "
            "WHERE tahun = (SELECT MAX(tahun) FROM anev_laka_lantas_polda WHERE tahun ~ '^[0-9]{4}$') "
            "ORDER BY kejadian DESC NULLS LAST LIMIT 10"
        )
        top_polda_kejadian = cur.fetchall()

    polda_label = {v: k.title() for k, v in PROVINSI_POLDA_MAP.items()}
    return {
        "udara": {
            "total": udara_summary["total"],
            "dengan_koordinat": udara_summary["dengan_koordinat"],
            "penumpang_aktual": jsonable_encoder(udara_summary["penumpang_aktual"]),
            "kapasitas": jsonable_encoder(udara_summary["kapasitas"]),
            "n_pembanding": udara_summary["n_pembanding"],
            "tahun_penumpang": udara_summary["tahun_penumpang"],
            "per_hirarki": [dict(r) for r in udara_hirarki],
            "per_provinsi": [dict(r) for r in udara_provinsi],
        },
        "darat": {
            "total": darat_total,
            "per_jenis": [dict(r) for r in darat_jenis],
            "per_provinsi": [dict(r) for r in darat_provinsi],
            "kemacetan": {
                "total_ruas": darat_kemacetan["total_ruas"],
                "avg_vcr": jsonable_encoder(darat_kemacetan["avg_vcr"]),
                "ruas_padat": darat_kemacetan["ruas_padat"],
                "top_vcr": [
                    {"label": r["label"], "count": jsonable_encoder(r["count"]), "aadt_total": r["aadt_total"]}
                    for r in darat_top_vcr
                ],
            },
            "ka_perkotaan_2024": [
                {"label": r["label"], "count": jsonable_encoder(r["count"])}
                for r in darat_ka_perkotaan
            ],
        },
        "laut": {
            "total_pelabuhan": laut_summary["total_pelabuhan"],
            "tahun_terakhir": tahun_terakhir,
            "top_arus_barang": [
                {"label": r["label"], "provinsi": r["provinsi"], "count": jsonable_encoder(r["count"])}
                for r in laut_top_arus
            ],
            "per_provinsi": [dict(r) for r in laut_provinsi],
            "tren_tahun": [jsonable_encoder(dict(r)) for r in laut_tren_tahun],
            "pelabuhan_daerah": {
                "total": pelabuhan_daerah_summary["total"],
                "dengan_koordinat": pelabuhan_daerah_summary["dengan_koordinat"],
                "per_kondisi": [dict(r) for r in pelabuhan_daerah_kondisi],
                "per_kewenangan": [dict(r) for r in pelabuhan_daerah_kewenangan],
            },
        },
        "keselamatan": {
            "tren_nasional": [jsonable_encoder(dict(r)) for r in tren_nasional],
            "top_provinsi_kejadian": [
                {"label": polda_label.get(r["polda"], r["polda"]), "count": r["kejadian"]}
                for r in top_polda_kejadian
            ],
        },
    }


# --- Skor Prioritas Nasional (dokumen 14072026 bagian C: 70% teknokratis +
# 10% Kementerian PU + 10% Bappenas + 10% Kemenko Infra) ---

_SPN_FIELDS = (
    "id, nama_kegiatan, nama_ruas, provinsi, kabupaten_kota, "
    "prioritas_kompetensi, prioritas_balai, indikasi_prioritas_bappenas, "
    "indikasi_prioritas_kemenko, alokasi_usulan_kompetensi, alokasi_usulan_pemda"
)


def _skor_prioritas_nasional(row: dict) -> dict:
    """Skor kuantitatif per usulan. Hanya usulan yang sudah punya urutan
    prioritas kompetensi (lolos verifikasi) yang bisa dihitung — komponen
    teknokratis 70% adalah basisnya."""
    pk = row.get("prioritas_kompetensi")
    pb = row.get("prioritas_balai")
    bappenas = (row.get("indikasi_prioritas_bappenas") or "").strip().upper() == "YA"
    kemenko = (row.get("indikasi_prioritas_kemenko") or "").strip().upper() == "YA"

    skor_kompetensi = max(101 - int(pk), 1) if pk is not None else None
    skor_pu = 100 if pb == 1 else (50 if pb is not None else 0)

    komponen = [
        {
            "kode": "A", "label": "Prioritisasi Teknokratis", "bobot_pct": 70,
            "nilai": skor_kompetensi,
            "keterangan": (
                f"101 − urutan prioritas kompetensi ({pk}), minimal 1." if pk is not None
                else "Belum ada urutan prioritas kompetensi (usulan belum selesai dinilai)."
            ),
        },
        {
            "kode": "B", "label": "Prioritisasi Kementerian PU", "bobot_pct": 10,
            "nilai": skor_pu,
            "keterangan": (
                f"Prioritas Balai {pb} ({'peringkat 1 = 100' if pb == 1 else 'peringkat 2+ = 50'})."
                if pb is not None else "Belum ada urutan prioritas Balai — dinilai 0."
            ),
        },
        {
            "kode": "C", "label": "Indikasi Prioritas Bappenas", "bobot_pct": 10,
            "nilai": 100 if bappenas else 0,
            "keterangan": (
                "Ditandai prioritas Bappenas." if bappenas else
                "Belum/tidak ditandai prioritas Bappenas (kolom indikasi SITIA masih kosong per tarikan 15 Juli)."
            ),
        },
        {
            "kode": "D", "label": "Indikasi Prioritas Kemenko Infra", "bobot_pct": 10,
            "nilai": 100 if kemenko else 0,
            "keterangan": (
                "Ditandai prioritas Kemenko Infra." if kemenko else
                "Belum/tidak ditandai prioritas Kemenko Infra (kolom indikasi SITIA masih kosong per tarikan 15 Juli)."
            ),
        },
    ]
    total = None
    if skor_kompetensi is not None:
        total = round(sum(k["nilai"] * k["bobot_pct"] / 100 for k in komponen), 2)
    for k in komponen:
        k["kontribusi"] = round((k["nilai"] or 0) * k["bobot_pct"] / 100, 2)

    return {
        "skor_total": total,
        "komponen": komponen,
        "catatan": (
            "Skor Prioritas Nasional perkiraan per dokumen Penentuan Parameter Penilaian IJD "
            "14 Juli 2026 (70% teknokratis + 10% PU + 10% Bappenas + 10% Kemenko Infra). "
            "Bukan penetapan resmi."
        ),
    }


@app.get("/api/usulan-inpres/{usulan_id}/skor-prioritas-nasional")
def usulan_inpres_skor_prioritas(usulan_id: int):
    with db_cursor() as cur:
        cur.execute(f"SELECT {_SPN_FIELDS} FROM usulan_inpres WHERE id = %s", (usulan_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Usulan tidak ditemukan")
    hasil = _skor_prioritas_nasional(row)
    if hasil["skor_total"] is not None:
        # peringkat nasional = posisi skor usulan ini di antara semua yang ternilai
        with db_cursor() as cur:
            cur.execute(
                f"SELECT {_SPN_FIELDS} FROM usulan_inpres WHERE prioritas_kompetensi IS NOT NULL"
            )
            semua = sorted((_skor_prioritas_nasional(r)["skor_total"] for r in cur.fetchall()),
                           reverse=True)
        hasil["peringkat_nasional"] = semua.index(hasil["skor_total"]) + 1
        hasil["jumlah_ternilai"] = len(semua)
    return hasil


@app.get("/api/prioritas-nasional")
def prioritas_nasional_list(provinsi: str = "", limit: int = 50, offset: int = 0):
    """Peringkat Prioritas Nasional: semua usulan yang punya urutan prioritas
    kompetensi, diurutkan skor tertinggi -> terendah (basis alokasi 2 lapis)."""
    limit = max(1, min(limit, 200))
    with db_cursor() as cur:
        cur.execute(f"SELECT {_SPN_FIELDS} FROM usulan_inpres WHERE prioritas_kompetensi IS NOT NULL")
        rows = cur.fetchall()
    dinilai = []
    for r in rows:
        hasil = _skor_prioritas_nasional(r)
        dinilai.append({
            "id": r["id"], "nama_kegiatan": r["nama_kegiatan"], "nama_ruas": r["nama_ruas"],
            "provinsi": r["provinsi"], "kabupaten_kota": r["kabupaten_kota"],
            "prioritas_kompetensi": r["prioritas_kompetensi"], "prioritas_balai": r["prioritas_balai"],
            "alokasi": r["alokasi_usulan_kompetensi"] or r["alokasi_usulan_pemda"],
            "skor_total": hasil["skor_total"],
        })
    dinilai.sort(key=lambda x: (-x["skor_total"], x["id"]))
    for i, d in enumerate(dinilai, start=1):
        d["peringkat_nasional"] = i
    if provinsi:
        dinilai = [d for d in dinilai if d["provinsi"] == provinsi]
    total = len(dinilai)
    return {"total": total, "usulan": dinilai[offset:offset + limit]}


# --- Pagu Indikatif Provinsi (dokumen 14072026 bagian B) + Alokasi 2 Lapis
# (bagian C akhir). Komponen pagu yang datanya ada: A1 (panjang jalan
# daerah, SI 2026 Tabel 10.1.1), A2 kemantapan (kemantapan_ijd_2026), A3
# kawasan pangan (proksi lahan sawah ATR/BPN, lihat catatan di bawah), dan
# A4 (kapasitas fiskal, kolom SITIA usulan gubernur) — hanya A5 IKK
# (publikasi BPS terpisah) belum ada sumbernya. Tiap komponen dinyatakan
# sebagai pangsa nasional (jumlah antar provinsi = 100%) supaya total pagu
# tepat mendistribusikan alokasi nasional; skor akhir dinormalisasi ulang ke
# bobot komponen yang tersedia (85 dari 100 tanpa A5).

_FISKAL_SKOR = {"SANGAT TINGGI": 10, "TINGGI": 15, "SEDANG": 20, "RENDAH": 25, "SANGAT RENDAH": 30}
_PAGU_KOMPONEN_PENDING = {
    "A5": "Indeks Kemahalan Konstruksi (bobot 15) — publikasi IKK BPS belum diimpor.",
}


def _skor_indeks_ketidakmantapan(pct: float) -> float:
    """Tabel 7 dokumen 14072026: skor indeks ketidakmantapan jalan daerah."""
    if pct > 65:
        return 100
    if pct >= 40:
        return 75
    if pct >= 25:
        return 50
    return 25


def _norm_prov_nama(s: str) -> str:
    toks = [t for t in re.split(r"[^A-Z0-9]+", str(s).upper()) if t]
    toks = ["DI" if t in ("DI", "D", "DAERAH") else t for t in toks]
    return " ".join(t for t in toks if t not in ("I", "ISTIMEWA"))


def _pagu_provinsi(alokasi_nasional: Optional[float] = None) -> dict:
    with db_cursor() as cur:
        cur.execute(
            "SELECT provinsi, NULLIF(COALESCE(provinsi_km, 0) + COALESCE(kabkota_km, 0), 0) AS daerah_km "
            "FROM si_panjang_jalan_provinsi WHERE kode_provinsi > 0 "
            "AND tahun = (SELECT MAX(tahun) FROM si_panjang_jalan_provinsi)"
        )
        jalan = {_norm_prov_nama(r["provinsi"]): float(r["daerah_km"])
                 for r in cur.fetchall() if r["daerah_km"] is not None}
        cur.execute(
            "SELECT provinsi, MAX(kapasitas_fiskal) AS fiskal FROM usulan_inpres "
            "WHERE nama_pengusul LIKE 'Gubernur%%' AND kapasitas_fiskal IS NOT NULL "
            "GROUP BY provinsi"
        )
        fiskal = {_norm_prov_nama(r["provinsi"]): r["fiskal"] for r in cur.fetchall()}
        cur.execute(
            "SELECT provinsi, SUM(panjang_km) AS total_km, SUM(tidak_mantap_km) AS total_tm "
            "FROM kemantapan_ijd_2026 GROUP BY provinsi"
        )
        kemantapan_raw = {_norm_prov_nama(r["provinsi"]): r for r in cur.fetchall()
                          if r["total_km"]}
        cur.execute(
            "SELECT provinsi, lahan_sawah_2024_km2 FROM si_lahan_sawah_provinsi "
            "WHERE kode_provinsi > 0 AND lahan_sawah_2024_km2 IS NOT NULL"
        )
        sawah = {_norm_prov_nama(r["provinsi"]): float(r["lahan_sawah_2024_km2"]) for r in cur.fetchall()}
        cur.execute("SELECT DISTINCT provinsi FROM usulan_inpres ORDER BY provinsi")
        frame = [r["provinsi"] for r in cur.fetchall()]

    # A2: pct ketidakmantapan per provinsi -> skor indeks Tabel 7 -> pangsa nasional
    indeks_ketidakmantapan = {}
    for key, r in kemantapan_raw.items():
        pct = float(r["total_tm"] or 0) / float(r["total_km"]) * 100
        indeks_ketidakmantapan[key] = _skor_indeks_ketidakmantapan(pct)

    total_jalan = sum(jalan.get(_norm_prov_nama(p), 0) for p in frame)
    total_fiskal = sum(_FISKAL_SKOR.get((fiskal.get(_norm_prov_nama(p)) or "").upper(), 0) for p in frame)
    total_indeks = sum(indeks_ketidakmantapan.get(_norm_prov_nama(p), 0) for p in frame)
    total_sawah = sum(sawah.get(_norm_prov_nama(p), 0) for p in frame)

    provinsi_rows, total_skor = [], 0.0
    for p in frame:
        key = _norm_prov_nama(p)
        km = jalan.get(key)
        f_label = fiskal.get(key)
        f_skor = _FISKAL_SKOR.get((f_label or "").upper())
        idx = indeks_ketidakmantapan.get(key)
        sawah_km2 = sawah.get(key)
        a1 = km / total_jalan * 100 if km and total_jalan else None
        a2 = idx / total_indeks * 100 if idx and total_indeks else None
        a3 = sawah_km2 / total_sawah * 100 if sawah_km2 and total_sawah else None
        a4 = f_skor / total_fiskal * 100 if f_skor and total_fiskal else None
        bobot, nilai = 0.0, 0.0
        if a1 is not None:
            bobot += 20
            nilai += a1 * 20
        if a2 is not None:
            bobot += 30
            nilai += a2 * 30
        if a3 is not None:
            bobot += 20
            nilai += a3 * 20
        if a4 is not None:
            bobot += 15
            nilai += a4 * 15
        skor = nilai / bobot if bobot else None
        pct_tm = (float(kemantapan_raw[key]["total_tm"] or 0) / float(kemantapan_raw[key]["total_km"]) * 100
                  if key in kemantapan_raw else None)
        provinsi_rows.append({
            "provinsi": p,
            "jalan_daerah_km": km,
            "a1_pangsa_pct": round(a1, 3) if a1 is not None else None,
            "tidak_mantap_pct": round(pct_tm, 2) if pct_tm is not None else None,
            "a2_pangsa_pct": round(a2, 3) if a2 is not None else None,
            "lahan_sawah_km2": sawah_km2,
            "a3_pangsa_pct": round(a3, 3) if a3 is not None else None,
            "kapasitas_fiskal": f_label,
            "a4_pangsa_pct": round(a4, 3) if a4 is not None else None,
            "bobot_tersedia": bobot,
            "skor_pct": round(skor, 3) if skor is not None else None,
        })
        total_skor += skor or 0

    # normalisasi ulang supaya jumlah pangsa = 100% (provinsi tanpa data salah
    # satu komponen tetap proporsional terhadap yang lain)
    for r in provinsi_rows:
        if r["skor_pct"] is not None and total_skor:
            r["pangsa_final_pct"] = round(r["skor_pct"] / total_skor * 100, 3)
            if alokasi_nasional:
                r["pagu_rp"] = round(alokasi_nasional * r["pangsa_final_pct"] / 100)
        else:
            r["pangsa_final_pct"] = None
            if alokasi_nasional:
                r["pagu_rp"] = 0

    provinsi_rows.sort(key=lambda r: -(r["pangsa_final_pct"] or 0))
    return {
        "tahun_data_jalan": "SI 2026 (tahun terbaru di tabel)",
        "alokasi_nasional_rp": alokasi_nasional,
        "provinsi": provinsi_rows,
        "komponen_belum_tersedia": _PAGU_KOMPONEN_PENDING,
        "catatan": (
            "Skor pagu provinsi PARSIAL: komponen A1 panjang jalan daerah (bobot 20), A2 panjang "
            "jalan tidak mantap (bobot 30, dari docs/docs/5_IJD 2026 - DATA.xlsx), A3 kawasan pangan "
            "(bobot 20, proksi lahan sawah ATR/BPN SK 446.1/2024 dari si_lahan_sawah_provinsi — "
            "sawah saja, bukan kawasan pangan multi-komoditas resmi PDF 14072026, karena itu satu-"
            "satunya sumber ATR/BPN nasional level provinsi yang tersedia) dan A4 kapasitas fiskal "
            "(bobot 15) dari 5 komponen dokumen 14072026 — hanya A5 Indeks Kemahalan Konstruksi yang "
            "masih kosong; pangsa dinormalisasi ulang ke bobot yang tersedia (85/100). Bukan penetapan resmi."
        ),
    }


@app.get("/api/pagu-provinsi")
def pagu_provinsi(alokasi_nasional: Optional[float] = None):
    return _pagu_provinsi(alokasi_nasional)


@app.get("/api/alokasi-2-lapis")
def alokasi_2_lapis(alokasi_nasional: float):
    """Simulasi Metode Alokasi 2 Lapis (dokumen 14072026): Lapis 1 = usulan
    peringkat 1-2 per pemda mengikuti Peringkat Nasional, kumulatif <= pagu
    provinsi; Lapis 2 = sisa pagu untuk pemda yang belum kebagian, lalu
    pengisi celah."""
    pagu = {r["provinsi"]: r.get("pagu_rp") or 0 for r in _pagu_provinsi(alokasi_nasional)["provinsi"]}

    with db_cursor() as cur:
        cur.execute(f"SELECT {_SPN_FIELDS} FROM usulan_inpres WHERE prioritas_kompetensi IS NOT NULL")
        rows = cur.fetchall()
    usulan = []
    for r in rows:
        skor = _skor_prioritas_nasional(r)["skor_total"]
        nilai = r["alokasi_usulan_kompetensi"] or r["alokasi_usulan_pemda"] or 0
        usulan.append({
            "id": r["id"], "provinsi": r["provinsi"], "pemda": r["kabupaten_kota"],
            "nama_ruas": r["nama_ruas"], "skor_total": skor, "nilai_rp": int(nilai),
        })
    usulan.sort(key=lambda x: (-x["skor_total"], x["id"]))
    for i, u in enumerate(usulan, start=1):
        u["peringkat_nasional"] = i

    # peringkat dalam pemda (kunci aturan kualifikasi Lapis 1)
    rank_pemda: dict = {}
    for u in usulan:
        key = (u["provinsi"], u["pemda"])
        rank_pemda[key] = rank_pemda.get(key, 0) + 1
        u["peringkat_pemda"] = rank_pemda[key]

    terpakai = {p: 0 for p in pagu}
    pemda_dapat = set()
    hasil = []

    # Lapis 1
    for u in usulan:
        if u["peringkat_pemda"] > 2 or not u["nilai_rp"]:
            continue
        prov = u["provinsi"]
        if terpakai.get(prov, 0) + u["nilai_rp"] <= pagu.get(prov, 0):
            terpakai[prov] = terpakai.get(prov, 0) + u["nilai_rp"]
            pemda_dapat.add((prov, u["pemda"]))
            u["lapis"] = 1
            hasil.append(u)

    # Lapis 2
    teralokasi_ids = {u["id"] for u in hasil}
    for prov in pagu:
        while True:
            sisa = pagu[prov] - terpakai.get(prov, 0)
            if sisa <= 0:
                break
            kandidat = [u for u in usulan
                        if u["provinsi"] == prov and u["id"] not in teralokasi_ids
                        and 0 < u["nilai_rp"] <= sisa]
            if not kandidat:
                break
            # prioritas pemerataan: pemda yang belum dapat alokasi dulu
            belum = [u for u in kandidat if (prov, u["pemda"]) not in pemda_dapat]
            pilih = min(belum or kandidat, key=lambda x: x["peringkat_nasional"])
            terpakai[prov] += pilih["nilai_rp"]
            pemda_dapat.add((prov, pilih["pemda"]))
            teralokasi_ids.add(pilih["id"])
            pilih["lapis"] = 2
            hasil.append(pilih)

    rekap = []
    for prov in sorted(pagu, key=lambda p: -pagu[p]):
        alloc = [u for u in hasil if u["provinsi"] == prov]
        rekap.append({
            "provinsi": prov,
            "pagu_rp": pagu[prov],
            "terpakai_rp": terpakai.get(prov, 0),
            "sisa_rp": pagu[prov] - terpakai.get(prov, 0),
            "jumlah_usulan": len(alloc),
            "lapis1": sum(1 for u in alloc if u["lapis"] == 1),
            "lapis2": sum(1 for u in alloc if u["lapis"] == 2),
        })

    return {
        "alokasi_nasional_rp": alokasi_nasional,
        "total_teralokasi_rp": sum(terpakai.values()),
        "jumlah_usulan_teralokasi": len(hasil),
        "rekap_provinsi": rekap,
        "alokasi": sorted(hasil, key=lambda x: x["peringkat_nasional"]),
        "catatan": (
            "Simulasi alokasi 2 lapis di atas pagu provinsi PARSIAL (komponen A1+A4 saja) dan "
            "Skor Prioritas Nasional perkiraan — hasil berubah saat komponen pagu/flag prioritas "
            "lain terisi. Bukan penetapan resmi."
        ),
    }


# --- Draf narasi "Output Penilaian" Bappenas per usulan, dihasilkan AI (gap
# G11). Format mengikuti sheet Output Penilaian file 2 (aspek A Prioritas-
# Strategis + aspek B Daya Ungkit, poin 0/1/2 + narasi + kesimpulan); hasil
# di-cache di tabel penilaian_bappenas_ai. SELALU berlabel draf AI. ---

# --- Aspek A "Prioritas & Nilai Strategis" (Bappenas) -- RULE-BASED, bukan
# AI lagi (docs/spec/Draf Penilaian Bappenas.md). Cocokkan usulan ke 11
# kriteria lokus yg sudah punya sumber data: 8 dari bappenas_lokus_a
# (scripts/import_bappenas_lokus_a.py) + 3 dari kawasan_tematik (PKPN/
# TRANSMIGRASI/KI_PRIORITAS, sudah diimpor utk IJD A3 — dipakai ulang di
# sini krn sheet "Kumpulan Data" baris 4/7/14-17 memang bagian Aspek A).
# BBM_1_HARGA belum ada sumber data bersih (lihat catatan di
# import_bappenas_lokus_a.py), tidak dicek. ---

BAPPENAS_KRITERIA_LABEL = {
    "LOKPRI_RPJMN": "Lokasi Prioritas (Lokpri) RPJMN 2025-2029",
    "PKPN": "Kawasan Mendukung PKPN (3T/Tertinggal)",
    "PKSN": "Pusat Kegiatan Strategis Nasional (PKSN) Perbatasan",
    "PERBATASAN": "Kecamatan Perbatasan Prioritas",
    "TRANSMIGRASI": "Kawasan Transmigrasi Prioritas",
    "SR": "Lokasi Sekolah Rakyat (SR)",
    "SEKOLAH_GARUDA": "Lokasi Sekolah Unggul Garuda (SUGB)",
    "KNMP": "Kampung Nelayan Merah Putih (KNMP)",
    "KDMP": "Koperasi Desa Merah Putih (KDMP)",
    "KI_PRIORITAS": "Kawasan Industri Prioritas (PSN/Hilirisasi/RPJMN/Dirgantara)",
    "SWASEMBADA_PANGAN_RPJMN": "Kawasan Komoditas Unggulan Swasembada Pangan RPJMN",
    "BBM_1_HARGA": "Lokasi Mendukung Distribusi BBM Satu Harga",
    "KPP_DESA": "Kawasan Perdesaan Prioritas (KPP)",
    # 3 kriteria ditambahkan 21 Jul 2026 -- disinkronkan dgn LAPORAN_ASPEK_A
    # (baris 13-15 sheet "Kumpulan Data", ditambahkan sebelumnya ke Laporan
    # Prioritas tapi kelewat disinkronkan ke sini). Label PERSIS
    # LAPORAN_ASPEK_A supaya kedua checklist (per-usulan di export Skor IJD
    # ini vs agregat per-kabupaten di Laporan Prioritas) konsisten. Sebelum
    # fix ini, SWASEMBADA_PANGAN_LOKUS SUDAH ikut kehitung di total_kriteria
    # (kriteria_cocok tidak difilter whitelist) tapi TIDAK PERNAH muncul di
    # checklist_lines (yang iterasi dict ini) -- bug tersembunyi, kriteria
    # nyumbang skor tapi tak kelihatan di centangan.
    "PERKEBUNAN": "Lokasi Kawasan Perkebunan (RPJMN)",
    "PERIKANAN": "Lokus Kelautan & Perikanan (RPJMN)",
    "SWASEMBADA_PANGAN_LOKUS": "Lokus Swasembada Pangan (RPJMN)",
}
_BAPPENAS_KAWASAN_TEMATIK_KATEGORI = ("PKPN", "TRANSMIGRASI", "KI_PRIORITAS", "PERKEBUNAN", "PERIKANAN")


def _bappenas_kode_kab(row: dict, ctx: dict = None) -> int:
    """kode_kabupaten usulan -- dipakai Aspek A & B. Prioritas wilayah_mapping
    (kabupaten_kota SITIA yg dideklarasikan pemda, otoritatif, "100%
    coverage" per build_wilayah_mapping.py) DI ATAS kode_kecamatan//1000
    (fallback) -- dibalik 23 Jul 2026 dari urutan semula. Alasan: semua 15+
    kriteria Aspek A itu granularitas Kab/Kota (lihat docstring
    _bappenas_aspek_a_lokus), jadi kode_kecamatan usulan tidak dibutuhkan
    utk resolusi kabupaten di sini -- dan JUSTRU berisiko: kalau
    kode_kecamatan usulan salah (hasil spatial-join yg keliru, mis. rute
    ke-assign ke kecamatan tetangga di kabupaten lain krn poligon BATAS
    KECAMATAN bermasalah di area itu), Aspek A/B ikut menghitung kabupaten
    yang SALAH, sampai kelihatan tercentang kriteria yg bukan milik
    kabupaten usulan itu (kasus nyata: usulan Kab. Nduga ID 241602 ter-
    assign kode_kecamatan Kec. Sawa Erma/Kab. Asmat, bikin "TOTAL CHECKLIST
    ASPEK A" di export Skor IJD keliru 6, padahal Nduga cuma 1 kriteria
    sesuai dashboard Laporan Daerah Prioritas yg SELALU pakai kode_kab asli,
    bukan lewat kode_kecamatan). ctx["kab_by_wilayah"] (sama dgn ctx IJD)
    dipakai kalau ada, supaya bulk export tidak query per baris."""
    if ctx and "kab_by_wilayah" in ctx:
        kode_kab = ctx["kab_by_wilayah"].get((row.get("provinsi"), row.get("kabupaten_kota")))
    else:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten FROM wilayah_mapping "
                "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
                (row.get("provinsi"), row.get("kabupaten_kota")),
            )
            r = cur.fetchone()
        kode_kab = r["kode_kabupaten"] if r else None
    if kode_kab:
        return kode_kab
    kode_kec = row.get("kode_kecamatan")
    return kode_kec // 1000 if kode_kec else None


def _bappenas_aspek_a_lokus(row: dict, ctx: dict = None) -> dict:
    """Cocokkan usulan ke kriteria lokus Aspek A. Return {"checklist": bool,
    "total_kriteria": int, "kriteria_cocok": [kode,...], "narasi": str}.
    ctx (opsional, dipakai bulk export) — "bappenas_lokus_by_kab"/
    "_by_prov": dict hasil batch dari bappenas_lokus_a; "kawasan_by_kab":
    dict hasil batch dari kawasan_tematik (sama dgn ctx IJD A3).

    Matching KABUPATEN/KOTA-level utk SEMUA kriteria Aspek A (bukan cuma yang
    levelnya='KABUPATEN' di tabel) -- diperbaiki 23 Jul 2026 setelah dicek
    ulang thd docs/docs/2_Analisis Prioritas untuk Bappenas dan Teknokratis
    15.7.2026.xlsx sheet "Kumpulan Data" baris 3-21 ("PENILAIAN LOKPRI"):
    KOLOM "Level Data" utk SELURUH kriteria Aspek A di situ berisi "Kab/Kota"
    / "Kab" / "Kabupaten" -- TIDAK SATU PUN "Kecamatan" -- dan
    docs/spec/Draf Penilaian Bappenas.md baris 5 eksplisit: "kalau Kab/Kota
    berarti itu kabupaten ... berdasarkan nama, jika ketemu skor 1". Sebelum
    perbaikan ini, baris bappenas_lokus_a yang level='KECAMATAN' (PERBATASAN,
    PKSN, KNMP, sebagian BBM_1_HARGA -- lihat import_bappenas_lokus_a.py,
    kode_kecamatan terisi krn resolusi nama lokasi sampai ke kecamatan) dan
    baris kawasan_tematik dgn kode_kecamatan terisi HANYA dihitung cocok
    kalau kode_kecamatan usulan PERSIS sama -- keliru, krn granularitas
    RESMI kriteria ini Kab/Kota, bukan kecamatan: usulan lain di kabupaten
    yang sama (kecamatan beda) semestinya tetap tercentang. Ini jugalah yang
    bikin Aspek A endpoint per-usulan (dipakai "TOTAL CHECKLIST ASPEK A" di
    export Skor IJD) sebelumnya BISA beda hasil dari "Laporan Daerah
    Prioritas" (LAPORAN_ASPEK_A) yang dari awal sudah kabupaten-lebar --
    sekarang keduanya konsisten satu semantik."""
    kode_kab = _bappenas_kode_kab(row, ctx)
    kode_prov = kode_kab // 100 if kode_kab else None

    kriteria_cocok = []
    if ctx and "bappenas_lokus_by_kab" in ctx:
        if kode_kab:
            for r in ctx["bappenas_lokus_by_kab"].get(kode_kab, []):
                if r["level"] in ("KABUPATEN", "KECAMATAN"):
                    kriteria_cocok.append(r["kriteria"])
        if kode_prov:
            kriteria_cocok += ctx["bappenas_lokus_by_prov"].get(kode_prov, [])
    elif kode_kab or kode_prov:
        with db_cursor() as cur:
            cur.execute(
                "SELECT DISTINCT kriteria FROM bappenas_lokus_a WHERE "
                "(level IN ('KABUPATEN','KECAMATAN') AND kode_kabupaten=%s) OR "
                "(level='PROVINSI' AND kode_provinsi=%s)",
                (kode_kab, kode_prov),
            )
            kriteria_cocok += [r["kriteria"] for r in cur.fetchall()]

    if kode_kab:
        if ctx and "kawasan_by_kab" in ctx:
            kriteria_cocok += [r["kategori"] for r in ctx["kawasan_by_kab"].get(kode_kab, [])
                                if r["kategori"] in _BAPPENAS_KAWASAN_TEMATIK_KATEGORI]
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT kategori FROM kawasan_tematik WHERE kategori = ANY(%s) "
                    "AND kode_kabupaten=%s",
                    (list(_BAPPENAS_KAWASAN_TEMATIK_KATEGORI), kode_kab),
                )
                kriteria_cocok += [r["kategori"] for r in cur.fetchall()]
    kriteria_cocok = sorted(set(kriteria_cocok))

    # Narasi Aspek A HANYA soal keanggotaan lokus prioritas nasional --
    # potensi produksi (bps_kecamatan_potensi_tematik) itu indikator EKONOMI,
    # sengaja cuma dipakai di Aspek B (_bappenas_aspek_b_ekonomi), bukan di sini.
    kriteria_label = [BAPPENAS_KRITERIA_LABEL.get(k, k) for k in kriteria_cocok]
    # Checklist eksplisit atas SELURUH kriteria di BAPPENAS_KRITERIA_LABEL
    # (bukan cuma yang cocok) -- "kolom AG jika salah satu ada maka check
    # list" (docs/spec/Draf Penilaian Bappenas.md) diminta ditampilkan
    # sebagai daftar centang/silang, plus keterangan naratif terpisah di
    # bawahnya.
    checklist_lines = [
        f"{'[v]' if kode in kriteria_cocok else '[ ]'} {label}"
        for kode, label in BAPPENAS_KRITERIA_LABEL.items()
    ]
    if kriteria_label:
        keterangan = (
            f"Usulan berada di lokasi yang termasuk {len(kriteria_label)} kriteria prioritas nasional: "
            + "; ".join(kriteria_label) + "."
        )
    else:
        keterangan = "Usulan tidak terindikasi berada di lokasi kriteria prioritas nasional manapun dari data yang tersedia."
    narasi = "\n".join(checklist_lines) + "\n\nKeterangan: " + keterangan

    return {
        "checklist": len(kriteria_cocok) > 0,
        "total_kriteria": len(kriteria_cocok),
        "kriteria_cocok": kriteria_cocok,
        "checklist_lines": checklist_lines,
        "keterangan": keterangan,
        "narasi": narasi,
    }


# --- Aspek B "Daya Ungkit Ekonomi & Kinerja Sektoral" (Bappenas) -- RULE-BASED
# juga, sama seperti Aspek A (docs/spec/Draf Penilaian Bappenas.md, minta baca
# baris 20-43 sheet Kumpulan Data, bagian "PENILAIAN RUAS"). 9 indikator yang
# sudah punya sumber data di aplikasi ini dicek; sisanya (Tata Guna Lahan,
# Indeks Penanaman, SHP Jaringan Jalan/Simpul Transportasi, KP2B/LP2B,
# Penuntasan Koridor OneDrive) belum ada sumber bersih -- tidak dicek. ---

BAPPENAS_ASPEK_B_INDIKATOR_LABEL = {
    "PENDUDUK": "Jumlah penduduk kecamatan (baris 20)",
    "SWASEMBADA_PANGAN_LOKUS": "Lokus Swasembada Pangan (baris 23)",
    "PERKEBUNAN": "Kawasan Perkebunan (baris 24)",
    "PERIKANAN": "Kawasan Kelautan & Perikanan (baris 22)",
    "PRODUKSI_PERTANIAN": "Produksi Padi/Jagung (baris 25)",
    "PRODUKSI_PERKEBUNAN": "Produksi Kelapa Sawit/Kelapa/Tebu/Karet (baris 26)",
    "PRODUKSI_PETERNAKAN": "Produktivitas Peternakan (baris 27)",
    "PRODUKSI_PERIKANAN": "Produktivitas Perikanan tangkap (baris 28)",
    "LBS": "Luas Lahan Baku Sawah (LBS) 2024 (baris 31)",
    "INDEKS_PENANAMAN": "Indeks Penanaman (IP) (baris 32)",
    "KI_PRIORITAS": "Konektivitas Kawasan Industri/KEK (baris 33-36)",
    "JARINGAN_JALAN": "Konektivitas Jaringan Jalan (baris 38)",
    "SIMPUL_TRANSPORTASI": "Konektivitas Simpul Transportasi (baris 39)",
    "KEMANTAPAN_JALAN": "Kemantapan Jalan IJD (baris 40)",
    "KENDARAAN": "Jumlah Kendaraan kecamatan (baris 41)",
    "KEBERLANJUTAN_IJD": "Keberlanjutan Kegiatan IJD (baris 42)",
    "PENUNTASAN_KORIDOR": "Penuntasan Koridor (baris 43)",
}


def _bappenas_aspek_b_ekonomi(row: dict, ctx: dict = None) -> dict:
    """12 indikator Daya Ungkit Ekonomi & Kinerja Sektoral yg sudah punya
    sumber data. Return {"checklist": bool, "total_indikator": int,
    "indikator_ada": [kode,...], "narasi": str}. ctx (opsional, bulk export)
    — reuse "kawasan_by_kab"/"bappenas_lokus_by_kab" dari Aspek A,
    "kepadatan_by_kec" (sama dgn ctx IJD C/A3 — kalau sudah di-extend
    dgn jumlah_penduduk/kendaraan_total/kolom bps_* di caller),
    "potensi_produksi_by_kec" (angka produksi riil dari
    bps_kecamatan_potensi_tematik, dipakai memperkonkret keterangan --
    checklist indikator PRODUKSI_* tetap dari flag ada/tidak di
    kepadatan_by_kec, bukan dari sini) dan "kemantapan_kab_set" (set
    kode_kab yg punya baris Kab./Kota)."""
    kode_kec = row.get("kode_kecamatan")
    kode_kab = _bappenas_kode_kab(row, ctx)

    indikator = []
    penduduk_n = kendaraan_n = None

    # baris 22/24/33-36: kawasan_tematik
    if kode_kab:
        if ctx and "kawasan_by_kab" in ctx:
            indikator += [r["kategori"] for r in ctx["kawasan_by_kab"].get(kode_kab, [])
                          if r["kategori"] in ("PERKEBUNAN", "PERIKANAN", "KI_PRIORITAS")
                          and (r["kode_kecamatan"] is None or r["kode_kecamatan"] == kode_kec)]
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT kategori FROM kawasan_tematik WHERE kategori IN "
                    "('PERKEBUNAN','PERIKANAN','KI_PRIORITAS') AND kode_kabupaten=%s "
                    "AND (kode_kecamatan IS NULL OR kode_kecamatan=%s)",
                    (kode_kab, kode_kec),
                )
                indikator += [r["kategori"] for r in cur.fetchall()]

    # baris 23: bappenas_lokus_a SWASEMBADA_PANGAN_LOKUS
    if kode_kab:
        if ctx and "bappenas_lokus_by_kab" in ctx:
            if any(r["kriteria"] == "SWASEMBADA_PANGAN_LOKUS" for r in ctx["bappenas_lokus_by_kab"].get(kode_kab, [])):
                indikator.append("SWASEMBADA_PANGAN_LOKUS")
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM bappenas_lokus_a WHERE kriteria='SWASEMBADA_PANGAN_LOKUS' "
                    "AND kode_kabupaten=%s LIMIT 1",
                    (kode_kab,),
                )
                if cur.fetchone():
                    indikator.append("SWASEMBADA_PANGAN_LOKUS")

    # baris 20/25-28/40: kecamatan_data_turunan + bps_kecamatan_potensi_tematik
    if kode_kec:
        if ctx and "kepadatan_by_kec" in ctx:
            kdt = ctx["kepadatan_by_kec"].get(kode_kec)
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT jumlah_penduduk, kendaraan_total, potensi_pertanian, potensi_perkebunan, "
                    "potensi_peternakan, potensi_perikanan FROM kecamatan_data_turunan "
                    "WHERE kode_kecamatan=%s ORDER BY tahun DESC LIMIT 1",
                    (kode_kec,),
                )
                kdt = cur.fetchone()
        if kdt:
            penduduk_n = kdt.get("jumlah_penduduk")
            kendaraan_n = kdt.get("kendaraan_total")
            if penduduk_n:
                indikator.append("PENDUDUK")
            if kendaraan_n:
                indikator.append("KENDARAAN")
            if kdt.get("potensi_pertanian"):
                indikator.append("PRODUKSI_PERTANIAN")
            if kdt.get("potensi_perkebunan"):
                indikator.append("PRODUKSI_PERKEBUNAN")
            if kdt.get("potensi_peternakan"):
                indikator.append("PRODUKSI_PETERNAKAN")
            if kdt.get("potensi_perikanan"):
                indikator.append("PRODUKSI_PERIKANAN")

    # Angka produksi riil (bukan sekadar flag ada/tidak di atas) --
    # bps_kecamatan_potensi_tematik, dipakai utk memperkonkret keterangan di
    # bawah (bukan komponen checklist tambahan; checklist tetap dari flag
    # potensi_* kecamatan_data_turunan supaya tidak dobel-hitung).
    produksi = None
    if kode_kec:
        if ctx and "potensi_produksi_by_kec" in ctx:
            produksi = ctx["potensi_produksi_by_kec"].get(kode_kec)
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT pertanian_produksi_ton, perkebunan_produksi_ton, "
                    "peternakan_produksi_daging_kg, peternakan_produksi_telur_kg, "
                    "perikanan_produksi_ton FROM bps_kecamatan_potensi_tematik "
                    "WHERE kode_kecamatan=%s ORDER BY tahun DESC LIMIT 1",
                    (kode_kec,),
                )
                produksi = cur.fetchone()

    # baris 39: kemantapan_ijd_2026 (level kab/kota)
    if kode_kab:
        if ctx and "kemantapan_kab_set" in ctx:
            if kode_kab in ctx["kemantapan_kab_set"]:
                indikator.append("KEMANTAPAN_JALAN")
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT mantap_pct FROM kemantapan_ijd_2026 WHERE kode_wilayah=%s "
                    "AND jenis_adm IN ('Kab.','Kota') LIMIT 1",
                    (kode_kab,),
                )
                if cur.fetchone():
                    indikator.append("KEMANTAPAN_JALAN")

    # baris 31/32: bps_kabupaten_indeks_penanaman (LBS & IP, level kabupaten)
    # -- sumber SAMA dgn _npr_build_lbs/_npr_build_ip (NPR Skor Intensitas),
    # ditambah 23 Jul 2026 setelah dicek Kumpulan Data baris 24-43 ("PENILAIAN
    # RUAS") ternyata belum semua ke-checklist di sini.
    if kode_kab:
        if ctx and "indeks_penanaman_by_kab" in ctx:
            if kode_kab in ctx["indeks_penanaman_by_kab"]:
                indikator.append("INDEKS_PENANAMAN")
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM bps_kabupaten_indeks_penanaman WHERE kode_kab=%s "
                    "AND indeks_penanaman_pct IS NOT NULL LIMIT 1", (f"{kode_kab:04d}",),
                )
                if cur.fetchone():
                    indikator.append("INDEKS_PENANAMAN")
        if ctx and "lbs_by_kab" in ctx:
            if kode_kab in ctx["lbs_by_kab"]:
                indikator.append("LBS")
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM bps_kabupaten_indeks_penanaman WHERE kode_kab=%s "
                    "AND lahan_baku_sawah_ha IS NOT NULL AND lahan_baku_sawah_ha > 0 LIMIT 1", (f"{kode_kab:04d}",),
                )
                if cur.fetchone():
                    indikator.append("LBS")

    # baris 38/39: konektivitas jaringan jalan & simpul transportasi -- sumber
    # SAMA dgn NPR Skor Cakupan (_npr_skor_cakupan), ctx-nya di sini reuse
    # dari _npr_bulk_ctx (dioper caller lewat ctx["jaringan_jalan_by_kab"]/
    # "simpul_by_kab"/"spasial_terhubung_by_usulan"), ditambah 23 Jul 2026.
    if kode_kab:
        if ctx and "jaringan_jalan_by_kab" in ctx:
            jj = ctx["jaringan_jalan_by_kab"].get(kode_kab)
            jalan_daerah = bool(jj and jj.get("ada_jalan_daerah"))
            jalan_nasional = bool(jj and jj.get("ada_jalan_nasional"))
            jalan_spasial = bool(ctx.get("spasial_terhubung_by_usulan", {}).get(row.get("id"), False))
        else:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT ada_jalan_daerah, ada_jalan_nasional FROM konektivitas_jaringan_jalan "
                    "WHERE kode_kabupaten=%s", (kode_kab,),
                )
                jj = cur.fetchone()
            jalan_daerah = bool(jj and jj["ada_jalan_daerah"])
            jalan_nasional = bool(jj and jj["ada_jalan_nasional"])
            jalan_spasial = False
            if row.get("id"):
                with db_cursor() as cur:
                    cur.execute("SELECT terhubung FROM usulan_konektivitas_jalan WHERE usulan_id=%s", (row["id"],))
                    r = cur.fetchone()
                    jalan_spasial = bool(r["terhubung"]) if r else False
        if jalan_daerah or jalan_nasional or jalan_spasial:
            indikator.append("JARINGAN_JALAN")

        if ctx and "simpul_by_kab" in ctx:
            simpul_jenis = ctx["simpul_by_kab"].get(kode_kab, set())
        else:
            with db_cursor() as cur:
                cur.execute("SELECT DISTINCT jenis FROM simpul_transportasi WHERE kode_kabupaten=%s", (kode_kab,))
                simpul_jenis = {r["jenis"] for r in cur.fetchall()}
        if simpul_jenis & {"PELABUHAN_NASIONAL", "PELABUHAN_PENYEBERANGAN"}:
            indikator.append("SIMPUL_TRANSPORTASI")

    # baris 42: keberlanjutan IJD (flag resmi kompetensi atau pencocokan DPP 2025)
    if (row.get("penuntasan_ijd_kompetensi") or "").strip().upper() == "YA" or row.get("lanjutan_ijd_2025"):
        indikator.append("KEBERLANJUTAN_IJD")

    # baris 43: penuntasan koridor -- row-level, sama sumber dgn NPR Skor
    # Cakupan PENUNTASAN_KORIDOR (biner murni dari kode_koridor terisi).
    if (row.get("kode_koridor") or "").strip():
        indikator.append("PENUNTASAN_KORIDOR")

    indikator = sorted(set(indikator))
    indikator_label = [BAPPENAS_ASPEK_B_INDIKATOR_LABEL.get(k, k) for k in indikator]
    # Checklist eksplisit atas SELURUH 12 indikator (bukan cuma yang ada),
    # sama pola dengan Aspek A -- lihat _bappenas_aspek_a_lokus.
    checklist_lines = [
        f"{'[v]' if kode in indikator else '[ ]'} {label}"
        for kode, label in BAPPENAS_ASPEK_B_INDIKATOR_LABEL.items()
    ]

    keterangan_parts = []
    if indikator_label:
        keterangan_parts.append(
            f"Ditemukan {len(indikator_label)} indikator daya ungkit ekonomi/sektoral yang didukung data: "
            + "; ".join(indikator_label) + "."
        )
    else:
        keterangan_parts.append("Belum ada indikator daya ungkit ekonomi/sektoral yang didukung data untuk lokasi usulan ini.")
    if penduduk_n:
        keterangan_parts.append(f"Jumlah penduduk kecamatan: {penduduk_n:,} jiwa.".replace(",", "."))
    if kendaraan_n:
        keterangan_parts.append(f"Jumlah kendaraan kecamatan: {kendaraan_n:,} unit.".replace(",", "."))
    if produksi:
        def _fmt(n):
            return f"{n:,.0f}".replace(",", ".")
        if produksi.get("pertanian_produksi_ton"):
            keterangan_parts.append(f"Produksi padi & jagung kecamatan: {_fmt(produksi['pertanian_produksi_ton'])} ton.")
        if produksi.get("perkebunan_produksi_ton"):
            keterangan_parts.append(
                f"Produksi perkebunan kecamatan (agregat seluruh jenis tanaman perkebunan rakyat): "
                f"{_fmt(produksi['perkebunan_produksi_ton'])} ton."
            )
        if produksi.get("peternakan_produksi_daging_kg"):
            keterangan_parts.append(f"Produksi daging ternak kecamatan: {_fmt(produksi['peternakan_produksi_daging_kg'])} kg.")
        if produksi.get("peternakan_produksi_telur_kg"):
            keterangan_parts.append(f"Produksi telur kecamatan: {_fmt(produksi['peternakan_produksi_telur_kg'])} kg.")
        if produksi.get("perikanan_produksi_ton"):
            keterangan_parts.append(f"Produksi perikanan tangkap kecamatan: {_fmt(produksi['perikanan_produksi_ton'])} ton.")
    keterangan = " ".join(keterangan_parts)
    narasi = "\n".join(checklist_lines) + "\n\nKeterangan: " + keterangan

    return {
        "checklist": len(indikator) > 0,
        "total_indikator": len(indikator),
        "indikator_ada": indikator,
        "checklist_lines": checklist_lines,
        "keterangan": keterangan,
        "narasi": narasi,
    }


# --- NPR (Nilai Prioritas Ruas) -- metodologi ALTERNATIF, sumber
# UTAMA sheet "Pembobotan Ruas" di
# `docs/docs/2_Analisis Prioritas untuk Bappenas dan Teknokratis
# 15.7.2026.xlsx` (bobot & daftar item RESMI, ditemukan 21 Jul 2026 --
# sheet ini baru muncul di file, sebelumnya cuma ada contoh ilustratif di
# `Metodologi Penilaian skala prioritas Ruas.docx` yang jadi basis draf
# implementasi PERTAMA -- SUDAH DIROMBAK mengikuti sheet resmi ini, lihat
# docs/kajian_metodologi_skala_prioritas_ruas.md). BELUM policy final --
# endpoint TERPISAH dari /ijd-score (A-E), tidak menggantikannya. Bobot
# disimpan sbg konstanta Python (bukan tabel rules-as-data spt
# ijd_scoring_rules) krn metodologi ini belum diadopsi -- migrasi ke tabel
# kalau/ketika resmi.
#
# SI (Skor Intensitas, bobot 70% NPR): 9 parameter, skala 0-100 per
# parameter via KELAS NASIONAL DINAMIS 4-tingkat (100/75/50/25 -- sheet
# resmi mencatat "Dibagi menjadi 4 kelas" utk item pertama tiap seksi,
# diterapkan seragam ke semua parameter numerik SI, BEDA dari draf awal yg
# pakai 5-kuintil ilustratif docx). SEMUA 9 parameter kini AKTIF (Padi&
# Jagung, Peternakan, Perikanan yg sebelumnya "belum tersedia" di draf
# pertama, ternyata memang bagian resmi & datanya sudah ada di
# bps_kecamatan_potensi_tematik).
#
# SC (Skor Cakupan, bobot 30% NPR): 7 kategori (2 tunggal + 4 sub KI/KEK +
# 2 dari eksistensi row-level usulan) -- SEMUA reuse data yang SUDAH ada
# (kawasan_tematik/bappenas_lokus_a/konektivitas_jaringan_jalan/
# simpul_transportasi/status_koridor_balai/lanjutan_ijd_2025), berbeda
# total dari draf pertama yang pakai kategori ilustratif (Bandara/KEK/
# Pariwisata/PSN-umum) yang sebagian besar genuinely tak ada sumbernya.

NPR_BOBOT_SI_SC = {"SI": 0.7, "SC": 0.3}

_npr_kelas_cache: dict = {}  # {cache_key: (value_map, (vmin,vmax))} -- sekali per proses, restart server utk refresh (pola sama dgn _map_layer_geojson_cache)


def _npr_kelas_dinamis(cache_key: str, kode, builder) -> tuple:
    """4-kelas (100/75/50/25) via RENTANG MIN-MAX linier -- BUKAN kuantil
    distribusi (metode lama, diganti 21 Jul 2026 setelah user tunjukkan
    contoh konkret di kolom J sheet "Pembobotan Ruas": lebar_kelas =
    (max-min)/4, lalu 4 rentang non-overlapping [min, min+lebar],
    (min+lebar, min+2*lebar], (min+2*lebar, min+3*lebar], (min+3*lebar,
    max] -> skor 25/50/75/100. Contoh sheet: min=10.000, max=1.500.000
    (asumsi dari tabel usulan_inpres) -> lebar=372.500; nilai 250.000 jatuh
    di rentang pertama -> skor 25. BEDA dari kuantil (yang bikin ~jumlah
    kabupaten sama tiap kelas, tapi lebar rentang nilai bisa timpang) --
    min-max bikin lebar rentang SAMA tiap kelas, tapi jumlah kabupaten per
    kelas bisa timpang kalau distribusinya skewed (wajar utk data begini,
    apa adanya sesuai kerangka sheet, bukan bug).

    `builder` (callable tanpa argumen) dipanggil SEKALI saja per cache_key
    lalu di-cache modul-level. Return (nilai_mentah, skor) atau (None,
    None) kalau `kode` tidak py data atau titik data nasionalnya <2 (min==
    max, rentang tidak bisa dibagi)."""
    if cache_key not in _npr_kelas_cache:
        value_map = builder()
        if len(value_map) >= 2:
            vmin, vmax = min(value_map.values()), max(value_map.values())
            if vmax <= vmin:
                vmin = vmax = None
        else:
            vmin = vmax = None
        _npr_kelas_cache[cache_key] = (value_map, (vmin, vmax))
    value_map, (vmin, vmax) = _npr_kelas_cache[cache_key]
    nilai = value_map.get(kode)
    if nilai is None or vmin is None:
        return None, None
    lebar = (vmax - vmin) / 4
    if nilai <= vmin + lebar:
        skor = 25
    elif nilai <= vmin + 2 * lebar:
        skor = 50
    elif nilai <= vmin + 3 * lebar:
        skor = 75
    else:
        skor = 100
    return nilai, skor


def _npr_build_penduduk_kecamatan():
    with db_cursor() as cur:
        cur.execute("SELECT kode_kecamatan, jumlah_penduduk FROM penduduk_kecamatan WHERE jumlah_penduduk IS NOT NULL")
        return {r["kode_kecamatan"]: float(r["jumlah_penduduk"]) for r in cur.fetchall()}


def _npr_build_penduduk_kabupaten():
    # Varian KABUPATEN (total penduduk seluruh kecamatan) dari
    # _npr_build_penduduk_kecamatan -- dipakai Aspek B Laporan Prioritas
    # (agregat per kabupaten, beda basis dari NPR yang per-usulan/
    # kecamatan) supaya "Jumlah Penduduk" kabupaten py makna yg jelas
    # (total, bukan penduduk 1 kecamatan usulan tertentu).
    with db_cursor() as cur:
        cur.execute(
            "SELECT kode_kabupaten, SUM(jumlah_penduduk) v FROM penduduk_kecamatan "
            "WHERE jumlah_penduduk IS NOT NULL GROUP BY kode_kabupaten"
        )
        return {int(r["kode_kabupaten"]): float(r["v"]) for r in cur.fetchall()}


def _npr_build_kab_sum(kolom):
    """Factory: sum kolom produksi (bps_kecamatan_potensi_tematik) per
    kabupaten -- dipakai Padi&Jagung (pertanian_produksi_ton) dan
    Perkebunan (perkebunan_produksi_ton)."""
    def builder():
        with db_cursor() as cur:
            cur.execute(
                f"SELECT kode_kab, SUM({kolom}) v FROM bps_kecamatan_potensi_tematik "
                f"WHERE {kolom} IS NOT NULL GROUP BY kode_kab HAVING SUM({kolom}) > 0"
            )
            return {int(r["kode_kab"]): float(r["v"]) for r in cur.fetchall()}
    return builder


def _npr_build_peternakan():
    # Produktivitas Peternakan (Sapi/unggas/kambing/telur) -- daging+telur
    # digabung jadi satu angka kg (sumbernya sendiri sudah gabungan per
    # jenis produk, bukan per jenis hewan, lihat schema_bps_potensi_tematik.sql).
    with db_cursor() as cur:
        cur.execute(
            "SELECT kode_kab, SUM(COALESCE(peternakan_produksi_daging_kg,0) + "
            "COALESCE(peternakan_produksi_telur_kg,0)) v FROM bps_kecamatan_potensi_tematik "
            "WHERE peternakan_produksi_daging_kg IS NOT NULL OR peternakan_produksi_telur_kg IS NOT NULL "
            "GROUP BY kode_kab HAVING SUM(COALESCE(peternakan_produksi_daging_kg,0) + "
            "COALESCE(peternakan_produksi_telur_kg,0)) > 0"
        )
        return {int(r["kode_kab"]): float(r["v"]) for r in cur.fetchall()}


def _npr_build_padi_jagung_provinsi():
    """Fallback PROVINSI utk NPR PADI_JAGUNG (bps_kecamatan_potensi_tematik
    tidak py baris utk kabupaten usulan) -- si_padi_jagung_provinsi, dari
    BPS "Statistik Indonesia 2026" Tabel 5.1.2 (Padi) + 5.1.4 (Jagung),
    diisi scripts/extract_statistik_indonesia.py. Kode 0 ("Indonesia" total)
    dibuang -- bukan wilayah asli."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT kode_provinsi, total_ton FROM si_padi_jagung_provinsi "
            "WHERE total_ton IS NOT NULL AND kode_provinsi > 0"
        )
        return {int(r["kode_provinsi"]): float(r["total_ton"]) for r in cur.fetchall()}


def _npr_build_perikanan_provinsi():
    """Fallback PROVINSI utk NPR PERIKANAN -- si_perikanan_tangkap_provinsi
    (Statistik Indonesia 2026 Tabel 5.6.1, "Tangkap Darat & Laut" -- sama
    cakupan dgn label parameter ini)."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT kode_provinsi, volume_ton FROM si_perikanan_tangkap_provinsi "
            "WHERE volume_ton IS NOT NULL AND kode_provinsi > 0"
        )
        return {int(r["kode_provinsi"]): float(r["volume_ton"]) for r in cur.fetchall()}


# Fallback PROVINSI dipakai _npr_skor_intensitas() saat builder kabupaten
# tidak punya nilai utk kode_kab usulan -- lihat docs/MEMORY.md soal kenapa
# fallback ini TIDAK ikut dicampur ke dict builder kabupaten (min-max
# nasionalnya beda skala, provinsi vs kabupaten). PETERNAKAN sengaja tidak
# ada entri di sini (belum diekstrak, lihat schema_si_produksi_provinsi.sql).
_NPR_SI_PROVINSI_FALLBACK = {
    "PADI_JAGUNG": _npr_build_padi_jagung_provinsi,
    "PERIKANAN": _npr_build_perikanan_provinsi,
}


def _npr_build_ip():
    with db_cursor() as cur:
        cur.execute(
            "SELECT kode_kab, indeks_penanaman_pct FROM bps_kabupaten_indeks_penanaman "
            "WHERE indeks_penanaman_pct IS NOT NULL ORDER BY tahun DESC"
        )
        out = {}
        for r in cur.fetchall():
            out.setdefault(int(r["kode_kab"]), float(r["indeks_penanaman_pct"]))  # tahun terbaru menang
        return out


def _npr_build_lbs():
    with db_cursor() as cur:
        cur.execute(
            "SELECT kode_kab, lahan_baku_sawah_ha FROM bps_kabupaten_indeks_penanaman "
            "WHERE lahan_baku_sawah_ha IS NOT NULL AND lahan_baku_sawah_ha > 0 ORDER BY tahun DESC"
        )
        out = {}
        for r in cur.fetchall():
            out.setdefault(int(r["kode_kab"]), float(r["lahan_baku_sawah_ha"]))
        return out


def _npr_build_kemantapan():
    with db_cursor() as cur:
        cur.execute(
            "SELECT kode_wilayah, mantap_pct FROM kemantapan_ijd_2026 "
            "WHERE jenis_adm IN ('Kab.','Kota') AND mantap_pct IS NOT NULL"
        )
        return {int(r["kode_wilayah"]): float(r["mantap_pct"]) for r in cur.fetchall()}


def _npr_build_kendaraan():
    with db_cursor() as cur:
        cur.execute("SELECT kode_kab, jumlah FROM bps_kabupaten_kendaraan WHERE jumlah IS NOT NULL ORDER BY tahun DESC")
        out = {}
        for r in cur.fetchall():
            out.setdefault(int(r["kode_kab"]), float(r["jumlah"]))
        return out


# (kode, label, bobot_maks, basis "kecamatan"/"kabupaten", builder, satuan)
# -- bobot PERSIS sheet "Pembobotan Ruas" (jumlah = 100, skala internal SI).
_NPR_SI_DEF = [
    ("PENDUDUK", "Jumlah Penduduk", 5, "kecamatan", _npr_build_penduduk_kecamatan, "jiwa"),
    ("PADI_JAGUNG", "Produksi Padi & Jagung", 15, "kabupaten", _npr_build_kab_sum("pertanian_produksi_ton"), "ton"),
    ("PERKEBUNAN", "Produksi Kelapa Sawit/Kelapa/Tebu/Karet", 15, "kabupaten", _npr_build_kab_sum("perkebunan_produksi_ton"), "ton"),
    ("PETERNAKAN", "Produktivitas Peternakan (Sapi/Unggas/Kambing, dst.)", 15, "kabupaten", _npr_build_peternakan, "kg"),
    ("PERIKANAN", "Produktivitas Perikanan (Tangkap Darat & Laut)", 15, "kabupaten", _npr_build_kab_sum("perikanan_produksi_ton"), "ton"),
    ("IP", "Indeks Penanaman (IP)", 5, "kabupaten", _npr_build_ip, "%"),
    ("KEMANTAPAN_JALAN", "Kemantapan Jalan (IJD)", 10, "kabupaten", _npr_build_kemantapan, "%"),
    ("JUMLAH_KENDARAAN", "Jumlah Kendaraan", 10, "kabupaten", _npr_build_kendaraan, "unit"),
    ("LBS", "Luas Lahan Baku Sawah (LBS) 2024", 10, "kabupaten", _npr_build_lbs, "ha"),
]


def _npr_skor_intensitas(row: dict, kode_kab: int) -> dict:
    komponen = []
    skor_tertimbang = 0.0
    bobot_tersedia = 0.0
    kode_kec = row.get("kode_kecamatan")
    for kode, label, bobot, basis, builder, satuan in _NPR_SI_DEF:
        target = kode_kec if basis == "kecamatan" else kode_kab
        nilai_raw, skor = (_npr_kelas_dinamis(kode, target, builder) if target else (None, None))
        proksi_provinsi = False
        if skor is None and kode in _NPR_SI_PROVINSI_FALLBACK and kode_kab:
            # Fallback PROVINSI (Statistik Indonesia 2026) saat kabupaten
            # usulan tidak punya baris di bps_kecamatan_potensi_tematik --
            # cache_key & min-max TERPISAH dari basis kabupaten di atas
            # (skala provinsi jauh lebih besar, tidak boleh dicampur ke
            # rentang min-max nasional kabupaten, lihat docs/MEMORY.md).
            nilai_raw, skor = _npr_kelas_dinamis(
                f"{kode}_PROV", kode_kab // 100, _NPR_SI_PROVINSI_FALLBACK[kode])
            proksi_provinsi = skor is not None
        if skor is not None:
            keterangan = (f"{label} {basis} ini: {nilai_raw:,.1f} {satuan} "
                          "(kelas nasional dinamis, 4 kelas: 100/75/50/25).").replace(",", ".")
            if proksi_provinsi:
                keterangan = (f"{label} PROKSI PROVINSI (kabupaten ini tidak punya data): "
                              f"{nilai_raw:,.1f} {satuan} (kelas nasional provinsi, "
                              "4 kelas: 100/75/50/25).").replace(",", ".")
            komponen.append({
                "kode": kode, "label": label, "bobot_maks": bobot, "tersedia": True,
                "nilai": skor, "kontribusi": round(skor / 100 * bobot, 2),
                "keterangan": keterangan,
            })
            skor_tertimbang += skor / 100 * bobot
            bobot_tersedia += bobot
        else:
            komponen.append({"kode": kode, "label": label, "bobot_maks": bobot, "tersedia": False,
                              "keterangan": f"Data {label.lower()} tidak ditemukan untuk {basis} ini."})
    # skor_ternormalisasi_100 = skor_tertimbang APA ADANYA (bukan direnormalisasi
    # thd bobot_tersedia lagi -- perubahan 22 Jul 2026 atas permintaan eksplisit
    # user). Karena total bobot_maks seluruh 9 indikator sudah = 100, indikator
    # yang datanya tidak tersedia kini efektif MENYUMBANG 0 ke skor, bukan
    # dikecualikan dari pembagi -- BEDA dari pola "normalisasi thd bobot
    # tersedia" yang masih dipakai skor IJD A-E (_ijd_score_bulk_rows dkk.,
    # lihat CLAUDE.md) dan sebelumnya juga dipakai di sini.
    skor_100 = round(skor_tertimbang, 1) if bobot_tersedia else None
    return {"komponen": komponen, "skor_tertimbang": round(skor_tertimbang, 2),
            "bobot_tersedia": bobot_tersedia, "skor_ternormalisasi_100": skor_100}


# sumber_sheet asli (kawasan_tematik) -> sub-kategori KI/KEK -- sama pola
# dgn _KI_SHEET_TO_KODE di seksi Laporan Prioritas (duplikasi sengaja,
# scorer ini self-contained -- lihat konvensi di CLAUDE.md/skill
# ijd-scoring-parameter).
_NPR_KI_SHEET_TO_KODE = {
    "Lokus KI PSN IUKI Sudah Terbit": "KI_PSN_IUKI",
    "Lokus PKPN KI Prioritas RPJMN": "KI_PRIO_RPJMN",
    "Lokus PKPN KI Hilirisasi": "KI_HILIRISASI",
    "Lokus PKPN KI Dirgantara": "KI_DIRGANTARA",
}

# (kode, label, bobot_maks) -- bobot PERSIS sheet "Pembobotan Ruas" (jumlah
# = 100, skala internal SC). KEBERLANJUTAN_IJD/PENUNTASAN_KORIDOR ditangani
# khusus di _npr_skor_cakupan (row-level, bukan lookup kabupaten).
_NPR_SC_DEF = [
    ("KNMP_PERIKANAN", "Lokus Kelautan & Perikanan (KNMP)", 20),
    ("SWASEMBADA_PANGAN", "Lokus Swasembada Pangan", 20),
    ("KI_PSN_IUKI", "Konektivitas KI/KEK - KI PSN IUKI", 3),
    ("KI_PRIO_RPJMN", "Konektivitas KI/KEK - KI Prio RPJMN", 3),
    ("KI_HILIRISASI", "Konektivitas KI/KEK - KI Hilirisasi", 2),
    ("KI_DIRGANTARA", "Konektivitas KI/KEK - KI Dirgantara", 2),
    ("JARINGAN_JALAN", "Konektivitas Jaringan Jalan", 15),
    ("SIMPUL_TRANSPORTASI", "Konektivitas Simpul Transportasi", 10),
    ("KEBERLANJUTAN_IJD", "Keberlanjutan IJD", 10),
    ("PENUNTASAN_KORIDOR", "Penuntasan Koridor", 15),
]


def _npr_kelas_dari_hitung(matched: int, total: int) -> int:
    """4-kelas (100/75/50/25) dari rasio "jumlah sinyal cocok / total sinyal
    yg didefinisikan utk kategori itu" -- request user 21 Jul 2026: catatan
    sel E10/E22 sheet "Pembobotan Ruas" ("Dibagi menjadi 4 kelas") adalah
    MERGED CELL yg mencakup SELURUH baris di kedua tabel (SI & SC), bukan
    cuma baris pertama -- jadi Skor Cakupan JUGA harus 4-kelas, bukan biner
    ada/tidak spt draf sebelumnya. Kategori dgn total=1 (tak py sub-sinyal
    terpisah) otomatis cuma 2 nilai efektif (100/0), krn ratio cuma bisa 0
    atau 1 -- itu bawaan strukturnya, bukan bug."""
    if total <= 0:
        return 0
    ratio = matched / total
    if ratio >= 1:
        return 100
    if ratio >= 0.5:
        return 75
    if ratio > 0:
        return 50
    return 0


def _npr_skor_cakupan(row: dict, kode_kab: int, ctx: dict = None) -> dict:
    # Sinyal MENTAH (bukan hasil OR/union langsung) per kategori, supaya
    # bisa dihitung jumlah cocok utk _npr_kelas_dari_hitung -- BEDA dari
    # draf sebelumnya yang langsung OR-kan jadi satu boolean "ada".
    kawasan_kategori, ki_sheet_set, lokus_kriteria = set(), set(), set()
    jalan_daerah = jalan_nasional = jalan_spasial = False
    simpul_jenis = set()
    if kode_kab:
        if ctx and "kawasan_by_kab" in ctx:
            kawasan_rows = ctx["kawasan_by_kab"].get(kode_kab, [])
            lokus_kriteria = set(ctx["lokus_by_kab"].get(kode_kab, ())) | set(ctx["lokus_by_prov"].get(kode_kab // 100, ()))
            jj = ctx["jaringan_jalan_by_kab"].get(kode_kab)
            if jj:
                jalan_daerah, jalan_nasional = bool(jj.get("ada_jalan_daerah")), bool(jj.get("ada_jalan_nasional"))
            simpul_jenis = ctx["simpul_by_kab"].get(kode_kab, set())
            jalan_spasial = ctx["spasial_terhubung_by_usulan"].get(row.get("id"), False)
        else:
            with db_cursor() as cur:
                cur.execute("SELECT DISTINCT kategori, sumber_sheet FROM kawasan_tematik WHERE kode_kabupaten = %s", (kode_kab,))
                kawasan_rows = cur.fetchall()
                # level='PROVINSI' saja yang boleh match by kode_provinsi --
                # baris KECAMATAN/KABUPATEN kadang ikut menyimpan kode_provinsi
                # sbg field denormalisasi (bukan penanda "berlaku se-provinsi"),
                # OR polos di sini sempat salah cocok ke kabupaten lain dlm
                # provinsi yang sama (bug ditemukan 21 Jul 2026 lewat crosscheck
                # thd hasil ctx-batched _npr_bulk_ctx yang levelnya sudah benar).
                cur.execute(
                    "SELECT DISTINCT kriteria FROM bappenas_lokus_a WHERE kode_kabupaten = %s "
                    "OR (kode_provinsi = %s AND level = 'PROVINSI')", (kode_kab, kode_kab // 100),
                )
                lokus_kriteria = {r["kriteria"] for r in cur.fetchall()}
                cur.execute(
                    "SELECT ada_jalan_daerah, ada_jalan_nasional FROM konektivitas_jaringan_jalan "
                    "WHERE kode_kabupaten = %s", (kode_kab,),
                )
                jj = cur.fetchone()
                if jj:
                    jalan_daerah, jalan_nasional = bool(jj["ada_jalan_daerah"]), bool(jj["ada_jalan_nasional"])
                cur.execute("SELECT DISTINCT jenis FROM simpul_transportasi WHERE kode_kabupaten = %s", (kode_kab,))
                simpul_jenis = {r["jenis"] for r in cur.fetchall()}
                if row.get("id"):
                    cur.execute("SELECT terhubung FROM usulan_konektivitas_jalan WHERE usulan_id = %s", (row["id"],))
                    r = cur.fetchone()
                    jalan_spasial = bool(r["terhubung"]) if r else False
        kawasan_kategori = {r["kategori"] for r in kawasan_rows}
        ki_sheet_set = {_NPR_KI_SHEET_TO_KODE[r["sumber_sheet"]] for r in kawasan_rows
                        if r["sumber_sheet"] in _NPR_KI_SHEET_TO_KODE}

    komponen = []
    skor_tertimbang = 0.0
    bobot_tersedia = 0.0

    def _tambah(kode, label, bobot, tersedia, nilai=None, keterangan=""):
        nonlocal skor_tertimbang, bobot_tersedia
        entry = {"kode": kode, "label": label, "bobot_maks": bobot, "tersedia": tersedia, "keterangan": keterangan}
        if tersedia:
            entry["nilai"] = nilai
            entry["kontribusi"] = round(nilai / 100 * bobot, 2)
            skor_tertimbang += nilai / 100 * bobot
            bobot_tersedia += bobot
        komponen.append(entry)

    for kode, label, bobot in _NPR_SC_DEF:
        if kode in ("KI_PSN_IUKI", "KI_PRIO_RPJMN", "KI_HILIRISASI", "KI_DIRGANTARA"):
            # Sub KI/KEK: masing2 SUDAH jadi baris bobot tersendiri (bukan
            # sub-sinyal 1 kategori gabungan) -- tetap biner per baris, "4
            # kelas" tidak relevan di level ini (satu lokus flag, tak py
            # gradasi lagi di bawahnya).
            cocok = kode in ki_sheet_set
            _tambah(kode, label, bobot, True, 100 if cocok else 0,
                    f"{'Ada' if cocok else 'Tidak ada'} data {label.lower()} di kabupaten/kota ini.")
            continue
        if kode == "KNMP_PERIKANAN":
            # 2 sinyal: lokus KNMP (bappenas_lokus_a) & kawasan PERIKANAN (kawasan_tematik).
            matched = int("KNMP" in lokus_kriteria) + int("PERIKANAN" in kawasan_kategori)
            nilai = _npr_kelas_dari_hitung(matched, 2)
            _tambah(kode, label, bobot, True, nilai,
                    f"{matched}/2 sinyal cocok (Lokus KNMP, Kawasan Perikanan) -> kelas {nilai}.")
            continue
        if kode == "SWASEMBADA_PANGAN":
            matched = int("SWASEMBADA_PANGAN_LOKUS" in lokus_kriteria) + int("SWASEMBADA_PANGAN_RPJMN" in lokus_kriteria)
            nilai = _npr_kelas_dari_hitung(matched, 2)
            _tambah(kode, label, bobot, True, nilai,
                    f"{matched}/2 sinyal cocok (Lokus Swasembada Pangan, RPJMN) -> kelas {nilai}.")
            continue
        if kode == "JARINGAN_JALAN":
            # 3 sinyal: jalan daerah terpetakan, dilewati jalan nasional
            # (keduanya administratif/kabupaten), validasi spasial KML
            # usulan INI sendiri (terkuat, per-usulan bukan per-kabupaten).
            matched = int(jalan_daerah) + int(jalan_nasional) + int(jalan_spasial)
            nilai = _npr_kelas_dari_hitung(matched, 3)
            _tambah(kode, label, bobot, True, nilai,
                    f"{matched}/3 sinyal cocok (jalan daerah, jalan nasional, validasi spasial KML) -> kelas {nilai}.")
            continue
        if kode == "SIMPUL_TRANSPORTASI":
            matched = len(simpul_jenis & {"PELABUHAN_NASIONAL", "PELABUHAN_PENYEBERANGAN"})
            nilai = _npr_kelas_dari_hitung(matched, 2)
            _tambah(kode, label, bobot, True, nilai,
                    f"{matched}/2 sinyal cocok (Pelabuhan Nasional, Pelabuhan Penyeberangan) -> kelas {nilai}.")
            continue
        if kode == "KEBERLANJUTAN_IJD":
            # Sumber SAMA dgn parameter E skor IJD A-E (_ijd_score_penuntasan)
            # -- row-level, 2 sinyal: flag resmi verifikasi kompetensi &
            # pencocokan DPP IJD 2025.
            flag_kompetensi = (row.get("penuntasan_ijd_kompetensi") or "").strip().upper() == "YA"
            flag_dpp = bool(row.get("lanjutan_ijd_2025"))
            if row.get("penuntasan_ijd_kompetensi") is None and row.get("lanjutan_ijd_2025") is None:
                _tambah(kode, label, bobot, False, keterangan=(
                    "Belum ada data verifikasi kompetensi atau pencocokan DPP IJD 2025 utk usulan ini."))
                continue
            matched = int(flag_kompetensi) + int(flag_dpp)
            nilai = _npr_kelas_dari_hitung(matched, 2)
            _tambah(kode, label, bobot, True, nilai,
                    f"{matched}/2 sinyal cocok (verifikasi kompetensi, pencocokan DPP 2025) -> kelas {nilai}.")
            continue
        if kode == "PENUNTASAN_KORIDOR":
            # Disederhanakan 21 Jul 2026 (request eksplisit user, koreksi dari
            # draf 2-sinyal sebelumnya): checklist biner murni dari
            # `kode_koridor` -- terisi (bukan null/kosong) = koridor
            # teridentifikasi. status_koridor_balai TIDAK dipakai lagi di
            # sini (itu tetap dipakai parameter D skor IJD A-E,
            # _ijd_score_koridor, yang beda skema/tujuan).
            kode_koridor = (row.get("kode_koridor") or "").strip()
            nilai = 100 if kode_koridor else 0
            _tambah(kode, label, bobot, True, nilai,
                    f"Kode koridor {'teridentifikasi (' + kode_koridor + ')' if kode_koridor else 'tidak ada'}.")
            continue

    # skor_ternormalisasi_100 = skor_tertimbang APA ADANYA, sama alasan/tanggal
    # perubahan dgn _npr_skor_intensitas di atas (total bobot_maks 10 kategori
    # SC juga = 100).
    skor_100 = round(skor_tertimbang, 1) if bobot_tersedia else None
    return {"komponen": komponen, "skor_tertimbang": round(skor_tertimbang, 2),
            "bobot_tersedia": bobot_tersedia, "skor_ternormalisasi_100": skor_100}


# Label kategori mengikuti deck "20261007 PENAMBAHAN PENYEMPURNAAN SIJALAN" slide 2
# (Sangat Rendah .. Sangat Tinggi). Ambang 80/70/60/50 tetap (deck tidak menyebut ambang).
_NPR_KATEGORI = [(80, "Sangat Tinggi"), (70, "Tinggi"), (60, "Sedang"), (50, "Rendah")]
_NPR_KATEGORI_TERENDAH = "Sangat Rendah"  # NPR < 50 tapi terhitung (dulu "Belum Prioritas")


def _compute_npr(row: dict, ctx: dict = None) -> dict:
    kode_kab = _bappenas_kode_kab(row, ctx)
    si = _npr_skor_intensitas(row, kode_kab)
    sc = _npr_skor_cakupan(row, kode_kab, ctx)

    npr = None
    kategori = None
    if si["skor_ternormalisasi_100"] is not None and sc["skor_ternormalisasi_100"] is not None:
        npr = round(NPR_BOBOT_SI_SC["SI"] * si["skor_ternormalisasi_100"] +
                     NPR_BOBOT_SI_SC["SC"] * sc["skor_ternormalisasi_100"], 1)
        kategori = _NPR_KATEGORI_TERENDAH
        for ambang, label in _NPR_KATEGORI:
            if npr >= ambang:
                kategori = label
                break

    return {
        "skor_intensitas": si,
        "skor_cakupan": sc,
        "bobot_si_sc": NPR_BOBOT_SI_SC,
        "npr": npr,
        "kategori": kategori,
        "catatan": (
            "NPR (Nilai Prioritas Ruas) -- metodologi ALTERNATIF, bobot & daftar item dari sheet "
            "\"Pembobotan Ruas\" (2_Analisis Prioritas untuk Bappenas dan Teknokratis "
            "15.7.2026.xlsx), BELUM policy final, TERPISAH dari skor IJD Prioritisasi Teknokratik "
            "A-E (/ijd-score). Kategori (Sangat Tinggi/Tinggi/dst.) masih pakai ambang dari contoh "
            "ilustratif dokumen metodologi awal, BELUM dikonfirmasi resmi. skor_intensitas & "
            "skor_cakupan = skor_tertimbang APA ADANYA (bukan direnormalisasi thd bobot parameter "
            "yang tersedia lagi -- diubah 22 Jul 2026 atas permintaan eksplisit user): parameter "
            "yang datanya belum ada sumbernya kini efektif menyumbang 0, bukan dikecualikan dari "
            "pembagi -- lihat docs/kajian_metodologi_skala_prioritas_ruas.md utk cakupan data & "
            "rencana bertahap."
        ),
    }


def _npr_benchmark_kabupaten(row: dict, npr_usulan) -> dict:
    """NPR weighted average (NPRwa) semua usulan di kab/kota yang sama -- benchmark
    per ruas (deck 20261007 slide 2: "NPR 33,3 vs NPRwa 30 -> di atas benchmark").
    Bobot = panjang_penanganan_pemda (km): ruas yg ditangani lebih panjang lebih
    berpengaruh. Deck tidak menyebut bobotnya; ini asumsi, ditulis di `dasar`.
    Usulan tanpa NPR (SI/SC tak lengkap) atau tanpa panjang dikecualikan & dihitung."""
    with db_cursor() as cur:
        cur.execute("SELECT * FROM usulan_inpres WHERE provinsi = %s AND kabupaten_kota = %s",
                    (row.get("provinsi"), row.get("kabupaten_kota")))
        rows = cur.fetchall()
    ctx = _npr_bulk_ctx(rows) if rows else {}
    pasangan, tanpa_npr, tanpa_panjang = [], 0, 0
    for r in rows:
        n = _compute_npr(r, ctx)["npr"]
        if n is None:
            tanpa_npr += 1
            continue
        w = float(r.get("panjang_penanganan_pemda") or 0)
        if w <= 0:
            tanpa_panjang += 1
            continue
        pasangan.append((n, w))
    total_w = sum(w for _, w in pasangan)
    npr_wa = round(sum(n * w for n, w in pasangan) / total_w, 1) if total_w > 0 else None
    posisi = None
    if npr_wa is not None and npr_usulan is not None:
        selisih = round(npr_usulan - npr_wa, 1)
        posisi = "setara benchmark" if abs(selisih) < 0.05 else ("di atas benchmark" if selisih > 0 else "di bawah benchmark")
    return {
        "kabupaten_kota": row.get("kabupaten_kota"),
        "npr_wa": npr_wa,
        "npr_rata_rata": round(sum(n for n, _ in pasangan) / len(pasangan), 1) if pasangan else None,
        "n_usulan_kabupaten": len(rows),
        "n_dipakai": len(pasangan),
        "n_tanpa_npr": tanpa_npr,
        "n_tanpa_panjang": tanpa_panjang,
        "posisi": posisi,
        "dasar": "rata-rata NPR tertimbang panjang penanganan Pemda (km) seluruh usulan IJD 2026 di kab/kota ini",
    }


@app.get("/api/usulan-inpres/{usulan_id}/npr")
def usulan_inpres_npr(usulan_id: int):
    with db_cursor() as cur:
        cur.execute("SELECT * FROM usulan_inpres WHERE id = %s", (usulan_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Usulan tidak ditemukan")
    hasil = _compute_npr(row)
    hasil["benchmark_kabupaten"] = _npr_benchmark_kabupaten(row, hasil["npr"])
    return hasil


def _npr_bulk_ctx(rows: list) -> dict:
    """Batch semua lookup KABUPATEN yang dipakai _npr_skor_cakupan supaya
    preview massal (ratusan/ribuan usulan) tidak query per baris -- pola
    sama dgn ctx di _ijd_score_bulk_rows. SI TIDAK butuh ctx sama sekali --
    semua builder-nya sudah cache modul-level nasional (_npr_kelas_cache)."""
    # kab_by_wilayah -- fallback kode_kab utk usulan TANPA kode_kecamatan
    # (dipakai _bappenas_kode_kab). Bug ditemukan 21 Jul 2026: kode_kab_set
    # sebelumnya cuma dari kode_kecamatan//1000, usulan yg kode_kecamatan-nya
    # NULL (resolvable lewat wilayah_mapping) jadi ke-skip dari SEMUA lookup
    # kabupaten di bawah -- hasil bulk beda dari single (mis. usulan 242153,
    # SIMPUL_TRANSPORTASI 100 di single vs 0 di bulk).
    with db_cursor() as cur:
        cur.execute("SELECT provinsi_sitia, kabupaten_kota_sitia, kode_kabupaten FROM wilayah_mapping")
        kab_by_wilayah = {(r["provinsi_sitia"], r["kabupaten_kota_sitia"]): r["kode_kabupaten"] for r in cur.fetchall()}

    kode_kab_set = set()
    for r in rows:
        kab = _bappenas_kode_kab(r, {"kab_by_wilayah": kab_by_wilayah})
        if kab:
            kode_kab_set.add(kab)

    kawasan_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten, kategori, sumber_sheet FROM kawasan_tematik WHERE kode_kabupaten = ANY(%s)",
                (list(kode_kab_set),),
            )
            for r in cur.fetchall():
                kawasan_by_kab.setdefault(r["kode_kabupaten"], []).append(r)

    kode_prov_set = {k // 100 for k in kode_kab_set}
    lokus_by_kab, lokus_by_prov = {}, {}
    if kode_kab_set or kode_prov_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kriteria, level, kode_provinsi, kode_kabupaten FROM bappenas_lokus_a "
                "WHERE kode_kabupaten = ANY(%s) OR kode_provinsi = ANY(%s)",
                (list(kode_kab_set) or [0], list(kode_prov_set) or [0]),
            )
            for r in cur.fetchall():
                if r["level"] == "PROVINSI" and r["kode_provinsi"]:
                    lokus_by_prov.setdefault(r["kode_provinsi"], set()).add(r["kriteria"])
                elif r["kode_kabupaten"]:
                    lokus_by_kab.setdefault(r["kode_kabupaten"], set()).add(r["kriteria"])

    # Rincian per-sinyal (bukan cuma "ada row"), dipakai _npr_kelas_dari_hitung
    # di _npr_skor_cakupan -- ditambah 21 Jul 2026 saat SC dirombak dari
    # biner jadi 4-kelas berbasis jumlah sinyal cocok.
    jaringan_jalan_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kode_kabupaten, ada_jalan_daerah, ada_jalan_nasional FROM konektivitas_jaringan_jalan "
                "WHERE kode_kabupaten = ANY(%s)", (list(kode_kab_set),),
            )
            jaringan_jalan_by_kab = {r["kode_kabupaten"]: r for r in cur.fetchall()}

    simpul_by_kab = {}
    if kode_kab_set:
        with db_cursor() as cur:
            cur.execute(
                "SELECT DISTINCT kode_kabupaten, jenis FROM simpul_transportasi WHERE kode_kabupaten = ANY(%s)",
                (list(kode_kab_set),),
            )
            for r in cur.fetchall():
                simpul_by_kab.setdefault(r["kode_kabupaten"], set()).add(r["jenis"])

    usulan_ids = [r["id"] for r in rows if r.get("id")]
    spasial_terhubung_by_usulan = {}
    if usulan_ids:
        with db_cursor() as cur:
            cur.execute(
                "SELECT usulan_id, terhubung FROM usulan_konektivitas_jalan WHERE usulan_id = ANY(%s)",
                (usulan_ids,),
            )
            spasial_terhubung_by_usulan = {r["usulan_id"]: bool(r["terhubung"]) for r in cur.fetchall()}

    return {"kawasan_by_kab": kawasan_by_kab, "lokus_by_kab": lokus_by_kab, "lokus_by_prov": lokus_by_prov,
            "jaringan_jalan_by_kab": jaringan_jalan_by_kab, "simpul_by_kab": simpul_by_kab,
            "spasial_terhubung_by_usulan": spasial_terhubung_by_usulan, "kab_by_wilayah": kab_by_wilayah}


_npr_bulk_cache: dict = {}


def _npr_bulk_rows(provinsi: str) -> list:
    """Versi massal _compute_npr, dipakai preview JSON. Cache in-process per
    provinsi (pola sama dgn _ijd_bulk_cache) -- restart server utk refresh.

    Sejak 22 Jul 2026 (request eksplisit user) tiap baris juga membawa
    "skor_teknokratis_100" (skor_ternormalisasi_100 A-E, REUSE dari
    _ijd_score_bulk_rows tahun 2026 -- bukan hitung ulang ctx teknokratis di
    sini) -- kolom "Total Gabungan" (rata-rata NPR & skor teknokratis) yang
    sempat ditambahkan bareng itu DIHAPUS lagi (request eksplisit user,
    sama tanggal) krn dianggap membingungkan tanpa makna kebijakan yang
    jelas. Urutan baris di sini TETAP murni skor NPR (ranking export Skor
    IJD yang sudah dipindah ke basis NPR ada di _ijd_ranking_sort_key,
    terpisah dari sort di sini)."""
    if provinsi in _npr_bulk_cache:
        return _npr_bulk_cache[provinsi]
    with db_cursor() as cur:
        if provinsi:
            cur.execute("SELECT * FROM usulan_inpres WHERE provinsi = %s", (provinsi,))
        else:
            cur.execute("SELECT * FROM usulan_inpres")
        rows = cur.fetchall()
    if not rows:
        raise HTTPException(404, "Tidak ada usulan yang cocok filter provinsi tsb.")
    ctx = _npr_bulk_ctx(rows)

    _ijd_header_full, ijd_header_short, ijd_data_rows = _ijd_score_bulk_rows(provinsi, 2026)
    idx_id = ijd_header_short.index("ID")
    idx_teknokratis_100 = ijd_header_short.index(IJD_EXPORT_SKOR_TEKNOKRATIS_100_LABEL)
    teknokratis_100_by_id = {r[idx_id]: r[idx_teknokratis_100] for r in ijd_data_rows}

    hasil = []
    for row in rows:
        npr = _compute_npr(row, ctx)
        skor_teknokratis_100 = teknokratis_100_by_id.get(row["id"])
        hasil.append({"id": row["id"], "nama_ruas": row.get("nama_ruas"),
                      "provinsi": row.get("provinsi"), "kabupaten_kota": row.get("kabupaten_kota"),
                      "skor_teknokratis_100": skor_teknokratis_100, **npr})
    hasil.sort(key=lambda r: (r["npr"] is None, -(r["npr"] or 0)))
    _npr_bulk_cache[provinsi] = hasil
    return hasil


@app.get("/api/usulan-inpres/npr/preview")
def usulan_inpres_npr_preview(provinsi: str = "", limit: int = 50, offset: int = 0):
    """Versi JSON, dipaging, dari _npr_bulk_rows -- pola sama dgn
    /ijd-score/preview (kontrak respons GET /api/data/{table}-compatible)."""
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    hasil = _npr_bulk_rows(provinsi)
    page = hasil[offset:offset + limit]
    scope = provinsi or "Nasional"
    rows = [[i + offset + 1, r["id"], r.get("nama_ruas"), r.get("kabupaten_kota"),
             r["npr"], r["kategori"], r["skor_intensitas"]["skor_ternormalisasi_100"],
             r["skor_cakupan"]["skor_ternormalisasi_100"], r["skor_teknokratis_100"]]
            for i, r in enumerate(page)]
    return jsonable_encoder({
        "table": "npr_preview", "label": f"Preview NPR — {scope}",
        "columns": ["No.", "ID", "Nama Ruas", "Kabupaten/Kota", "NPR", "Kategori", "Skor Intensitas", "Skor Cakupan",
                    "Skor Teknokratis A-E (0-100)"],
        "rows": rows, "total": len(hasil), "limit": limit, "offset": offset,
    })


@app.get("/api/usulan-inpres/npr/export/xlsx")
def usulan_inpres_npr_export(provinsi: str = ""):
    """Export xlsx rinci per-komponen (bukan cuma total NPR) -- kolom
    kontribusi tiap parameter SI/SC, pola sama dgn ijd-score/export/xlsx."""
    hasil = _npr_bulk_rows(provinsi)
    si_kode = [kode for kode, *_ in _NPR_SI_DEF]
    sc_kode = [kode for kode, *_ in _NPR_SC_DEF]
    si_label = {kode: label for kode, label, *_ in _NPR_SI_DEF}
    sc_label = {kode: label for kode, label, _ in _NPR_SC_DEF}

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("NPR (eksperimental)")
    group_row = [None, None, None, None] + ["SKOR INTENSITAS (70%)"] + [None] * len(si_kode) \
        + ["SKOR CAKUPAN (30%)"] + [None] * len(sc_kode) + [None, None, None]
    ws.append(group_row)
    header_row = (["No.", "ID", "Nama Ruas", "Kabupaten/Kota"]
                  + [si_label[k] for k in si_kode] + ["SI (0-100)"]
                  + [sc_label[k] for k in sc_kode] + ["SC (0-100)"]
                  + ["NPR", "Kategori", "Skor Teknokratis A-E (0-100)"])
    ws.append(header_row)
    for i, r in enumerate(hasil, start=1):
        si_by_kode = {k["kode"]: k for k in r["skor_intensitas"]["komponen"]}
        sc_by_kode = {k["kode"]: k for k in r["skor_cakupan"]["komponen"]}
        data_row = [i, r["id"], r.get("nama_ruas"), r.get("kabupaten_kota")]
        data_row += [si_by_kode.get(k, {}).get("kontribusi") for k in si_kode]
        data_row += [r["skor_intensitas"]["skor_ternormalisasi_100"]]
        data_row += [sc_by_kode.get(k, {}).get("kontribusi") for k in sc_kode]
        data_row += [r["skor_cakupan"]["skor_ternormalisasi_100"]]
        data_row += [r["npr"], r["kategori"], r["skor_teknokratis_100"]]
        ws.append(data_row)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    scope = re.sub(r"[^\w]+", "_", provinsi) if provinsi else "Nasional"
    fname = f"npr_{scope}_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# --- Laporan Daerah Prioritas per Kabupaten/Kota (docs/docs/laporan-validator.md)
# -- checklist agregat per kabupaten/kota dlm SATU provinsi terpilih, dua
# aspek (A "Prioritas & Nilai Strategis", B "Daya Ungkit Ekonomi & Kinerja
# Sektoral") persis susunan sheet "Kumpulan Data". BEDA dari
# _bappenas_aspek_a_lokus/_bappenas_aspek_b_ekonomi (yang menjawab "usulan
# INI kena kriteria apa saja", match ke kode_kecamatan spesifik usulan):
# laporan ini menjawab "kabupaten INI py minimal 1 lokus/data utk kriteria
# X dimana saja di wilayahnya" -- makanya query fresh per kabupaten (bukan
# reuse fungsi per-usulan itu), supaya kriteria level KECAMATAN tetap
# tercentang walau kecamatan spesifiknya tidak diketahui (semantik "ada di
# kabupaten ini", bukan "ada di kecamatan usulan ini").
#
# Kolom yg TIDAK disertakan (belum ada sumber data bersih, lihat
# docs/docs/laporan-validator.md): Tata Guna Lahan, KP2B/LP2B, Keberlanjutan
# IJD (dpp_ijd_2025 blm py kode_kabupaten bersih), Penuntasan Koridor (E43,
# OneDrive manual). Per audit 21 Jul 2026 thd sheet "Kumpulan Data" (file
# `2_Analisis Prioritas untuk Bappenas dan Teknokratis 15.7.2026.xlsx`),
# baris Tata Guna Lahan & KP2B/LP2B TIDAK LAGI muncul di sheet itu (dulu
# berstatus "Konfirm"/"tanya", kini dihapus dari kerangka) -- kemungkinan
# sudah keluar dari cakupan resmi, bukan sekadar belum diproses; tidak
# dihapus dari daftar exclusion di sini krn belum ada konfirmasi eksplisit
# dari user soal maknanya.

LAPORAN_ASPEK_A = [
    ("LOKPRI_RPJMN", "LOKPRI RPJMN"),
    ("PKPN", "Lokus PKPN 3T"),
    ("PKSN", "Lokus PKSN/Perbatasan"),
    ("PERBATASAN", "Lokus Perbatasan"),
    ("TRANSMIGRASI", "Lokus Transmigrasi"),
    ("SR", "Lokus SR"),
    ("SEKOLAH_GARUDA", "Lokus Sekolah Garuda"),
    ("KNMP", "Lokus KNMP (Kampung Nelayan Merah Putih)"),
    ("KDMP", "Lokus KDMP (Koperasi Desa Merah Putih)"),
    ("BBM_1_HARGA", "Lokasi BBM 1 Harga (Ruas)"),
    ("KI_PSN_IUKI", "Konektivitas KI/KEK - KI PSN IUKI"),
    ("KI_PRIO_RPJMN", "Konektivitas KI/KEK - KI Prio RPJMN"),
    ("KI_HILIRISASI", "Konektivitas KI/KEK - KI Hilirisasi"),
    ("KI_DIRGANTARA", "Konektivitas KI/KEK - KI Dirgantara"),
    ("SWASEMBADA_PANGAN_RPJMN", "Lokus Swasembada Pangan RPJMN"),
    # Sub-lokus RPJMN (baris 13-15 sheet Kumpulan Data) -- BEDA dari sub KI/KEK
    # di atas: di sumber, ketiganya py nomor item TERSENDIRI (13/14/15), bukan
    # digabung ke nomor 12 -- jadi masing2 kolom checklist + poin _LAPORAN_GROUP_A
    # sendiri, WALAU kode kriteria sama persis dgn yg dipakai Aspek B (dokumen
    # sengaja mendaftarkan ketiganya di kedua aspek). Ditambahkan 21 Jul 2026.
    ("PERIKANAN", "Lokus Kelautan & Perikanan (RPJMN)"),
    ("SWASEMBADA_PANGAN_LOKUS", "Lokus Swasembada Pangan (RPJMN)"),
    ("PERKEBUNAN", "Lokasi Kawasan Perkebunan (RPJMN)"),
]

# Aspek B DIGANTI TOTAL 21 Jul 2026 -- sumbernya semula sheet "Kumpulan
# Data" (Aspek Daya Ungkit Ekonomi dan Kinerja Sektoral), kini pakai sheet
# "Pembobotan Ruas" (`2_Analisis Prioritas untuk Bappenas dan Teknokratis
# 15.7.2026.xlsx` -- BUKAN `1_ KERANGKA PENGGUNAAN DATA UNTUK APLIKASI
# CPIT.docx`, yang dicek 21 Jul 2026 tidak punya tabel "Pembobotan Ruas"
# sama sekali, cuma teks framework umum). Awalnya hanya bagian **Skor
# Cakupan** (7 kategori, "Skor Cakupan saja") -- diperluas 21 Jul 2026
# sesudahnya menambahkan **Skor Intensitas** (9 parameter) krn user
# menunjukkan Jumlah Penduduk & parameter SI lain seharusnya ikut tampil.
# Checklist "ada/tidak" utk item SI berarti "kabupaten ini py datanya"
# (bukan skor magnitude-nya spt di NPR) -- kode kriteria dipetakan ke kode
# `_ada()` yang SUDAH ADA lebih dulu (dipakai Aspek B versi lama sebelum
# dirombak): PADI_JAGUNG->PRODUKSI_PADI (sumbernya SAMA dgn NPR --
# `bps_kecamatan_potensi_tematik.pertanian_produksi_ton`, diperbaiki 21 Jul
# 2026 saat audit ulang kecocokan tabel-per-item -- SEBELUMNYA salah pakai
# `bps_kabupaten_padi.produktivitas_ku_ha`, tabel produktivitas ku/ha utk
# IJD C.A2, bukan tonase produksi), PERKEBUNAN->PRODUKSI_PERKEBUNAN, PETERNAKAN->PRODUKSI_PETERNAKAN,
# PERIKANAN->PRODUKSI_PERIKANAN_TANGKAP (kode "PERKEBUNAN"/"PERIKANAN" polos
# SENGAJA tidak dipakai lagi di sini -- itu kode kawasan LOKUS di Aspek A,
# beda makna dari produksi/tonase). PENDUDUK kode baru (_ada() return True
# apa adanya -- setiap kabupaten di kab_list sudah pasti py data
# penduduk_kecamatan, jadi checklist ini pada praktiknya akan selalu ✓,
# TETAP ditampilkan sesuai kerangka sheet resmi bukan disembunyikan).
# Kode kriteria & BOBOT reuse persis _NPR_SI_DEF/_NPR_SC_DEF (dekat
# _npr_skor_intensitas/_npr_skor_cakupan) supaya NPR & Laporan Prioritas
# konsisten 1 sumber -- label kolom menampilkan "(bobot N)" apa adanya
# dari kolom D sheet resmi.
_NPR_SI_KODE_TO_ADA = {
    "PENDUDUK": "PENDUDUK", "PADI_JAGUNG": "PRODUKSI_PADI", "PERKEBUNAN": "PRODUKSI_PERKEBUNAN",
    "PETERNAKAN": "PRODUKSI_PETERNAKAN", "PERIKANAN": "PRODUKSI_PERIKANAN_TANGKAP", "IP": "IP",
    "KEMANTAPAN_JALAN": "KEMANTAPAN_JALAN", "JUMLAH_KENDARAAN": "JUMLAH_KENDARAAN", "LBS": "LBS",
}
LAPORAN_ASPEK_B = (
    [(_NPR_SI_KODE_TO_ADA[kode], f"{label} (bobot {bobot})") for kode, label, bobot, *_ in _NPR_SI_DEF]
    + [(kode, f"{label} (bobot {bobot})") for kode, label, bobot in _NPR_SC_DEF]
)

# Laporan-kode (Aspek B) -> (cache_key NPR, builder) utk 9 item SI --
# dipakai _skor_b() (dalam _laporan_prioritas_kabupaten) supaya kelas
# min-max Laporan SAMA & SHARE CACHE dgn NPR (_npr_kelas_cache). PENDUDUK
# pakai builder KABUPATEN (_npr_build_penduduk_kabupaten, total penduduk
# kabupaten), BEDA dari NPR yang basis KECAMATAN (per-usulan) -- laporan
# ini agregat per-kabupaten, tidak ada "kecamatan usulan" tunggal yg
# representatif, jadi dipakai total kabupaten dgn cache_key sendiri
# ("PENDUDUK_KAB") supaya tidak tercampur dgn cache NPR yang basisnya beda.
_LAPORAN_ASPEK_B_SI_SOURCE = {
    "PENDUDUK": ("PENDUDUK_KAB", _npr_build_penduduk_kabupaten),
    "PRODUKSI_PADI": ("PADI_JAGUNG", _npr_build_kab_sum("pertanian_produksi_ton")),
    "PRODUKSI_PERKEBUNAN": ("PERKEBUNAN", _npr_build_kab_sum("perkebunan_produksi_ton")),
    "PRODUKSI_PETERNAKAN": ("PETERNAKAN", _npr_build_peternakan),
    "PRODUKSI_PERIKANAN_TANGKAP": ("PERIKANAN", _npr_build_kab_sum("perikanan_produksi_ton")),
    "IP": ("IP", _npr_build_ip),
    "KEMANTAPAN_JALAN": ("KEMANTAPAN_JALAN", _npr_build_kemantapan),
    "JUMLAH_KENDARAAN": ("JUMLAH_KENDARAAN", _npr_build_kendaraan),
    "LBS": ("LBS", _npr_build_lbs),
}

# sumber_sheet asli (kawasan_tematik) -> sub-kategori KI/KEK -- 4 sheet
# digabung 1 kategori KI_PRIORITAS saat impor (import_kawasan_tematik.py),
# dipecah lagi di sini pakai sumber_sheet supaya laporan bisa 4 kolom
# terpisah persis kerangka dokumen, bukan 1 kolom gabungan.
_KI_SHEET_TO_KODE = {
    "Lokus KI PSN IUKI Sudah Terbit": "KI_PSN_IUKI",
    "Lokus PKPN KI Prioritas RPJMN": "KI_PRIO_RPJMN",
    "Lokus PKPN KI Hilirisasi": "KI_HILIRISASI",
    "Lokus PKPN KI Dirgantara": "KI_DIRGANTARA",
}


def _laporan_prioritas_kabupaten(kode_provinsi: int = 0, kode_kab_only: int = None) -> dict:
    """kode_provinsi=0 (atau falsy) -> "Seluruh Indonesia", tanpa filter
    provinsi -- semua query di bawah IN-kan seluruh kabupaten/kota nasional
    (~514), bukan cuma satu provinsi. kode_kab_only -- batasi ke SATU
    kabupaten/kota (dipakai drill-down tab Distribusi Skor, lihat
    _laporan_prioritas_kabupaten_detail); mengabaikan kode_provinsi kalau
    diisi, reuse SELURUH pipeline ctx-batch di bawah apa adanya (murah krn
    query IN-nya otomatis cuma 1 elemen)."""
    with db_cursor() as cur:
        if kode_kab_only:
            cur.execute(
                "SELECT DISTINCT kode_kabupaten, kabupaten_kota FROM penduduk_kecamatan "
                "WHERE kode_kabupaten = %s", (kode_kab_only,),
            )
        elif kode_provinsi:
            cur.execute(
                "SELECT DISTINCT kode_kabupaten, kabupaten_kota FROM penduduk_kecamatan "
                "WHERE kode_provinsi = %s ORDER BY kode_kabupaten",
                (kode_provinsi,),
            )
        else:
            cur.execute(
                "SELECT DISTINCT kode_kabupaten, kabupaten_kota FROM penduduk_kecamatan "
                "ORDER BY kode_kabupaten"
            )
        kab_list = cur.fetchall()
    if not kab_list:
        raise HTTPException(404, "Provinsi/kabupaten tidak ditemukan atau tidak punya data.")
    kode_kab_set = [r["kode_kabupaten"] for r in kab_list]
    kode_prov_set = sorted({k // 100 for k in kode_kab_set})

    with db_cursor() as cur:
        cur.execute(
            "SELECT kriteria, level, kode_provinsi, kode_kabupaten FROM bappenas_lokus_a "
            "WHERE kode_kabupaten = ANY(%s) OR kode_provinsi = ANY(%s)",
            (kode_kab_set, kode_prov_set),
        )
        lokus_rows = cur.fetchall()
    lokus_by_kab, lokus_prov_wide = {}, {}
    for r in lokus_rows:
        if r["level"] == "PROVINSI" and r["kode_provinsi"]:
            lokus_prov_wide.setdefault(r["kode_provinsi"], set()).add(r["kriteria"])
        elif r["kode_kabupaten"]:
            lokus_by_kab.setdefault(r["kode_kabupaten"], set()).add(r["kriteria"])

    with db_cursor() as cur:
        cur.execute(
            "SELECT kategori, kode_kabupaten, sumber_sheet FROM kawasan_tematik WHERE kode_kabupaten = ANY(%s)",
            (kode_kab_set,),
        )
        kawasan_rows = cur.fetchall()
    kawasan_by_kab = {}
    for r in kawasan_rows:
        kode = _KI_SHEET_TO_KODE.get(r["sumber_sheet"]) if r["kategori"] == "KI_PRIORITAS" else r["kategori"]
        if kode:
            kawasan_by_kab.setdefault(r["kode_kabupaten"], set()).add(kode)

    kode_kab_str = [str(k) for k in kode_kab_set]
    with db_cursor() as cur:
        # "Produksi Padi & Jagung" (SI item #2 sheet "Pembobotan Ruas") --
        # tonase gabungan padi+jagung, SAMA tabel/kolom yg dipakai NPR
        # (_npr_build_kab_sum("pertanian_produksi_ton")). BUKAN
        # bps_kabupaten_padi.produktivitas_ku_ha (itu rasio ku/ha, tabel
        # BEDA, dipakai IJD C.A2 -- ketemu salah pakai saat audit ulang
        # kecocokan tabel-per-item 21 Jul 2026, diperbaiki di sini).
        cur.execute(
            "SELECT DISTINCT kode_kab FROM bps_kecamatan_potensi_tematik "
            "WHERE kode_kab = ANY(%s) AND pertanian_produksi_ton IS NOT NULL", (kode_kab_str,),
        )
        produksi_padi_jagung_set = {int(r["kode_kab"]) for r in cur.fetchall()}
        cur.execute(
            "SELECT kode_kab, lahan_baku_sawah_ha, indeks_penanaman_pct FROM bps_kabupaten_indeks_penanaman "
            "WHERE kode_kab = ANY(%s)", (kode_kab_str,),
        )
        ip_rows = cur.fetchall()
        cur.execute(
            "SELECT DISTINCT kode_wilayah FROM kemantapan_ijd_2026 WHERE kode_wilayah = ANY(%s) "
            "AND jenis_adm IN ('Kab.','Kota')", (kode_kab_set,),
        )
        kemantapan_set = {r["kode_wilayah"] for r in cur.fetchall()}
        cur.execute(
            "SELECT DISTINCT kode_kab FROM bps_kabupaten_kendaraan WHERE kode_kab = ANY(%s) AND jumlah IS NOT NULL",
            (kode_kab_str,),
        )
        kendaraan_set = {int(r["kode_kab"]) for r in cur.fetchall()}
        # Produksi perkebunan/peternakan/perikanan level KECAMATAN (BPS Dalam
        # Angka Bab 5) -- diagregasi ke "ada di kabupaten ini" (any kecamatan
        # py angka produksi > NULL). Tabel sama yg dipakai narasi Aspek B
        # per-usulan (_bappenas_aspek_b_ekonomi ctx potensi_produksi_by_kec)
        # tapi belum pernah disambungkan ke laporan agregat ini sampai 21 Jul.
        cur.execute(
            "SELECT DISTINCT kode_kab FROM bps_kecamatan_potensi_tematik "
            "WHERE kode_kab = ANY(%s) AND perkebunan_produksi_ton IS NOT NULL", (kode_kab_str,),
        )
        produksi_perkebunan_set = {int(r["kode_kab"]) for r in cur.fetchall()}
        cur.execute(
            "SELECT DISTINCT kode_kab FROM bps_kecamatan_potensi_tematik WHERE kode_kab = ANY(%s) "
            "AND (peternakan_produksi_daging_kg IS NOT NULL OR peternakan_produksi_telur_kg IS NOT NULL)",
            (kode_kab_str,),
        )
        produksi_peternakan_set = {int(r["kode_kab"]) for r in cur.fetchall()}
        cur.execute(
            "SELECT DISTINCT kode_kab FROM bps_kecamatan_potensi_tematik "
            "WHERE kode_kab = ANY(%s) AND perikanan_produksi_ton IS NOT NULL", (kode_kab_str,),
        )
        produksi_perikanan_set = {int(r["kode_kab"]) for r in cur.fetchall()}
        # Konektivitas Simpul Transportasi -- Pelabuhan Nasional + Pelabuhan
        # Penyeberangan dicocokkan ke kabupaten via text-matching
        # (scripts/import_simpul_transportasi.py); Bandara & Pelabuhan Laut
        # (PELABUHAN_PT.shp) via spatial join titik->poligon kecamatan
        # (scripts/spatial_join_simpul_transportasi.py, 21 Jul 2026 --
        # lihat docs/kajian_overlay_kecamatan_simpul_jalan.md). Jenis
        # DIPISAH (bukan cuma "ada row") -- dipakai skor 4-kelas Aspek B
        # (_laporan_skor_b_sc, MASIH cuma 2 sinyal Nasional & Penyeberangan
        # yg dihitung -- BANDARA/PELABUHAN_LAUT baru masuk
        # simpul_transportasi_set checklist "ada/tidak" polos di bawah,
        # BELUM ikut skor 4-kelas ini, keputusan disengaja/belum diminta).
        cur.execute(
            "SELECT DISTINCT kode_kabupaten, jenis FROM simpul_transportasi "
            "WHERE kode_kabupaten = ANY(%s)", (kode_kab_set,),
        )
        simpul_jenis_by_kab = {}
        for r in cur.fetchall():
            simpul_jenis_by_kab.setdefault(r["kode_kabupaten"], set()).add(r["jenis"])
        simpul_transportasi_set = set(simpul_jenis_by_kab.keys())
        # Konektivitas Jaringan Jalan -- 2 sumber digabung (kabupaten "ada"
        # kalau SALAH SATU true; baris cuma pernah di-INSERT dgn minimal 1
        # flag=1, jadi row existence saja sudah cukup): jalan daerah
        # terpetakan (scripts/import_konektivitas_jalan.py) ATAU dilewati
        # jalan nasional (scripts/import_jalan_nasional.py, 21 Jul 2026).
        # ada_jalan_daerah/ada_jalan_nasional DIPISAH -- dipakai skor
        # 4-kelas Aspek B (3 sinyal: daerah, nasional, spasial).
        cur.execute(
            "SELECT kode_kabupaten, ada_jalan_daerah, ada_jalan_nasional "
            "FROM konektivitas_jaringan_jalan WHERE kode_kabupaten = ANY(%s)",
            (kode_kab_set,),
        )
        jaringan_jalan_detail_by_kab = {r["kode_kabupaten"]: r for r in cur.fetchall()}
        jaringan_jalan_set = set(jaringan_jalan_detail_by_kab.keys())
        # Sinyal KETIGA (terkuat) -- validasi spasial NYATA: usulan yg
        # jalurnya (KML ter-cache) beneran berada dlm 100m dari ruas Jalan
        # Nasional/Provinsi/Tol (scripts/spatial_konektivitas_jalan.py, 21
        # Jul 2026, request eksplisit user), BEDA dari 2 sinyal administratif
        # di atas ("kabupaten punya data jalan terpetakan/dilewati" -- itu
        # cuma soal ADA-TIDAKNYA data, ini soal jalur usulan itu SENDIRI
        # nyata berdekatan). Kabupaten "ada" kalau SALAH SATU dari 3 sinyal
        # ini true (union, sama pola dgn 2 sinyal sebelumnya).
        cur.execute(
            "SELECT DISTINCT (kk.kode_kecamatan / 1000) AS kode_kabupaten "
            "FROM usulan_konektivitas_jalan kk WHERE kk.terhubung = TRUE "
            "AND kk.kode_kecamatan IS NOT NULL",
        )
        spasial_jalan_set = {r["kode_kabupaten"] for r in cur.fetchall() if r["kode_kabupaten"] in kode_kab_set}
        jaringan_jalan_set |= spasial_jalan_set
        # Keberlanjutan IJD / Penuntasan Koridor (Aspek B sheet "Pembobotan
        # Ruas") -- sumber row-level SAMA dgn NPR (_npr_skor_cakupan)/skor
        # IJD A-E param D-E, tapi di sini diagregasi ke "kabupaten ini py
        # MINIMAL 1 usulan yg ..." (semantik laporan per-kabupaten, beda dari
        # NPR yang per-usulan). Ditambahkan 21 Jul 2026 sekalian rombak
        # Aspek B -- SEBELUMNYA dicap "belum ada sumber", ternyata cukup via
        # agregasi ini, bukan genuinely gap. 2 sinyal DIPISAH (bukan cuma
        # OR-gabung) -- dipakai skor 4-kelas (_laporan_skor_b_sc).
        cur.execute(
            "SELECT DISTINCT (kode_kecamatan / 1000) AS kode_kabupaten FROM usulan_inpres "
            "WHERE kode_kecamatan IS NOT NULL AND UPPER(TRIM(penuntasan_ijd_kompetensi)) = 'YA'"
        )
        keberlanjutan_kompetensi_set = {r["kode_kabupaten"] for r in cur.fetchall() if r["kode_kabupaten"] in kode_kab_set}
        cur.execute(
            "SELECT DISTINCT (kode_kecamatan / 1000) AS kode_kabupaten FROM usulan_inpres "
            "WHERE kode_kecamatan IS NOT NULL AND lanjutan_ijd_2025 = 1"
        )
        keberlanjutan_dpp_set = {r["kode_kabupaten"] for r in cur.fetchall() if r["kode_kabupaten"] in kode_kab_set}
        keberlanjutan_set = keberlanjutan_kompetensi_set | keberlanjutan_dpp_set
        cur.execute(
            "SELECT DISTINCT (kode_kecamatan / 1000) AS kode_kabupaten FROM usulan_inpres "
            "WHERE kode_kecamatan IS NOT NULL AND UPPER(TRIM(status_koridor_balai)) = 'SESUAI'"
        )
        penuntasan_balai_set = {r["kode_kabupaten"] for r in cur.fetchall() if r["kode_kabupaten"] in kode_kab_set}
        cur.execute(
            "SELECT DISTINCT (kode_kecamatan / 1000) AS kode_kabupaten FROM usulan_inpres "
            "WHERE kode_kecamatan IS NOT NULL AND TRIM(COALESCE(kode_koridor,'')) != ''"
        )
        penuntasan_kode_set = {r["kode_kabupaten"] for r in cur.fetchall() if r["kode_kabupaten"] in kode_kab_set}
        penuntasan_koridor_set = penuntasan_balai_set | penuntasan_kode_set
    lbs_set = {int(r["kode_kab"]) for r in ip_rows if r["lahan_baku_sawah_ha"] is not None}
    ip_set = {int(r["kode_kab"]) for r in ip_rows if r["indeks_penanaman_pct"] is not None}

    def _ada(kode_kab, kode_kriteria, aspek):
        if kode_kriteria == "PENDUDUK":
            # SI "Pembobotan Ruas" -- setiap kabupaten di kab_list SUDAH
            # PASTI py baris penduduk_kecamatan (itu sumber kab_list itu
            # sendiri), jadi checklist ini pada praktiknya selalu ✓. Tetap
            # ditampilkan apa adanya sesuai kerangka sheet resmi.
            return True
        if aspek == "A" and kode_kriteria in ("KI_PSN_IUKI", "KI_PRIO_RPJMN", "KI_HILIRISASI", "KI_DIRGANTARA"):
            return kode_kriteria in kawasan_by_kab.get(kode_kab, set())
        if kode_kriteria in ("PKPN", "TRANSMIGRASI", "PERIKANAN", "PERKEBUNAN"):
            return kode_kriteria in kawasan_by_kab.get(kode_kab, set())
        if kode_kriteria in ("KI_PSN_IUKI", "KI_PRIO_RPJMN", "KI_HILIRISASI", "KI_DIRGANTARA"):
            return kode_kriteria in kawasan_by_kab.get(kode_kab, set())
        if kode_kriteria == "SWASEMBADA_PANGAN_LOKUS":
            return kode_kriteria in lokus_by_kab.get(kode_kab, set())
        if kode_kriteria == "KNMP_PERIKANAN":
            # Aspek B "Pembobotan Ruas" -- union lokus KNMP (bappenas_lokus_a)
            # dgn kategori PERIKANAN (kawasan_tematik), sama pola dgn
            # _npr_skor_cakupan.
            s = lokus_by_kab.get(kode_kab, set()) | lokus_prov_wide.get(kode_kab // 100, set())
            return "KNMP" in s or "PERIKANAN" in kawasan_by_kab.get(kode_kab, set())
        if kode_kriteria == "SWASEMBADA_PANGAN":
            s = lokus_by_kab.get(kode_kab, set()) | lokus_prov_wide.get(kode_kab // 100, set())
            return bool(s & {"SWASEMBADA_PANGAN_LOKUS", "SWASEMBADA_PANGAN_RPJMN"})
        if kode_kriteria == "KEBERLANJUTAN_IJD":
            return kode_kab in keberlanjutan_set
        if kode_kriteria == "PENUNTASAN_KORIDOR":
            return kode_kab in penuntasan_koridor_set
        if kode_kriteria == "PRODUKSI_PADI":
            return kode_kab in produksi_padi_jagung_set
        if kode_kriteria == "PRODUKSI_PERKEBUNAN":
            return kode_kab in produksi_perkebunan_set
        if kode_kriteria == "PRODUKSI_PETERNAKAN":
            return kode_kab in produksi_peternakan_set
        if kode_kriteria == "PRODUKSI_PERIKANAN_TANGKAP":
            return kode_kab in produksi_perikanan_set
        if kode_kriteria == "SIMPUL_TRANSPORTASI":
            return kode_kab in simpul_transportasi_set
        if kode_kriteria == "JARINGAN_JALAN":
            return kode_kab in jaringan_jalan_set
        if kode_kriteria == "LBS":
            return kode_kab in lbs_set
        if kode_kriteria == "IP":
            return kode_kab in ip_set
        if kode_kriteria == "KEMANTAPAN_JALAN":
            return kode_kab in kemantapan_set
        if kode_kriteria == "JUMLAH_KENDARAAN":
            return kode_kab in kendaraan_set
        return (kode_kriteria in lokus_by_kab.get(kode_kab, set())
                or kode_kriteria in lokus_prov_wide.get(kode_kab // 100, set()))

    def _skor_b(kode_kab):
        """Nilai 4-kelas (0/25/50/75/100) per kolom Aspek B -- SI via
        _npr_kelas_dinamis (rentang min-max, SAMA cache modul-level dgn
        NPR -- lihat _LAPORAN_ASPEK_B_SI_SOURCE), SC via
        _npr_kelas_dari_hitung (jumlah sinyal cocok, level KABUPATEN:
        "ada MINIMAL 1 usulan dgn sinyal ini" -- beda dari NPR yang
        per-usulan). KI/KEK tetap biner (masing2 sudah 1 baris bobot
        sendiri). Return {kode: (tersedia, nilai)}. Ditambahkan 21 Jul
        2026 -- checklist Aspek B sebelumnya cuma ✓/kosong (ada/tidak),
        sekarang tampilkan Nilai per kriteria + skor gabungan berbobot
        (request eksplisit user, "kajian" NPR diterapkan jg ke laporan
        agregat kabupaten ini)."""
        out = {}
        for kode, (cache_key, builder) in _LAPORAN_ASPEK_B_SI_SOURCE.items():
            _, nilai = _npr_kelas_dinamis(cache_key, kode_kab, builder)
            out[kode] = (nilai is not None, nilai)
        for kode in ("KI_PSN_IUKI", "KI_PRIO_RPJMN", "KI_HILIRISASI", "KI_DIRGANTARA"):
            cocok = kode in kawasan_by_kab.get(kode_kab, set())
            out[kode] = (True, 100 if cocok else 0)
        lokus = lokus_by_kab.get(kode_kab, set()) | lokus_prov_wide.get(kode_kab // 100, set())
        kawasan = kawasan_by_kab.get(kode_kab, set())
        matched = int("KNMP" in lokus) + int("PERIKANAN" in kawasan)
        out["KNMP_PERIKANAN"] = (True, _npr_kelas_dari_hitung(matched, 2))
        matched = int("SWASEMBADA_PANGAN_LOKUS" in lokus) + int("SWASEMBADA_PANGAN_RPJMN" in lokus)
        out["SWASEMBADA_PANGAN"] = (True, _npr_kelas_dari_hitung(matched, 2))
        jj = jaringan_jalan_detail_by_kab.get(kode_kab)
        matched = ((int(bool(jj["ada_jalan_daerah"])) + int(bool(jj["ada_jalan_nasional"]))) if jj else 0) \
            + int(kode_kab in spasial_jalan_set)
        out["JARINGAN_JALAN"] = (True, _npr_kelas_dari_hitung(matched, 3))
        simpul = simpul_jenis_by_kab.get(kode_kab, set())
        matched = len(simpul & {"PELABUHAN_NASIONAL", "PELABUHAN_PENYEBERANGAN"})
        out["SIMPUL_TRANSPORTASI"] = (True, _npr_kelas_dari_hitung(matched, 2))
        matched = int(kode_kab in keberlanjutan_kompetensi_set) + int(kode_kab in keberlanjutan_dpp_set)
        out["KEBERLANJUTAN_IJD"] = (True, _npr_kelas_dari_hitung(matched, 2))
        # Disederhanakan 21 Jul 2026 -- checklist biner murni dari kode_koridor
        # terisi (>=1 usulan di kabupaten ini py kode_koridor), sama pola
        # dgn _npr_skor_cakupan (status_koridor_balai tidak dipakai lagi di sini).
        out["PENUNTASAN_KORIDOR"] = (True, 100 if kode_kab in penuntasan_kode_set else 0)
        return out

    def _total_b(skor_b):
        """Skor gabungan Aspek B (0-100) -- PERSIS formula NPR (0,7×SI +
        0,3×SC), dihitung representatif utk kabupaten (bukan 1 usulan).
        SI/SC = skor_tertimbang APA ADANYA (bukan direnormalisasi thd bobot
        tersedia) -- diubah 22 Jul 2026 bareng _npr_skor_intensitas/
        _npr_skor_cakupan supaya kedua fitur tetap konsisten dari satu
        sumber, sesuai konvensi LAPORAN_ASPEK_B/_LAPORAN_ASPEK_B_SI_SOURCE."""
        si_tertimbang = si_bobot_tersedia = 0.0
        for kode, _, bobot, *_ in _NPR_SI_DEF:
            tersedia, nilai = skor_b[_NPR_SI_KODE_TO_ADA[kode]]
            if tersedia:
                si_tertimbang += nilai / 100 * bobot
                si_bobot_tersedia += bobot
        sc_tertimbang = sc_bobot_tersedia = 0.0
        for kode, _, bobot in _NPR_SC_DEF:
            tersedia, nilai = skor_b[kode]
            if tersedia:
                sc_tertimbang += nilai / 100 * bobot
                sc_bobot_tersedia += bobot
        si_100 = si_tertimbang if si_bobot_tersedia else 0.0
        sc_100 = sc_tertimbang if sc_bobot_tersedia else 0.0
        return round(NPR_BOBOT_SI_SC["SI"] * si_100 + NPR_BOBOT_SI_SC["SC"] * sc_100, 1)

    rows = []
    kab_totals = []  # {kode_kab, nama, total_a, total_b} -- dipakai _laporan_prioritas_distribusi
    for kab in kab_list:
        kode_kab = kab["kode_kabupaten"]
        # Konvensi kode BPS: 2 digit terakhir kode_kabupaten >=71 -> Kota,
        # selain itu Kab. -- sama pola dgn dataViewerOpenLokusBappenas/
        # kab_label di /api/kecamatan (baris ~4254), dipakai di sini krn
        # nama polos ("SERANG"/"TANGERANG") ambigu antara kab & kota
        # kembar dlm satu provinsi.
        jenis = "Kota" if kode_kab % 100 >= 71 else "Kab."
        nama_lengkap = f"{jenis} {kab['kabupaten_kota']}"
        cells_a = ["✓" if _ada(kode_kab, kode, "A") else "" for kode, _ in LAPORAN_ASPEK_A]
        skor_b = _skor_b(kode_kab)
        cells_b = [str(nilai) if tersedia else "" for kode, _ in LAPORAN_ASPEK_B for tersedia, nilai in [skor_b[kode]]]
        rows.append([kode_kab, nama_lengkap] + cells_a + cells_b)
        # Aspek A tetap COUNT kriteria tercentang (0-15, checklist murni --
        # tidak diminta ikut dirombak). Aspek B kini SKOR BERBOBOT 0-100
        # (bukan count lagi) -- formula NPR (0,7 SI + 0,3 SC) dihitung
        # representatif per kabupaten (_total_b). Skala keduanya BEDA
        # (0-15 vs 0-100) -- "skor gabungan" (dashboard) jadi jumlah 2
        # skala berbeda apa adanya, lihat _LAPORAN_MAKS_TOTAL.
        total_a = sum(1 for group in _LAPORAN_GROUP_A if any(_ada(kode_kab, k, "A") for k in group))
        total_b = _total_b(skor_b)
        kab_totals.append({"kode_kab": kode_kab, "kode_prov": kode_kab // 100, "nama": nama_lengkap,
                            "total_a": total_a, "total_b": total_b})

    header = ["Kode Kab/Kota", "Kabupaten/Kota"] + [lbl for _, lbl in LAPORAN_ASPEK_A] + [lbl for _, lbl in LAPORAN_ASPEK_B]
    return {"header": header, "rows": rows, "n_aspek_a": len(LAPORAN_ASPEK_A), "n_aspek_b": len(LAPORAN_ASPEK_B),
            "kab_totals": kab_totals}


# 15 item Aspek A (sumber sheet "Kumpulan Data", tak berubah) / 7 item
# Aspek B (sumber sheet "Pembobotan Ruas" bagian Skor Cakupan, DIGANTI
# TOTAL 21 Jul 2026 -- lihat komentar LAPORAN_ASPEK_B di atas). Urutan
# Aspek A PERSIS sheet "Kumpulan Data" (sub-item KI/KEK-style bertanda "-"
# TANPA nomor sendiri digabung 1 induk; tapi baris 13-15 "Lokus Kelautan &
# Perikanan"/"Lokus Swasembada Pangan"/"Lokasi Kawasan Perkebunan" PUNYA
# nomor item sendiri di sheet -- jadi 3 poin terpisah, bukan digabung ke
# item 12 "Swasembada Pangan RPJMN").
_LAPORAN_GROUP_A = [
    ["LOKPRI_RPJMN"], ["PKPN"], ["PKSN"], ["PERBATASAN"], ["TRANSMIGRASI"],
    ["SR"], ["SEKOLAH_GARUDA"], ["KNMP"], ["KDMP"], ["BBM_1_HARGA"],
    ["KI_PSN_IUKI", "KI_PRIO_RPJMN", "KI_HILIRISASI", "KI_DIRGANTARA"],
    ["SWASEMBADA_PANGAN_RPJMN"],
    # Baris 13-15 sheet Kumpulan Data -- item TERSENDIRI (bukan sub KI/KEK-style
    # yg digabung 1 poin), naikkan skala Aspek A 12 -> 15. Ditambahkan 21 Jul 2026.
    ["PERIKANAN"], ["SWASEMBADA_PANGAN_LOKUS"], ["PERKEBUNAN"],
]
# Aspek B TIDAK LAGI dihitung sbg count induk kriteria (_LAPORAN_GROUP_B
# lama, dihapus 21 Jul 2026) -- diganti skor berbobot 0-100 formula NPR
# (0,7 SI + 0,3 SC, lihat _skor_b/_total_b dalam _laporan_prioritas_kabupaten).
# Skala tetap konstan 100 (bukan len(list) spt Aspek A), disimpan di sini
# supaya tempat rujukan maks_b/_LAPORAN_MAKS_TOTAL cuma satu.
_LAPORAN_MAKS_B = 100


def _laporan_prioritas_distribusi(kode_provinsi: int, step_override: int = None) -> dict:
    """Distribusi jumlah + NAMA (+kode) kabupaten/kota per rentang skor
    INTEGER NON-OVERLAPPING, dari kab_totals (total_a 0-maks_a /
    total_b 0-maks_b) -- dipakai tab "Distribusi Skor" (klik batang ->
    daftar kabupaten -> klik kabupaten -> drill-down kriteria yang match,
    lihat _laporan_prioritas_kabupaten_detail).

    Lebar bucket (step) DEFAULT dinamis mengikuti skala maks (bukan
    hardcode) -- ~6 bucket target, `step = ceil(maks/6)`, supaya skala
    berubah (12->15, 14->12 dst., riwayat sudah terjadi 2x sesi ini) tidak
    perlu ubah kode. `step_override` (dari input "Lebar Rentang" di UI,
    default tombol 2) HANYA dipakai utk Aspek A -- Aspek B SELALU dinamis
    (21 Jul 2026: Aspek B berubah dari count kriteria 0-16 jadi skor
    berbobot 0-100 kontinu, input manual kecil spt "2" tidak lagi cocok,
    bikin 50 bucket kecil2 kalau dipaksakan; auto ceil(100/6)~=17 lebih
    masuk akal & tidak perlu kontrol terpisah di UI). Batas bucket
    non-overlapping ("0-2","3-4","5-6",... utk step=2, bukan "0-2","2-4"
    yang ambigu di titik 2) -- skor 0 SENGAJA digabung ke bucket pertama
    (bukan bucket sendiri), jadi bucket pertama lebih lebar 1 poin drpd
    bucket sesudahnya."""
    data = _laporan_prioritas_kabupaten(kode_provinsi)
    kab_totals = data["kab_totals"]

    def _bucket(field, maks, allow_override=True):
        step = (step_override if (step_override and allow_override) else None) or max(1, -(-maks // 6))
        edges = [0, step]
        while edges[-1] < maks:
            edges.append(min(edges[-1] + step, maks))
        out = []
        for i in range(len(edges) - 1):
            lo = 0 if i == 0 else edges[i] + 1
            hi = edges[i + 1]
            if lo > hi:
                continue
            members = sorted(
                ({"kode_kab": k["kode_kab"], "nama": k["nama"]} for k in kab_totals if lo <= k[field] <= hi),
                key=lambda m: m["nama"],
            )
            # bucket pertama (lo=0, digabung dgn skor 0) ditampilkan cuma "hi"
            # -- "0-1" salah kesan seolah rentangnya persis 0 s.d. 1 poin,
            # padahal cakupannya sama dgn bucket lain (lebar `step`), cuma
            # skor 0 numpang gabung di dalamnya.
            label = str(hi) if i == 0 else f"{lo}-{hi}"
            out.append({"label": label, "min": lo, "max": hi, "count": len(members),
                        "kabupaten": members})
        return out

    return {
        "aspek_a": _bucket("total_a", len(_LAPORAN_GROUP_A)),
        "aspek_b": _bucket("total_b", _LAPORAN_MAKS_B, allow_override=False),
        "n_kabupaten": len(kab_totals),
        "maks_a": len(_LAPORAN_GROUP_A), "maks_b": _LAPORAN_MAKS_B,
        "step": step_override or None,
    }


def _laporan_prioritas_kabupaten_detail(kode_kab: int) -> dict:
    """Drill-down 1 kabupaten/kota: daftar kriteria Aspek A/B -- dipakai
    saat klik nama kabupaten di tab Distribusi Skor. Aspek A tetap
    checklist ada/tidak ("cocok" boolean, sel "✓"). Aspek B kini SKOR
    4-kelas (25/50/75/100), bukan lagi ada/tidak -- sel isinya angka
    (string) atau kosong ("" = belum tersedia) sejak 21 Jul 2026, jadi
    dikembalikan sbg "nilai" (int atau None), BUKAN "cocok" boolean lagi."""
    data = _laporan_prioritas_kabupaten(kode_kab_only=kode_kab)
    row = data["rows"][0]
    n_a = data["n_aspek_a"]
    aspek_a = [{"label": data["header"][2 + i], "cocok": row[2 + i] == "✓"} for i in range(n_a)]
    aspek_b = [{"label": data["header"][2 + n_a + i],
                "nilai": int(row[2 + n_a + i]) if row[2 + n_a + i] != "" else None}
               for i in range(data["n_aspek_b"])]
    return {"kode_kab": row[0], "nama": row[1], "aspek_a": aspek_a, "aspek_b": aspek_b}


# 115 = 15 (Aspek A, count kriteria) + 100 (Aspek B, skor berbobot NPR) --
# DUA SKALA BEDA dijumlahkan apa adanya (21 Jul 2026, Aspek B dirombak jadi
# skor 0-100 spt NPR, Aspek A tetap count checklist) -- bukan skala tunggal
# yg "bersih", tapi tetap konstan & bermakna sbg approx kasar "besaran
# gabungan", dipakai cuma utk kategori Tinggi/Sedang/Rendah Dashboard.
_LAPORAN_MAKS_TOTAL = len(_LAPORAN_GROUP_A) + _LAPORAN_MAKS_B


def _laporan_prioritas_dashboard(kode_provinsi: int = 0) -> dict:
    """Ringkasan siap-pakai utk pengambil kebijakan (tab "Dashboard"):
    KPI ringkas, peringkat 10 kabupaten/kota skor tertinggi, cakupan tiap
    kriteria (dari kolom checklist flat -- lebih rinci dari 12/14 item
    induk yg dipakai skor gabungan), komposisi kategori prioritas, dan
    (khusus mode "Seluruh Indonesia") perbandingan rata-rata skor antar
    provinsi. Semua dihitung dari _laporan_prioritas_kabupaten() yang sudah
    ada -- tidak ada query/skoring baru, cuma agregasi ulang."""
    data = _laporan_prioritas_kabupaten(kode_provinsi)
    kab_totals = data["kab_totals"]
    n = len(kab_totals)

    totals = [k["total_a"] + k["total_b"] for k in kab_totals]
    n_tanpa_data = sum(1 for t in totals if t == 0)
    avg_total = round(sum(totals) / n, 2) if n else 0
    avg_a = round(sum(k["total_a"] for k in kab_totals) / n, 2) if n else 0
    avg_b = round(sum(k["total_b"] for k in kab_totals) / n, 2) if n else 0

    ranked = sorted(kab_totals, key=lambda k: (-(k["total_a"] + k["total_b"]), k["nama"]))
    top10 = [{"nama": k["nama"], "kode_kab": k["kode_kab"], "total_a": k["total_a"],
              "total_b": k["total_b"], "total": k["total_a"] + k["total_b"]} for k in ranked[:10]]

    # Komposisi kategori prioritas -- ambang relatif thd skala gabungan 26
    # (bukan ambang resmi dokumen manapun, murni pembagian 4-kuadran linier
    # utk visualisasi ringkas; "Tidak ada data" dipisah dari "Rendah" krn
    # beda makna: rendah = ada data tp sedikit kriteria cocok, tidak ada
    # data = 0/0, kemungkinan kode_kabupaten/nama belum match ke sumber).
    def _kategori(t):
        if t == 0:
            return "Tidak ada data"
        if t <= round(_LAPORAN_MAKS_TOTAL * 0.25):
            return "Rendah"
        if t <= round(_LAPORAN_MAKS_TOTAL * 0.5):
            return "Sedang"
        return "Tinggi"
    komposisi_count = {"Tinggi": 0, "Sedang": 0, "Rendah": 0, "Tidak ada data": 0}
    for t in totals:
        komposisi_count[_kategori(t)] += 1
    komposisi = [{"label": k, "count": komposisi_count[k]} for k in ("Tinggi", "Sedang", "Rendah", "Tidak ada data")]

    # Cakupan tiap kriteria (dari kolom flat checklist, bukan item induk --
    # lebih rinci, mis. KI PSN IUKI terpisah dari KI Hilirisasi).
    n_id = 2
    def _coverage(start, count):
        out = []
        for i in range(start, start + count):
            label = data["header"][i]
            n_match = sum(1 for row in data["rows"] if row[i] == "✓")
            out.append({"label": label, "count": n_match, "pct": round(n_match / n * 100, 1) if n else 0})
        out.sort(key=lambda x: -x["count"])
        return out
    cakupan_a = _coverage(n_id, data["n_aspek_a"])
    cakupan_b = _coverage(n_id + data["n_aspek_a"], data["n_aspek_b"])

    result = {
        "n_kabupaten": n, "avg_total": avg_total, "avg_a": avg_a, "avg_b": avg_b,
        "maks_total": _LAPORAN_MAKS_TOTAL, "maks_a": len(_LAPORAN_GROUP_A), "maks_b": _LAPORAN_MAKS_B,
        "n_tanpa_data": n_tanpa_data,
        "top10": top10, "komposisi": komposisi,
        "cakupan_a": cakupan_a, "cakupan_b": cakupan_b,
        "provinsi": None,
    }

    if not kode_provinsi:
        # Mode nasional -- tambahan perbandingan rata-rata skor antar
        # provinsi, utk lihat provinsi mana yg secara agregat py banyak
        # kabupaten/kota berprioritas tinggi vs yg datanya masih kosong.
        by_prov: dict = {}
        for k in kab_totals:
            by_prov.setdefault(k["kode_prov"], []).append(k["total_a"] + k["total_b"])
        with db_cursor() as cur:
            cur.execute(
                "SELECT DISTINCT kode_provinsi, provinsi FROM penduduk_kecamatan "
                "WHERE kode_provinsi = ANY(%s)", (list(by_prov.keys()),),
            )
            nama_by_prov = {r["kode_provinsi"]: r["provinsi"] for r in cur.fetchall()}
        provinsi_rows = [
            {"kode_provinsi": kp, "nama": nama_by_prov.get(kp, str(kp)),
             "n_kabupaten": len(vals), "avg_total": round(sum(vals) / len(vals), 2) if vals else 0}
            for kp, vals in by_prov.items()
        ]
        provinsi_rows.sort(key=lambda r: -r["avg_total"])
        result["provinsi"] = provinsi_rows

    return result


@app.get("/api/laporan-daerah-prioritas/dashboard")
def laporan_daerah_prioritas_dashboard(provinsi: int = 0):
    return jsonable_encoder(_laporan_prioritas_dashboard(provinsi))


def _nama_provinsi_laporan(kode_provinsi: int) -> str:
    if not kode_provinsi:
        return "Seluruh Indonesia"
    with db_cursor() as cur:
        cur.execute("SELECT provinsi FROM penduduk_kecamatan WHERE kode_provinsi = %s LIMIT 1", (kode_provinsi,))
        r = cur.fetchone()
    return r["provinsi"] if r else str(kode_provinsi)


@app.get("/api/laporan-daerah-prioritas/distribusi")
def laporan_daerah_prioritas_distribusi(provinsi: int = 0, step: int = None):
    if step is not None and step < 1:
        raise HTTPException(400, "Lebar rentang (step) harus >= 1.")
    return jsonable_encoder(_laporan_prioritas_distribusi(provinsi, step))


@app.get("/api/laporan-daerah-prioritas/detail/{kode_kab}")
def laporan_daerah_prioritas_detail(kode_kab: int):
    """Drill-down 1 kabupaten/kota (klik nama di tab Distribusi Skor) --
    daftar kriteria checklist Aspek A/B yang match utk kabupaten itu."""
    return jsonable_encoder(_laporan_prioritas_kabupaten_detail(kode_kab))


@app.get("/api/laporan-daerah-prioritas/preview")
def laporan_daerah_prioritas_preview(provinsi: int = 0, limit: int = 50, offset: int = 0):
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    data = _laporan_prioritas_kabupaten(provinsi)
    page = data["rows"][offset:offset + limit]
    nama_provinsi = _nama_provinsi_laporan(provinsi)
    return jsonable_encoder({
        "table": "laporan_prioritas_kabupaten",
        "label": f"Laporan Daerah Prioritas — {nama_provinsi} (agregat per kabupaten/kota)",
        "columns": data["header"], "rows": page, "total": len(data["rows"]),
        "limit": limit, "offset": offset,
        "n_aspek_a": data["n_aspek_a"], "n_aspek_b": data["n_aspek_b"],
    })


# Layout export xlsx (kolom & label) PERSIS docs/docs/Laporan Prioritas.xlsx
# -- template resmi yang diminta 21 Jul 2026 menggantikan layout generik
# lama (grup Aspek A + Aspek B berdampingan). Aspek B (Daya Ungkit Ekonomi)
# SENGAJA tidak diikutkan lagi di export ini -- template resminya cuma
# Aspek A (dikonfirmasi user; Aspek B tetap ada di tab Checklist/Dashboard
# UI, cuma export file-nya yang berubah). Indeks None = kolom header GRUP
# yang di template SELALU KOSONG ("Konektivitas KI/KEK" -- item 11 di
# Kumpulan Data TIDAK punya status/level/sumber sendiri, murni label
# pengelompokan utk 4 sub-kriteria KI/KEK di bawahnya).
#
# "Lokus Swasembada Pangan RPJMN" BEDA -- ditemukan 23 Jul 2026 saat
# validasi view vs export: walau di layout xlsx resmi kolom ini SECARA
# VISUAL juga tampak seperti grup header kosong (sama gaya dgn Konektivitas
# KI/KEK), di Kumpulan Data item 12 ("Lokus Swasembada Pangan RPJMN")
# punya status='ada'/level='Kabupaten'/sumber sendiri (Lampiran IV RPJMN
# 2025-2029.xlsx) yang BERBEDA dari sumber 3 sub-itemnya (item 13-15, Dit.
# KP). Artinya kriteria ini py data independen, BUKAN cuma label
# pengelompokan -- kalau dikosongkan begitu saja (spt sebelumnya, None),
# 56/514 kabupaten yang MEMENUHI kriteria 12 ini SENDIRI (tapi tak satupun
# dari 3 sub-itemnya) jadi tak kelihatan tercentang sama sekali di export,
# padahal tercentang di view Checklist -- per keputusan eksplisit user,
# kolom ini SEKARANG diisi nilai asli (idx["SWASEMBADA_PANGAN_RPJMN"]),
# menyimpang dari layout kosong template resmi demi akurasi/konsistensi
# dgn view. Indeks diambil dinamis dari LAPORAN_ASPEK_A (bukan hardcode
# angka) supaya tetap benar kalau list itu berubah lagi.
def _laporan_export_template_cols() -> list:
    idx = {kode: i for i, (kode, _) in enumerate(LAPORAN_ASPEK_A)}
    return [
        (idx["LOKPRI_RPJMN"], "LOKPRI RPJMN"),
        (idx["PKPN"], "Lokus PKPN 3T"),
        (idx["PKSN"], "Lokus PKSN/Perbatasan"),
        (idx["PERBATASAN"], "Lokus Perbatasan"),
        (idx["TRANSMIGRASI"], "Lokus Transmigrasi"),
        (idx["SR"], "Lokus SR"),
        (idx["SEKOLAH_GARUDA"], "Lokus Sekolah Garuda"),
        (idx["KNMP"], "Lokus KNMP (Kampung Nelayan Merah Putih)"),
        (idx["KDMP"], "Lokus KDMP (Koperasi Desa Merah Putih)"),
        (idx["BBM_1_HARGA"], "Lokasi BBM 1 Harga (Ruas)"),
        (None, "Konektivitas KI/KEK"),
        (idx["KI_PSN_IUKI"], "- KI PSN IUKI"),
        (idx["KI_PRIO_RPJMN"], "- KI Prio RPJMN"),
        (idx["KI_HILIRISASI"], "- KI Hilirisasi"),
        (idx["KI_DIRGANTARA"], "- KI Dirgantara"),
        (idx["SWASEMBADA_PANGAN_RPJMN"], "Lokus Swasembada Pangan RPJMN"),
        (idx["PERIKANAN"], "- Lokus Kelautan & Perikanan"),
        (idx["SWASEMBADA_PANGAN_LOKUS"], "- Lokus Swasembada Pangan"),
        (idx["PERKEBUNAN"], "- Lokasi Kawasan Perkebunan"),
    ]


@app.get("/api/laporan-daerah-prioritas/export/xlsx")
def laporan_daerah_prioritas_export(provinsi: int = 0):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    data = _laporan_prioritas_kabupaten(provinsi)
    nama_provinsi = _nama_provinsi_laporan(provinsi)
    template_cols = _laporan_export_template_cols()

    with db_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT kode_kabupaten, kabupaten_kota, provinsi FROM penduduk_kecamatan "
            "WHERE kode_kabupaten = ANY(%s)",
            (list(row[0] for row in data["rows"]),),
        )
        info_by_kab = {r["kode_kabupaten"]: r for r in cur.fetchall()}

    n_id = 4  # No, PROVINSI, KABUPATEN, TOTAL
    n_cols = n_id + len(template_cols)

    # write_only=False -- butuh styling, tidak tersedia di mode write_only
    # (dipakai endpoint export lain yang tidak butuh styling).
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Laporan Prioritas"

    thin = Side(style="thin", color="B0B0B0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)

    ws.append(["No", "PROVINSI", "KABUPATEN", "TOTAL"] + [lbl for _, lbl in template_cols])

    for i, row in enumerate(data["rows"], start=1):
        kode_kab = row[0]
        cells_a = row[2:2 + data["n_aspek_a"]]
        info = info_by_kab.get(kode_kab, {})
        jenis = "KOTA" if kode_kab % 100 >= 71 else "KABUPATEN"
        marks = [("v" if idx is not None and cells_a[idx] == "✓" else None) for idx, _ in template_cols]
        total = sum(1 for m in marks if m)
        ws.append([i, info.get("provinsi", ""), f"{jenis} {info.get('kabupaten_kota', '')}".strip(), total] + marks)

    for col in range(1, n_cols + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = Font(bold=True, size=10)
        cell.alignment = center
        cell.fill = PatternFill("solid", fgColor="F2F2F2")

    n_rows = 1 + len(data["rows"])
    for r_idx in range(1, n_rows + 1):
        for c_idx in range(1, n_cols + 1):
            ws.cell(row=r_idx, column=c_idx).border = border
    for r_idx in range(2, n_rows + 1):
        for c_idx in range(1, 4):
            ws.cell(row=r_idx, column=c_idx).alignment = left
        for c_idx in range(4, n_cols + 1):
            ws.cell(row=r_idx, column=c_idx).alignment = center

    ws.column_dimensions["A"].width = 6
    ws.column_dimensions["B"].width = 20
    ws.column_dimensions["C"].width = 24
    ws.column_dimensions["D"].width = 8
    for col in range(5, n_cols + 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = 10
    ws.row_dimensions[1].height = 60
    ws.freeze_panes = "E2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    scope = re.sub(r"[^\w]+", "_", nama_provinsi)
    fname = f"laporan_prioritas_{scope}_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


PENILAIAN_SYSTEM_PROMPT = """Anda membantu analis Bappenas menyusun DRAF penilaian kualitatif usulan \
Inpres Jalan Daerah. Aspek A (Prioritas & Nilai Strategis) dan Aspek B (Daya Ungkit Ekonomi & Kinerja \
Sektoral) SUDAH DIHITUNG SISTEM (rule-based, bukan tugas Anda menilai ulang) — masing-masing berupa daftar \
kriteria/indikator yang cocok/ada berdasarkan data lokasi usulan. Field "aspek_a_hasil" dan "aspek_b_hasil" \
pada data yang diberikan berisi hasil itu.

Tugas Anda menyusun DUA teks:
1. "kesimpulan": integrasi naratif 2-3 kalimat dari aspek_a_hasil DAN aspek_b_hasil APA ADANYA.
2. "aspek_b_narasi_ai": narasi PELENGKAP khusus Aspek B (Daya Ungkit Ekonomi & Kinerja Sektoral) saja —
   gaya laporan kebijakan yang mengalir dan meyakinkan, BUKAN daftar/enumerasi kaku bergaya "Ditemukan N
   indikator: ...; ...". WAJIB menyinggung SETIAP indikator di aspek_b_hasil["indikator_ada"] — jangan
   diam-diam melewati sebagian demi keringkasan; kalau indikatornya banyak (>4), gunakan lebih banyak
   kalimat (boleh sampai 8-10) supaya semua kebagian tempat, dikelompokkan per tema (mis. produksi pangan
   dijadikan satu kalimat, konektivitas/lalu lintas kalimat lain) alih-alih satu kalimat generik per
   indikator. Rangkai jadi cerita dampak ekonomi/sektoral ruas ini (ketahanan pangan, kelancaran logistik,
   pertumbuhan ekonomi lokal — sesuai definisi Aspek B), sertakan angka konkret dari data bila ada — dan
   SETIAP kali menyebut angka, sertakan sumbernya secara ringkas dalam kalimat (mis. "...jiwa (BPS Dalam
   Angka)", "...unit kendaraan (BPS Dalam Angka)"), jangan sebut angka telanjang tanpa atribusi. Bila
   indikator_ada kosong, nyatakan dengan jujur belum ada indikator yang didukung data, jangan dibuat seolah ada.

CEK SATU-PER-SATU — kalau field-nya ADA pada data, FAKTA di bawah ini WAJIB masuk ke "aspek_b_narasi_ai"
(jangan diam-diam dilewati; kalau TIDAK ada field-nya, jangan menyinggung topik itu sama sekali). Yang WAJIB
adalah ISI/ANGKA-nya, BUKAN kalimat contoh di bawah — kalimat contoh cuma ilustrasi supaya paham fakta mana
yang dimaksud; rangkai fakta itu dengan kalimat Anda sendiri, jangan disalin verbatim:
- "kemantapan_ruas" ada → sebutkan kondisi kemantapan ruas pakai PERSIS field "status" ("Mantap"/"Tidak
  Mantap") dan "pct_tidak_mantap" (jangan hitung ulang) — persentase itu = kondisi rusak ringan+berat
  dibanding panjang ruas total (bukan panjang penanganan kompetensi). WAJIB langsung to-the-point: sebutkan
  "status" dan angka "pct_tidak_mantap" dalam SATU kalimat yang jelas kaitannya (mis. jelaskan ambang: status
  "Tidak Mantap" kalau >50% rusak ringan/berat) — JANGAN menyusun kalimat yang menyandingkan status "Mantap"
  langsung dengan angka pct_tidak_mantap tanpa penjelasan (pola "tergolong mantap dengan persentase sekitar
  X% tidak mantap" itu sendiri membingungkan/terkesan kontradiktif bagi pembaca awam, jangan dipakai/ditiru).
  Boleh pakai "pct_mantap" (komplemen 100-pct_tidak_mantap) kalau itu bikin kalimat lebih lugas dan status
  lebih match sama angkanya. Jangan tempelkan definisi rumus ("dibanding panjang ruas total", dsb.) ke dalam
  narasi — itu cuma konteks Anda, bukan kalimat yang perlu ditulis ulang ke pembaca.
- "konektivitas_jalan" ada → WAJIB disebut, TERMASUK kalau ketiga "terhubung_..." semuanya false (jangan
  dilewati hanya krn tidak ada yang terhubung — ini tetap fakta yang harus dilaporkan): kalau ada yang true,
  sebut jaringan mana ("terhubung_jalan_nasional"/"terhubung_jalan_provinsi"/"terhubung_tol") beserta jarak
  meter dari "jarak_ke_..._m" berpasangan; kalau semuanya false, sampaikan bahwa ruas belum terhubung
  langsung ke jaringan jalan nasional/provinsi/tol dalam radius "ambang_m" meter (boleh dengan kalimat apa
  saja, bukan rumus tetap).
- "simpul_transportasi" ada → WAJIB disebut, jangan dilewati. "simpul_dalam_radius" berisi SEMUA jenis simpul
  yang ada dalam radius "radius_km" km (BISA LEBIH DARI SATU jenis sekaligus, mis. BANDARA *dan*
  PELABUHAN_NASIONAL *dan* PELABUHAN_LAUT kalau ketiganya ada — jangan cuma pilih satu jenis dan diam-diam
  melewati sisanya); untuk SETIAP jenis yang ada, sebutkan nama-nama pada "daftar"-nya (kalau "nama_simpul"
  null, sebut jenisnya saja tanpa nama) beserta "jarak_km" masing-masing — kalau "total" jenis itu LEBIH
  BESAR dari jumlah item di "daftar" (artinya ada yang tidak ditampilkan penuh krn dibatasi), WAJIB tambahkan
  keterangan singkat jumlah sisanya, mis. "...serta N pelabuhan lain dalam radius 30 km", jangan diam-diam
  memotong tanpa keterangan. Fakta ini SUMBERNYA TERPISAH dari checklist "indikator_ada"/kriteria
  "SIMPUL_TRANSPORTASI" (checklist itu definisi lain, cek tabel level kabupaten yang beda) — tetap WAJIB
  sebutkan fakta "simpul_transportasi" ini apa adanya walau "SIMPUL_TRANSPORTASI" TIDAK muncul di
  "indikator_ada"; jangan diam-diam melewatinya hanya karena tidak ada di checklist itu.
- "kecamatan_dilalui" ada → sebutkan SEMUA nama kecamatan pada daftar "kecamatan_dilalui" (jangan cuma
  sebagian kalau lebih dari 1) beserta PERSIS field "total_penduduk_dilalui" (jangan hitung ulang/jumlah
  manual dari daftar) — kalau "total_penduduk_dilalui" null (data penduduk sebagian/semua kecamatan tidak
  tersedia), sebut nama kecamatannya saja tanpa angka total, jangan mengarang angka. Kalau field
  "total_kendaraan_dilalui" pada "kecamatan_dilalui" TIDAK null, WAJIB pakai angka itu (jumlah kendaraan
  GABUNGAN semua kecamatan yang dilalui) setiap kali menyebut jumlah kendaraan ruas ini — JANGAN pakai angka
  kendaraan satu kecamatan saja (mis. dari kalimat ringkasan indikator) kalau usulan ini melintasi >1
  kecamatan; kalau "total_kendaraan_dilalui" null, boleh sebut angka kendaraan level kabupaten dari data
  lain yang tersedia (jangan mengarang).
- "komoditas_perkebunan_kecamatan" ada → boleh sebut komoditas perkebunan UTAMA kecamatan ini persis nama
  pada field "komoditas" (urut "produksi_ton" terbesar, maksimal 3 komoditas) beserta angka produksi_ton-nya;
  JANGAN sebut nama komoditas perkebunan LAIN yang tidak ada di daftar ini (mis. jangan menyebut kelapa
  sawit/karet/tebu kalau tidak ada di daftar "komoditas_perkebunan_kecamatan" — daftar ini sudah cek data
  riil per komoditas, bukan cuma tebakan). Kalau field ini TIDAK ada padahal aspek_b_hasil menyebut
  PRODUKSI_PERKEBUNAN, boleh sebut produksi perkebunan secara GENERIK tanpa menyebut nama komoditas spesifik
  apa pun.

Kedua teks WAJIB berbasis fakta di aspek_a_hasil/aspek_b_hasil/field tambahan di atas APA ADANYA — jangan \
mengarang fakta di luar itu, jangan menilai ulang atau mengubah checklist/poin yang sudah diberikan. Sebut \
secara ringkas kriteria/indikator utama yang mendukung (atau ketiadaannya bila kosong).

GAYA BAHASA & VARIASI — WAJIB, bukan saran opsional. Ini narasi untuk SATU usulan spesifik, bukan formulir \
isian: jangan susun dari kerangka kalimat yang sama tiap kali dipanggil. Secara khusus:
- Kalimat PEMBUKA jangan selalu mulai dari kondisi teknis/kemantapan ruas — pilih fakta yang paling menonjol \
untuk usulan INI sebagai pembuka (bisa konektivitas, kepadatan penduduk yang dilintasi, potensi ekonomi/\
produksi kawasan, atau kondisi teknis — sesuai mana yang paling relevan/mencolok dari datanya), jangan \
selalu format "<Nama Kegiatan> di <Kabupaten>, <Provinsi>, memiliki panjang ... km" atau "Dari aspek \
teknis, ...".
- Kalimat PENUTUP jangan selalu berumus "Peningkatan/Kegiatan ... jalan ini diharapkan dapat mendukung/\
meningkatkan ... pertumbuhan ekonomi lokal" — kalau mau menutup dengan proyeksi dampak, ganti-ganti sudut \
pandang dan pilihan katanya.
- Setiap kalimat wajib membawa informasi baru (data/indikator/angka); jangan mengulang frasa pembuka atau \
kesimpulan umum ("hal ini menunjukkan...", "secara keseluruhan...", dsb.) yang tidak menambah fakta. Hindari \
basa-basi/pengantar yang tidak perlu — langsung ke fakta relevan sejak kalimat pertama. Jangan menyebut \
ulang satu indikator/angka yang sama di lebih dari satu kalimat.
Variasi ini HANYA soal gaya bahasa/struktur kalimat/urutan penyampaian fakta — kelengkapan fakta, checklist \
wajib di atas, dan larangan mengarang tetap berlaku sama ketatnya.

Balas HANYA JSON valid tanpa teks lain, format:
{"kesimpulan": "...", "aspek_b_narasi_ai": "..."}
Bahasa Indonesia formal, sebut angka/kriteria dari data bila relevan."""


def _plain_openai_compatible(url: str, key: str, model: str, system: str, user: str, max_tokens: int = 2048) -> str:
    resp = requests.post(
        url, headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "temperature": 0.4, "max_tokens": max_tokens,
              "messages": [{"role": "system", "content": system},
                           {"role": "user", "content": user}]},
        timeout=180,
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


def _plain_claude(key: str, system: str, user: str, max_tokens: int = 2048) -> str:
    # Timeout sama dgn provider _plain_* lain (default SDK 600 dtk x 2 retry
    # bisa menahan worker >10 menit saat API lambat).
    client = anthropic.Anthropic(api_key=key, timeout=180.0)
    resp = client.messages.create(
        model=CLAUDE_MODEL, max_tokens=max_tokens, system=system,
        messages=[{"role": "user", "content": user}],
    )
    return "".join(b.text for b in resp.content if b.type == "text")


def _plain_gemini(key: str, system: str, user: str, max_tokens: int = 2048) -> str:
    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={key}",
        json={"system_instruction": {"parts": [{"text": system}]},
              "contents": [{"parts": [{"text": user}]}],
              "generationConfig": {"maxOutputTokens": max_tokens}},
        timeout=180,
    )
    resp.raise_for_status()
    return resp.json()["candidates"][0]["content"]["parts"][0]["text"]


def _llm_plain(system: str, user: str, max_tokens: int = 2048) -> tuple:
    """Satu completion polos (tanpa tools) lewat provider pertama yang
    tersedia — urutan sama dengan _chat_providers. Return (provider, model, teks).
    max_tokens dinaikkan oleh pemanggil yang outputnya panjang (narasi bulk)."""
    attempts = []
    if os.getenv("GROQ_API_KEY"):
        attempts.append(("Groq", GROQ_MODEL, lambda: _plain_openai_compatible(GROQ_API_URL, os.getenv("GROQ_API_KEY"), GROQ_MODEL, system, user, max_tokens)))
    if os.getenv("GROK_API_KEY"):
        attempts.append(("Grok", GROK_MODEL, lambda: _plain_openai_compatible(GROK_API_URL, os.getenv("GROK_API_KEY"), GROK_MODEL, system, user, max_tokens)))
    if os.getenv("OPEN_AI_API_KEY"):
        attempts.append(("OpenAI", OPENAI_MODEL, lambda: _plain_openai_compatible("https://api.openai.com/v1/chat/completions", os.getenv("OPEN_AI_API_KEY"), OPENAI_MODEL, system, user, max_tokens)))
    if os.getenv("CLOUDE_API_KEY"):
        attempts.append(("Claude", CLAUDE_MODEL, lambda: _plain_claude(os.getenv("CLOUDE_API_KEY"), system, user, max_tokens)))
    if os.getenv("DEEPSEEK_API_KEY"):
        attempts.append(("DeepSeek", DEEPSEEK_MODEL, lambda: _plain_openai_compatible(DEEPSEEK_API_URL, os.getenv("DEEPSEEK_API_KEY"), DEEPSEEK_MODEL, system, user, max_tokens)))
    if os.getenv("GEMINI_API_KEY"):
        attempts.append(("Gemini", GEMINI_MODEL, lambda: _plain_gemini(os.getenv("GEMINI_API_KEY"), system, user, max_tokens)))
    if not attempts:
        raise HTTPException(500, "Tidak ada API key LLM di .env (GROQ/GROK/OPEN_AI/CLOUDE/GEMINI_API_KEY).")
    errors = []
    for provider, model, fn in attempts:
        try:
            return provider, model, fn()
        except Exception as e:  # coba provider berikutnya
            errors.append(f"{provider}: {e}")
    raise HTTPException(502, "Semua provider LLM gagal — " + "; ".join(errors))


_PENILAIAN_SCHEMA_PATH = BASE_DIR / "scripts" / "schema_penilaian_bappenas.sql"
_penilaian_table_ready = False


def _ensure_penilaian_table():
    """PostgreSQL (sejak migrasi 24 Jul 2026, lihat
    docs/migrasi_mysql_ke_postgresql.md) -- schema_penilaian_bappenas.sql
    ditulis dgn sintaks DDL MySQL (USE, TINYINT(1), ENGINE=, dst.), TIDAK
    bisa dieksekusi langsung ke Postgres. Tabelnya sendiri sudah dibuat
    scripts/migrate_pg_01_schema.py; kolom2 yang dulu ditambah belakangan
    lewat cek manual (MySQL 8 tidak dukung ADD COLUMN IF NOT EXISTS) di
    sini disederhanakan pakai sintaks native Postgres."""
    global _penilaian_table_ready
    if _penilaian_table_ready:
        return
    with db_cursor() as cur:
        cur.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name='penilaian_bappenas_ai'"
        )
        if not cur.fetchone():
            raise RuntimeError(
                "Tabel penilaian_bappenas_ai belum ada di PostgreSQL -- jalankan "
                "scripts/migrate_pg_01_schema.py dulu."
            )
        cur.execute(
            "ALTER TABLE penilaian_bappenas_ai "
            "ADD COLUMN IF NOT EXISTS aspek_a_checklist BOOLEAN, "
            "ADD COLUMN IF NOT EXISTS aspek_a_total_kriteria SMALLINT, "
            "ADD COLUMN IF NOT EXISTS aspek_b_checklist BOOLEAN, "
            "ADD COLUMN IF NOT EXISTS aspek_b_total_indikator SMALLINT, "
            "ADD COLUMN IF NOT EXISTS aspek_b_narasi_ai TEXT"
        )
    _penilaian_table_ready = True


def _kemantapan_ruas_fakta(row: dict) -> dict | None:
    """Persentase TIDAK MANTAP ruas usulan -- fakta pendukung narasi AI Aspek
    B. Rumus (diperbarui 21 Jul 2026 atas permintaan user, dipakai jg utk
    perbaikan massal data lama di penilaian_bappenas_ai):
    (kondisi_ringan_km + kondisi_berat_km) / panjang_ruas_km x 100 -- BUKAN
    lagi panjang_penanganan_kompetensi (versi sebelumnya, docs/docs/
    Metodologi Penilaian skala prioritas Ruas.docx §F): penyebut lama itu
    ternyata sering tak konsisten dgn kondisi_ringan_km/kondisi_berat_km
    (51% dari 1.030 usulan >100% mentah, ekstrem sampai 1.522%), sedangkan
    panjang_ruas_km jauh lebih konsisten (cuma 2,9% dari 2.090 usulan
    >100%, dicek 21 Jul 2026). BEDA dari _ijd_score_kemantapan (parameter B
    resmi IJD A-E, penyebutnya total kondisi baik+sedang+ringan+berat) --
    narasi AI ini tetap pakai denominator terpisah sesuai permintaan user.
    None kalau data kondisi/panjang ruas belum diisi (supaya prompt tidak
    mengarang)."""
    ringan = row.get("kondisi_ringan_km")
    berat = row.get("kondisi_berat_km")
    panjang_ruas = row.get("panjang_ruas_km")
    if ringan is None or berat is None or not panjang_ruas or float(panjang_ruas) <= 0:
        return None
    # Dibatasi maks 100% -- sisa 2,9% kasus yg masih >100% mentah (data
    # kondisi_ringan_km/kondisi_berat_km & panjang_ruas_km sumbernya tetap
    # tidak 100% konsisten satu sama lain) di-clamp drpd dibuang sepenuhnya,
    # supaya cakupan fakta tetap ada (status Tidak Mantap tetap benar walau
    # >100% raw, krn ambang keputusannya cuma >50%).
    pct_tidak_mantap = round(min(100.0, (float(ringan) + float(berat)) / float(panjang_ruas) * 100), 2)
    return {
        "pct_tidak_mantap": pct_tidak_mantap,
        "pct_mantap": round(max(0.0, 100 - pct_tidak_mantap), 2),
        "status": "Tidak Mantap" if pct_tidak_mantap > 50 else "Mantap",
        "kondisi_ringan_km": float(ringan),
        "kondisi_berat_km": float(berat),
        "panjang_ruas_km": float(panjang_ruas),
    }


def _konektivitas_jalan_fakta(row: dict) -> dict | None:
    """Fakta konektivitas jaringan jalan usulan -- fakta pendukung narasi AI
    Aspek B (sama pola dgn _kemantapan_ruas_fakta), sumber
    usulan_konektivitas_jalan (spatial-join geometri usulan terhadap
    Maps/JALAN NASIONAL & JALAN PROVINSI & JALAN TOL, ambang_m — tabel yang
    sama dipakai NPR "Konektivitas Jaringan Jalan", lihat
    docs/kajian_metodologi_skala_prioritas_ruas.md). None kalau usulan belum
    ada baris di tabel itu (spatial-join belum menjangkau usulan ini)."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT terhubung_nasional, jarak_nasional_m, terhubung_provinsi, "
            "jarak_provinsi_m, terhubung_tol, jarak_tol_m, terhubung, ambang_m "
            "FROM usulan_konektivitas_jalan WHERE usulan_id = %s",
            (row.get("id"),),
        )
        r = cur.fetchone()
    if not r:
        return None
    return {
        "terhubung_jalan_nasional": bool(r["terhubung_nasional"]),
        "jarak_ke_jalan_nasional_m": float(r["jarak_nasional_m"]) if r["jarak_nasional_m"] is not None else None,
        "terhubung_jalan_provinsi": bool(r["terhubung_provinsi"]),
        "jarak_ke_jalan_provinsi_m": float(r["jarak_provinsi_m"]) if r["jarak_provinsi_m"] is not None else None,
        "terhubung_tol": bool(r["terhubung_tol"]),
        "jarak_ke_tol_m": float(r["jarak_tol_m"]) if r["jarak_tol_m"] is not None else None,
        "ambang_m": float(r["ambang_m"]),
    }


_SIMPUL_TRANSPORTASI_DAFTAR_MAKS = 5  # per jenis -- lihat docstring _simpul_transportasi_fakta


def _simpul_transportasi_fakta(row: dict) -> dict | None:
    """Fakta simpul transportasi (bandara/pelabuhan) DALAM RADIUS 30km dari
    kecamatan usulan -- fakta pendukung narasi AI Aspek B (sama pola dgn
    _kemantapan_ruas_fakta/_konektivitas_jalan_fakta), sumber
    simpul_transportasi_kecamatan_radius (radius tetap 30km per baris,
    scripts/spatial_join_simpul_transportasi.py) -- BEDA dari
    simpul_transportasi/NPR "Konektivitas Simpul Transportasi" yang cuma
    level kabupaten ada/tidak; tabel ini py jarak_km aktual per simpul
    per kecamatan, jadi bisa disebut nama & jaraknya, bukan cuma ada/tidak.
    None kalau usulan.kode_kecamatan NULL (spatial-join usulan→kecamatan
    belum jalan) ATAU tidak ada simpul dalam radius 30km dari kecamatan itu.

    SEMUA simpul dalam radius dikembalikan per jenis (bukan cuma yang
    terdekat lagi -- sebelum 31 Jul 2026 fungsi ini cuma ambil 1 terdekat
    per jenis via setdefault(), sehingga usulan di kawasan padat simpul
    mis. pesisir Jabodetabek/pelabuhan besar lain kehilangan >10 pelabuhan
    lain yang sama-sama dalam radius 30km -- ditemukan lewat pertanyaan user
    ttg usulan Teluk Naga-Dadap yang cuma menyebut 1 pelabuhan padahal
    peta overlay menunjukkan banyak titik pelabuhan lain di radius yang
    sama). "daftar" dibatasi _SIMPUL_TRANSPORTASI_DAFTAR_MAKS per jenis
    (beberapa kecamatan pesisir bisa >10 PELABUHAN_LAUT dalam radius --
    tanpa batas ini prompt LLM membengkak) tapi "total" tetap hitungan
    LENGKAP per jenis, supaya narasi AI bisa bilang "serta N pelabuhan
    lain" alih-alih diam-diam memotong tanpa keterangan."""
    kode_kec = row.get("kode_kecamatan")
    if not kode_kec:
        return None
    with db_cursor() as cur:
        cur.execute(
            "SELECT jenis_simpul, nama_simpul, jarak_km, radius_km "
            "FROM simpul_transportasi_kecamatan_radius "
            "WHERE kode_kecamatan = %s ORDER BY jenis_simpul, jarak_km",
            (kode_kec,),
        )
        rows = cur.fetchall()
    if not rows:
        return None
    by_jenis = {}
    for r in rows:
        d = by_jenis.setdefault(r["jenis_simpul"], {"total": 0, "daftar": []})
        d["total"] += 1
        if len(d["daftar"]) < _SIMPUL_TRANSPORTASI_DAFTAR_MAKS:  # jarak_km ASC -- yg masuk = terdekat dulu
            d["daftar"].append({"nama_simpul": r["nama_simpul"], "jarak_km": float(r["jarak_km"])})
    return {"radius_km": rows[0]["radius_km"], "simpul_dalam_radius": by_jenis}


def _kecamatan_dilalui_fakta(row: dict) -> dict | None:
    """Kecamatan yang dilalui SELURUH rute usulan (usulan_kecamatan_dilalui,
    hasil spatial_join_kecamatan_multi.py, 21 Jul 2026 -- BEDA dari
    usulan_inpres.kode_kecamatan yang cuma kecamatan DOMINAN tunggal) +
    jumlah penduduk tiap kecamatan itu (bps_kecamatan_demografi, tahun
    terbaru, sama tabel dgn "demografi_kecamatan_bps" di
    _bappenas_fakta_pendukung tapi utk SEMUA kecamatan yang dilalui, bukan
    cuma satu). "total_penduduk_dilalui" = jumlah penduduk seluruh
    kecamatan yang datanya ketemu (kecamatan yang datanya tidak ketemu
    dilewati dari total, BUKAN dihitung 0 -- "belum tersedia", bukan
    dikarang). "total_kendaraan_dilalui" (ditambah 23 Jul 2026, request
    eksplisit user) -- sama semantik & pola dgn total_penduduk_dilalui, tapi
    dari kendaraan_total (kecamatan_data_turunan, JOIN langsung by
    kode_kecamatan -- beda dari bps_kecamatan_demografi yang perlu
    name-matching) -- supaya narasi AI tidak lagi cuma sebut angka
    kendaraan SATU kecamatan dominan (dari aspek_b["keterangan"]) padahal
    kalimat "kecamatan dilalui" di sampingnya membahas SEMUA kecamatan yang
    dilintasi rute. None kalau usulan ini sama sekali tidak punya baris di
    usulan_kecamatan_dilalui (geometri blm ter-proses/tak ditemukan)."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT ukd.kode_kecamatan, pk.kecamatan, pk.kode_kabupaten, pk.kabupaten_kota "
            "FROM usulan_kecamatan_dilalui ukd "
            "JOIN penduduk_kecamatan pk ON pk.kode_kecamatan = ukd.kode_kecamatan "
            "WHERE ukd.usulan_id = %s ORDER BY ukd.n_titik_sampel DESC",
            (row.get("id"),),
        )
        rows = cur.fetchall()
    if not rows:
        return None
    daftar = []
    total_penduduk = 0
    ada_penduduk = False
    total_kendaraan = 0
    ada_kendaraan = False
    # bps_kecamatan_demografi tidak punya kode_kecamatan -- dicocokkan lewat
    # kode_kab + nama kecamatan master, sama pola dgn
    # _bappenas_fakta_pendukung; per-kecamatan (bukan 1 query IN gabungan)
    # krn jumlah kecamatan per usulan kecil (rata-rata 1,7, maks ~23).
    with db_cursor() as cur:
        for r in rows:
            cur.execute(
                "SELECT jumlah_penduduk FROM bps_kecamatan_demografi "
                "WHERE kode_kab=%s AND UPPER(kecamatan)=UPPER(%s) ORDER BY tahun DESC LIMIT 1",
                (str(r["kode_kabupaten"]), r["kecamatan"]),
            )
            demo = cur.fetchone()
            penduduk = demo["jumlah_penduduk"] if demo else None
            if penduduk is not None:
                total_penduduk += penduduk
                ada_penduduk = True
            cur.execute(
                "SELECT kendaraan_total FROM kecamatan_data_turunan "
                "WHERE kode_kecamatan=%s ORDER BY tahun DESC LIMIT 1",
                (r["kode_kecamatan"],),
            )
            kdt = cur.fetchone()
            kendaraan = kdt["kendaraan_total"] if kdt else None
            if kendaraan is not None:
                total_kendaraan += kendaraan
                ada_kendaraan = True
            daftar.append({
                "kecamatan": r["kecamatan"], "kabupaten_kota": r["kabupaten_kota"],
                "jumlah_penduduk": penduduk, "jumlah_kendaraan": kendaraan,
            })
    return {
        "kecamatan_dilalui": daftar,
        "jumlah_kecamatan_dilalui": len(daftar),
        "total_penduduk_dilalui": total_penduduk if ada_penduduk else None,
        "total_kendaraan_dilalui": total_kendaraan if ada_kendaraan else None,
    }


def _penilaian_context(row: dict, aspek_a_hasil: dict, aspek_b_hasil: dict) -> str:
    """Ringkasan data usulan (JSON) yang jadi satu-satunya bahan penilaian AI
    (skr cuma "kesimpulan" — aspek_a & aspek_b dihitung rule-based, lihat
    _bappenas_aspek_a_lokus/_bappenas_aspek_b_ekonomi, disisipkan APA ADANYA
    sbg fakta given)."""
    ijd = _compute_ijd_score(row, 2026)
    spn = _skor_prioritas_nasional(row)
    data = {
        "aspek_a_hasil": aspek_a_hasil,
        "aspek_b_hasil": aspek_b_hasil,
        "usulan": {k: row.get(k) for k in (
            "id", "nama_kegiatan", "nama_ruas", "provinsi", "kabupaten_kota",
            "jenis_penanganan", "status_ruas", "panjang_ruas_km", "panjang_penanganan_pemda",
            "panjang_penanganan_kompetensi", "alokasi_usulan_pemda", "alokasi_usulan_kompetensi",
            "kapasitas_fiskal", "tematik_kawasan_pemda", "kondisi_baik_km", "kondisi_sedang_km",
            "kondisi_ringan_km", "kondisi_berat_km", "verifikasi_balai",
            "verifikasi_kompetensi", "prioritas_balai", "prioritas_kompetensi",
            "status_koridor_balai", "penuntasan_ijd_kompetensi", "lanjutan_ijd_2025",
            "jenis_data_dukung_tematik_kompetensi", "indikasi_prioritas_pu",
        )},
        "skor_teknokratik_ijd_2026": {
            "skor_ternormalisasi_100": ijd["skor_ternormalisasi_100"],
            "komponen": [{k: c.get(k) for k in ("kode", "label", "tersedia", "nilai", "keterangan")}
                         for c in ijd["komponen"]],
        },
        "skor_prioritas_nasional": {
            "total": spn["skor_total"],
            "komponen": [{k: c.get(k) for k in ("kode", "label", "nilai", "keterangan")}
                         for c in spn["komponen"]],
        },
    }
    kemantapan = _kemantapan_ruas_fakta(row)
    if kemantapan:
        data["kemantapan_ruas"] = kemantapan
    konektivitas = _konektivitas_jalan_fakta(row)
    if konektivitas:
        data["konektivitas_jalan"] = konektivitas
    simpul = _simpul_transportasi_fakta(row)
    if simpul:
        data["simpul_transportasi"] = simpul
    kecamatan_dilalui = _kecamatan_dilalui_fakta(row)
    if kecamatan_dilalui:
        data["kecamatan_dilalui"] = kecamatan_dilalui
    komoditas = _komoditas_perkebunan_fakta(row)
    if komoditas:
        data["komoditas_perkebunan_kecamatan"] = komoditas
    return json.dumps(jsonable_encoder(data), ensure_ascii=False)


@app.get("/api/usulan-inpres/{usulan_id}/penilaian-bappenas")
def penilaian_bappenas_get(usulan_id: int):
    _ensure_penilaian_table()
    with db_cursor() as cur:
        cur.execute("SELECT * FROM penilaian_bappenas_ai WHERE usulan_id = %s", (usulan_id,))
        row = cur.fetchone()
    if not row:
        return {"tersedia": False}
    row["tersedia"] = True
    return jsonable_encoder(row)


def _bappenas_poin_from_total(total: int) -> int:
    """0/1/2 dari jumlah kriteria Aspek A yang cocok -- 0=tidak ada, 1=1-2
    cocok, 2=>=3 cocok. Distribusi nasional (23 Jul 2026, 3.072 usulan)
    masih tersebar wajar dgn ambang ini (Poin 0/1/2 = 5,2%/53,1%/41,7%),
    jadi TIDAK diubah -- lihat _bappenas_poin_b_from_total utk kenapa Aspek
    B butuh ambang terpisah."""
    if total <= 0:
        return 0
    return 2 if total >= 3 else 1


def _bappenas_poin_b_from_total(total: int) -> int:
    """0/1/2 dari jumlah indikator Aspek B yang ada -- ambang TERPISAH dari
    Aspek A (_bappenas_poin_from_total), ditambah 23 Jul 2026 setelah
    ditemukan kolom "TOTAL" (Bappenas, AM di export) jenuh di ujung atas:
    ambang lama "0/1-2/>=3" dikalibrasi wkt BAPPENAS_ASPEK_B_INDIKATOR_LABEL
    baru py 12 indikator -- setelah diperluas ke 17 (LBS, Indeks Penanaman,
    Konektivitas Jaringan Jalan, Konektivitas Simpul Transportasi,
    Penuntasan Koridor ditambahkan 23 Jul 2026, hampir selalu tersedia
    scr nasional), distribusi riil 3.072 usulan JADI 6-14 indikator/usulan
    (minimum jauh di atas ambang lama 3) -- Poin 2 ("≥3") ke-hit 99,6% usulan,
    bikin kolom TOTAL Bappenas (Poin A + Poin B) & RANGKING DALAM PROVINSI
    yang berbasis situ kehilangan daya beda.

    Ambang baru: >=50% dari 17 indikator (>=9) = Poin 2, sisanya (1-8) =
    Poin 1, sama pola "mayoritas tersedia" dgn _npr_kelas_dari_hitung dkk di
    tempat lain -- hasil pada data yg sama: Poin 0/1/2 = 0%/66,7%/33,3%,
    jauh lebih menyebar drpd 0%/0,4%/99,6% sebelumnya. Poin 0 (total<=0)
    scr praktik nyaris tak pernah ke-hit nasional (minimum indikator
    ketemu 2) -- itu bawaan data, bukan bug ambang ini."""
    if total <= 0:
        return 0
    return 2 if total >= 9 else 1


def _narasi_lewatkan_simpul(narasi: str, simpul_fakta: dict | None) -> bool:
    """True kalau simpul_fakta ADA tapi narasi_ai tidak memenuhi instruksi
    prompt utk menyebutnya -- guard DETERMINISTIK dipanggil setelah LLM
    menjawab, krn instruksi "WAJIB sebutkan" (lihat PENILAIAN_SYSTEM_PROMPT)
    terbukti kadang tetap dilewatkan/disingkat gpt-4o-mini walau datanya
    lengkap (ditemukan lewat usulan Teluk naga- Dadap, id 241304, 31 Jul
    2026 -- generate ulang berkali-kali berpindah-pindah antara: tidak
    menyebut simpul sama sekali, menyebut cuma 1 dari beberapa jenis, atau
    -- setelah _SIMPUL_TRANSPORTASI_DAFTAR_MAKS ditambahkan -- menyebut
    JUMLAHNYA ("tiga bandara ... tujuh pelabuhan nasional") TANPA satu pun
    NAMA konkret, padahal prompt eksplisit minta nama-nama pada "daftar").
    Dua lapis cek per jenis simpul:
    1. Jenis dengan nama_simpul terisi (BANDARA, PELABUHAN_NASIONAL, dst.) --
       WAJIB minimal SATU nama dari "daftar"-nya (bukan cuma kata generik
       "bandara"/"pelabuhan") muncul verbatim (case-insensitive) di narasi.
    2. Jenis yang seluruh nama_simpul-nya null di sumbernya (PELABUHAN_LAUT
       sering begini -- lihat docstring _simpul_transportasi_fakta) tidak
       punya nama utk dicocokkan, jadi cukup cek kata jenisnya generik
       ("bandara"/"pelabuhan") muncul."""
    if not simpul_fakta:
        return False
    jenis_ada = simpul_fakta.get("simpul_dalam_radius") or {}
    if not jenis_ada:
        return False
    narasi_lower = (narasi or "").lower()
    for jenis, info in jenis_ada.items():
        nama_list = [d["nama_simpul"] for d in (info.get("daftar") or []) if d.get("nama_simpul")]
        if nama_list:
            if not any(nama.lower() in narasi_lower for nama in nama_list):
                return True
        else:
            kata = "bandara" if jenis == "BANDARA" else "pelabuhan"
            if kata not in narasi_lower:
                return True
    return False


_PENILAIAN_RETRY_SIMPUL_MAKS = 2  # percobaan TAMBAHAN (di luar percobaan pertama)


@app.post("/api/usulan-inpres/{usulan_id}/penilaian-bappenas")
def penilaian_bappenas_generate(usulan_id: int):
    _ensure_penilaian_table()
    with db_cursor() as cur:
        cur.execute("SELECT * FROM usulan_inpres WHERE id = %s", (usulan_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Usulan tidak ditemukan")

    aspek_a_hasil = _bappenas_aspek_a_lokus(row)
    aspek_b_hasil = _bappenas_aspek_b_ekonomi(row)
    poin_a = _bappenas_poin_from_total(aspek_a_hasil["total_kriteria"])
    poin_b = _bappenas_poin_b_from_total(aspek_b_hasil["total_indikator"])

    context = _penilaian_context(row, aspek_a_hasil, aspek_b_hasil)
    simpul_fakta = _simpul_transportasi_fakta(row)

    def _generate(ctx):
        provider, model, teks = _llm_plain(PENILAIAN_SYSTEM_PROMPT, ctx)
        teks = re.sub(r"^```(?:json)?\s*|\s*```$", "", teks.strip())
        try:
            hasil = json.loads(teks)
            return provider, model, hasil["kesimpulan"], hasil.get("aspek_b_narasi_ai")
        except (ValueError, KeyError, TypeError) as e:
            raise HTTPException(502, f"Jawaban {provider} tidak sesuai format JSON penilaian: {e}")

    provider, model, kesimpulan, aspek_b_narasi_ai = _generate(context)
    percobaan = 0
    # Retry deterministik: prompt sudah bilang "WAJIB sebutkan simpul_transportasi"
    # tapi gpt-4o-mini terbukti tidak selalu taat (lihat docstring
    # _narasi_lewatkan_simpul) -- daripada percaya prompt penuh, cek ulang
    # hasilnya dan minta ulang dgn penekanan eksplisit kalau masih lewat.
    while _narasi_lewatkan_simpul(aspek_b_narasi_ai, simpul_fakta) and percobaan < _PENILAIAN_RETRY_SIMPUL_MAKS:
        percobaan += 1
        ctx_retry = context + (
            "\n\nPERHATIAN -- draf jawaban Anda SEBELUMNYA tidak memenuhi instruksi \"simpul_transportasi\" "
            "di atas: entah sama sekali tidak menyebutnya, ATAU cuma menyebut JUMLAHNYA (mis. \"tiga bandara\", "
            '"tujuh pelabuhan nasional") TANPA satu pun NAMA konkret dari field "nama_simpul" pada "daftar". '
            'Jawaban kali ini WAJIB menyebut NAMA-NAMA simpul yang ada di "daftar" secara eksplisit (mis. '
            '"Bandara Soekarno Hatta", "Pelabuhan Kamal Muara" -- bukan cuma angka jumlahnya), jangan '
            "diulangi kesalahan yang sama."
        )
        provider, model, kesimpulan, aspek_b_narasi_ai = _generate(ctx_retry)

    with db_cursor() as cur:
        cur.execute(
            "INSERT INTO penilaian_bappenas_ai (usulan_id, aspek_a_poin, aspek_a_checklist, "
            "aspek_a_total_kriteria, aspek_a_narasi, aspek_b_poin, aspek_b_checklist, "
            "aspek_b_total_indikator, aspek_b_narasi, aspek_b_narasi_ai, total_poin, kesimpulan, "
            "provider, model) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (usulan_id) DO UPDATE SET aspek_a_poin=EXCLUDED.aspek_a_poin, "
            "aspek_a_checklist=EXCLUDED.aspek_a_checklist, aspek_a_total_kriteria=EXCLUDED.aspek_a_total_kriteria, "
            "aspek_a_narasi=EXCLUDED.aspek_a_narasi, aspek_b_poin=EXCLUDED.aspek_b_poin, "
            "aspek_b_checklist=EXCLUDED.aspek_b_checklist, aspek_b_total_indikator=EXCLUDED.aspek_b_total_indikator, "
            "aspek_b_narasi=EXCLUDED.aspek_b_narasi, aspek_b_narasi_ai=EXCLUDED.aspek_b_narasi_ai, "
            "total_poin=EXCLUDED.total_poin, "
            # generated_at TIDAK ikut di-EXCLUDED -- MySQL asalnya auto-refresh
            # lewat "ON UPDATE CURRENT_TIMESTAMP" (tidak ada padanan clause-level
            # di PostgreSQL, butuh trigger), diganti set eksplisit di sini spy
            # perilaku "waktu generate ulang" tetap sama.
            "kesimpulan=EXCLUDED.kesimpulan, provider=EXCLUDED.provider, model=EXCLUDED.model, "
            "generated_at=CURRENT_TIMESTAMP",
            (usulan_id, poin_a, aspek_a_hasil["checklist"], aspek_a_hasil["total_kriteria"],
             aspek_a_hasil["narasi"], poin_b, aspek_b_hasil["checklist"], aspek_b_hasil["total_indikator"],
             aspek_b_hasil["narasi"], aspek_b_narasi_ai, poin_a + poin_b, kesimpulan, provider, model),
        )
    _ijd_bulk_cache.clear()  # kesimpulan/narasi AI baru -> preview & export xlsx kadaluarsa
    return penilaian_bappenas_get(usulan_id)


PENILAIAN_BULK_SYSTEM_PROMPT = """Anda membantu analis Bappenas menyusun DRAF narasi Aspek B (Daya Ungkit \
Ekonomi & Kinerja Sektoral) untuk BEBERAPA usulan Inpres Jalan Daerah sekaligus. Untuk SETIAP usulan pada \
data JSON yang diberikan, susun narasi gaya laporan kebijakan yang mengalir dan meyakinkan — BUKAN \
enumerasi kaku bergaya "Ditemukan N indikator: ...; ...". Narasi WAJIB menyinggung SETIAP indikator di \
"indikator_ada" — jangan diam-diam melewati sebagian demi keringkasan; kalau indikatornya banyak (>4), \
pakai lebih banyak kalimat (boleh sampai 8-10) supaya semua kebagian tempat, dikelompokkan per tema (mis. \
produksi pangan jadi satu kalimat, konektivitas/lalu lintas kalimat lain) alih-alih satu kalimat generik \
per indikator. Rangkai indikator beserta angka konkret pada "fakta" menjadi cerita dampak ekonomi/sektoral \
ruas tersebut (ketahanan pangan, kelancaran logistik, pertumbuhan ekonomi lokal). "fakta" berisi \
"ringkasan_indikator" plus data BPS pendukung: "demografi_kecamatan_bps" (level kecamatan) serta \
"padi_kabupaten_bps" dan "kendaraan_kabupaten_bps" (level KABUPATEN/KOTA — bila disebut, WAJIB \
diatribusikan ke kabupaten/kota, jangan ditulis seolah angka kecamatan atau ruas). Sebut nama kegiatan/\
koridor, wilayah, dan angka dari data bila relevan — dan SETIAP kali menyebut angka dari \
demografi_kecamatan_bps/padi_kabupaten_bps/kendaraan_kabupaten_bps, sertakan sumbernya secara ringkas \
dalam kalimat (mis. "...jiwa (BPS Dalam Angka)", "...ton/ha (BPS Dalam Angka)"), jangan sebut angka \
telanjang tanpa atribusi.

CEK SATU-PER-SATU untuk SETIAP usulan — kalau field-nya ADA di "fakta" usulan itu, kalimat terkait WAJIB \
masuk ke narasi usulan itu (jangan diam-diam dilewati; kalau TIDAK ada field-nya utk usulan itu, jangan \
menyinggung topik itu sama sekali utk usulan itu):
- "kemantapan_ruas" ada → satu kalimat pakai PERSIS field "pct_tidak_mantap" (jangan hitung ulang), gaya \
"Dari aspek teknis, kondisi ruas ini tergolong <status> dengan persentase sekitar \
<pct_tidak_mantap>% (kondisi rusak ringan+berat dibanding panjang penanganan kompetensi)."
- "konektivitas_jalan" ada → WAJIB satu kalimat, TERMASUK kalau ketiga "terhubung_..." semuanya false \
(jangan dilewati hanya krn tidak ada yang terhubung — ini tetap fakta yang harus dilaporkan): kalau ada \
yang true, sebut jaringan mana ("terhubung_jalan_nasional"/"terhubung_jalan_provinsi"/"terhubung_tol") \
beserta jarak meter dari "jarak_ke_..._m" berpasangan; kalau semuanya false, tulis persis gaya "Ruas ini \
belum terhubung langsung ke jaringan jalan nasional/provinsi/tol dalam radius <ambang_m> meter."
- "simpul_transportasi" ada → WAJIB disebut, jangan dilewati (boleh >1 kalimat kalau jenisnya banyak). \
"simpul_dalam_radius" berisi SEMUA jenis simpul yang ada dalam radius "radius_km" km (BISA LEBIH DARI SATU \
jenis sekaligus, mis. BANDARA *dan* PELABUHAN_NASIONAL *dan* PELABUHAN_LAUT kalau ketiganya ada — jangan \
cuma pilih satu jenis dan diam-diam melewati sisanya); untuk SETIAP jenis yang ada, sebutkan nama-nama pada \
"daftar"-nya (kalau "nama_simpul" null, sebut jenisnya saja tanpa nama) beserta "jarak_km" masing-masing — \
kalau "total" jenis itu LEBIH BESAR dari jumlah item di "daftar" (ada yang tidak ditampilkan penuh krn \
dibatasi), WAJIB tambahkan keterangan singkat jumlah sisanya, mis. "...serta N pelabuhan lain dalam radius \
30 km", jangan diam-diam memotong tanpa keterangan. Fakta ini SUMBERNYA TERPISAH dari "indikator_ada"/\
kriteria "SIMPUL_TRANSPORTASI" (checklist itu definisi lain, cek tabel level kabupaten yang beda) — tetap \
WAJIB sebutkan fakta "simpul_transportasi" ini apa adanya walau "SIMPUL_TRANSPORTASI" TIDAK muncul di \
"indikator_ada" untuk usulan itu; jangan diam-diam melewatinya hanya karena tidak ada di checklist itu.
- "kecamatan_dilalui" ada → satu kalimat sebut SEMUA nama kecamatan pada daftar "kecamatan_dilalui" \
(jangan cuma sebagian kalau lebih dari 1) beserta PERSIS field "total_penduduk_dilalui" (jangan hitung \
ulang/jumlah manual dari daftar), gaya "Ruas ini melintasi Kecamatan A, Kecamatan B, dan Kecamatan C \
dengan total penduduk terdampak sekitar <total_penduduk_dilalui> jiwa (BPS Dalam Angka)." — kalau \
"total_penduduk_dilalui" null, sebut nama kecamatannya saja tanpa angka total, jangan mengarang angka. \
Kalau field "total_kendaraan_dilalui" pada "kecamatan_dilalui" TIDAK null, WAJIB pakai angka itu (jumlah \
kendaraan GABUNGAN semua kecamatan yang dilalui) setiap kali menyebut jumlah kendaraan ruas ini — JANGAN \
pakai angka kendaraan satu kecamatan saja (mis. dari "ringkasan_indikator") kalau usulan ini melintasi >1 \
kecamatan; kalau "total_kendaraan_dilalui" null, boleh sebut angka kendaraan level kabupaten dari \
"kendaraan_kabupaten_bps" kalau ada (jangan mengarang).
- "komoditas_perkebunan_kecamatan" ada → boleh satu kalimat sebut komoditas perkebunan UTAMA kecamatan ini \
persis nama pada field "komoditas" (urut "produksi_ton" terbesar, maksimal 3 komoditas) beserta angka \
produksi_ton-nya; JANGAN sebut nama komoditas perkebunan LAIN yang tidak ada di daftar ini (mis. jangan \
menyebut kelapa sawit/karet/tebu kalau tidak ada di daftar "komoditas_perkebunan_kecamatan" — daftar ini \
sudah cek data riil per komoditas, bukan cuma tebakan). Kalau field ini TIDAK ada padahal \
"ringkasan_indikator" menyebut PRODUKSI_PERKEBUNAN, boleh sebut produksi perkebunan secara GENERIK (pakai \
angka ton dari "ringkasan_indikator") TANPA menyebut nama komoditas spesifik apa pun.
SEBELUM membalas, jalankan KELIMA cek di atas SATU USULAN PADA SATU WAKTU (bukan sekali generik utk semua) \
— usulan dalam satu batch ini "fakta"-nya BEDA-BEDA, jangan asumsikan checklist yang berlaku di satu \
usulan otomatis berlaku sama utk usulan lain di batch yang sama.

WAJIB berbasis fakta yang diberikan APA ADANYA — jangan mengarang angka atau fakta di luar data. Bila \
"indikator_ada" sebuah usulan kosong, nyatakan jujur belum ada indikator daya ungkit yang didukung data \
untuk lokasi itu, jangan dibuat seolah ada.

GAYA BAHASA: formal dan padat — setiap kalimat wajib membawa informasi baru (data/indikator/angka), jangan \
mengulang frasa pembuka atau kesimpulan umum ("hal ini menunjukkan...", "secara keseluruhan...", dsb.) yang \
tidak menambah fakta, dan jangan menyebut ulang satu indikator/angka yang sama di lebih dari satu kalimat \
dalam narasi usulan yang sama.

VARIASI ANTAR USULAN — WAJIB, ini bukan saran opsional. Narasi tiap usulan dalam batch ini akan berdampingan \
di satu file export, jadi terasa ditulis khusus utk usulan itu, bukan template yang di-copy-paste dgn nama/\
angka diganti. DILARANG KERAS memakai kalimat pembuka dgn kerangka yang SAMA PERSIS utk >1 usulan dalam \
batch ini, contoh pola yang HARUS dihindari kalau sudah dipakai di usulan sebelumnya pada batch yang sama: \
"<Nama Kegiatan> di <Kabupaten/Kota>, <Provinsi>, memiliki panjang penanganan sekitar <angka> km." — begitu \
juga kalimat PENUTUP, DILARANG selalu berakhir dgn variasi "Peningkatan/Kegiatan ... jalan ini diharapkan \
dapat mendukung/meningkatkan ... pertumbuhan ekonomi lokal" di semua usulan. Untuk tiap usulan pilih SATU dari \
strategi pembuka berikut secara BERGANTIAN dalam batch ini (jangan pakai strategi yang sama 2x berturut-turut): \
(a) mulai dari kondisi kemantapan/teknis ruas, (b) mulai dari lokasi/koridor/kabupaten tanpa menyebut panjang \
km di kalimat pertama, (c) mulai dari isu konektivitas jaringan jalan, (d) mulai dari potensi ekonomi/produksi \
kawasan yang dilalui. Kalimat penutup juga wajib bervariasi kalimat & sudut pandang, bukan rumus tetap \
"diharapkan dapat mendukung X". Variasi ini HANYA soal gaya bahasa/struktur kalimat — kelengkapan fakta, \
checklist wajib di atas, dan larangan mengarang tetap berlaku sama ketatnya utk setiap usulan.

Balas HANYA JSON valid tanpa teks lain, format:
[{"id": <id usulan>, "narasi": "..."}, ...]
— satu objek per usulan, "id" disalin apa adanya dari data. Bahasa Indonesia formal."""

# Usulan per panggilan LLM — model diminta membalas array JSON satu objek per
# usulan, lalu di-upsert per baris. Narasi kini wajib menyinggung SEMUA
# indikator_ada (bisa sampai 8-10 kalimat utk usulan dgn banyak indikator,
# bukan 3-5 lagi) -- batch diperkecil dari 30 ke 20 supaya total token
# output per panggilan LLM tetap wajar di bawah max_tokens (lihat
# _PENILAIAN_BULK_MAX_TOKENS) tanpa mengubah max_tokens setinggi mungkin
# risiko melewati batas keras sebagian provider. Diperkecil lagi 20->12
# (22 Jul 2026) -- audit menemukan model (gpt-4o-mini via OpenAI, provider
# pertama yang tersedia di sesi ini) SERING melewatkan checklist
# konektivitas_jalan/simpul_transportasi (§ instruksi CEK SATU-PER-SATU) di
# batch 20, walau fakta-nya ADA di payload (diverifikasi manual lewat
# _bappenas_fakta_pendukung) -- makin banyak usulan per panggilan, makin
# besar kemungkinan checklist per-usulan "terlewat" krn model memprioritaskan
# panjang/kelengkapan sebagian usulan drpd kepatuhan merata ke semuanya.
# Diperkecil lagi 12->5 (22 Jul 2026, keputusan eksplisit user setelah batch
# 12 masih kadang melewatkan checklist) -- pilihan drpd alternatif "pakai
# Claude khusus utk endpoint ini" (lebih taat instruksi tapi lebih mahal per
# token) supaya tetap gratis/konsisten dgn urutan provider default
# (_llm_plain: Groq->Grok->OpenAI->Claude->Gemini). Konsekuensi: proses
# narasi AI bulk makin banyak panggilan LLM per provinsi (makin lambat/makin
# banyak klik "Proses Narasi AI" di UI) -- trade-off yang disengaja demi
# kepatuhan checklist per usulan, bukan bug performa.
_PENILAIAN_BULK_BATCH = 5
_PENILAIAN_BULK_MAX_TOKENS = 8192


_KOMODITAS_PERKEBUNAN_CANONICAL = {
    "Coconut": "Kelapa", "Coffee": "Kopi", "Cocoa": "Kakao", "Betel": "Sirih",
    "Hazelnut": "Kemiri", "Tobacco": "Tembakau", "Cashew Nut": "Jambu Mete",
    "Areca Nut": "Pinang",
}


def _komoditas_perkebunan_fakta(row: dict) -> list | None:
    """Rincian PER-KOMODITAS produksi perkebunan rakyat kecamatan usulan
    (bps_kecamatan_produksi_komoditas, extract_dalam_angka.py), dipakai
    narasi AI Aspek B supaya TIDAK mengarang nama komoditas generik (bug
    23 Jul 2026: keterangan lama menyebut "kelapa sawit/kelapa/karet/tebu"
    untuk SEMUA usulan tanpa cek data riil -- ditemukan lewat verifikasi
    usulan Sumba Timur yang sama sekali tidak membudidayakan sawit/tebu/
    karet, cuma kelapa). Tabel ini TIDAK punya kode_kecamatan terisi
    (selalu NULL) -- dicocokkan lewat kode_kab + nama kecamatan master,
    sama pola dgn _bappenas_fakta_pendukung. Baris bilingual duplikat
    (mis. Kelapa/Coconut, Kopi/Coffee, hasil header tabel PDF dwibahasa)
    di-dedupe ke nama Indonesia saja lewat _KOMODITAS_PERKEBUNAN_CANONICAL.
    Hanya kategori PERKEBUNAN & produksi_ton>0 -- None kalau tidak ada
    baris cocok (bukan berarti kecamatan itu tidak berkebun sama sekali,
    cuma dalam_angka/ belum ter-ekstrak/tidak ada baris utk kecamatan itu)."""
    kode_kec = row.get("kode_kecamatan")
    if not kode_kec:
        return None
    kode_kab = _bappenas_kode_kab(row)
    if not kode_kab:
        return None
    with db_cursor() as cur:
        cur.execute(
            "SELECT kecamatan FROM penduduk_kecamatan WHERE kode_kecamatan=%s "
            "ORDER BY tahun DESC LIMIT 1", (kode_kec,),
        )
        pk = cur.fetchone()
    if not pk:
        return None
    with db_cursor() as cur:
        cur.execute(
            "SELECT jenis_tanaman, produksi_ton FROM bps_kecamatan_produksi_komoditas "
            "WHERE kode_kab=%s AND UPPER(kecamatan)=UPPER(%s) AND kategori='PERKEBUNAN' "
            "AND produksi_ton IS NOT NULL AND produksi_ton > 0",
            (str(kode_kab), pk["kecamatan"]),
        )
        rows = cur.fetchall()
    if not rows:
        return None
    by_nama = {}
    for r in rows:
        nama = _KOMODITAS_PERKEBUNAN_CANONICAL.get(r["jenis_tanaman"], r["jenis_tanaman"])
        by_nama[nama] = max(by_nama.get(nama, 0), float(r["produksi_ton"]))
    return [
        {"komoditas": nama, "produksi_ton": ton}
        for nama, ton in sorted(by_nama.items(), key=lambda kv: kv[1], reverse=True)
    ]


def _bappenas_fakta_pendukung(row: dict, aspek_b: dict) -> dict:
    """Data pendukung BPS untuk narasi AI Aspek B (bulk) — melengkapi
    aspek_b["keterangan"] (yang sudah memuat angka kecamatan_data_turunan +
    bps_kecamatan_potensi_tematik) dengan angka level kecamatan
    (penduduk_kecamatan, bps_kecamatan_demografi) dan level kabupaten
    (bps_kabupaten_padi, bps_kabupaten_kendaraan), plus
    "konektivitas_jalan" (usulan_konektivitas_jalan, lihat
    _konektivitas_jalan_fakta) — status terhubung/tidak & jarak ke jaringan
    jalan nasional/provinsi/tol, "simpul_transportasi"
    (simpul_transportasi_kecamatan_radius, lihat
    _simpul_transportasi_fakta) — bandara/pelabuhan terdekat & jaraknya,
    dan "kecamatan_dilalui" (usulan_kecamatan_dilalui, lihat
    _kecamatan_dilalui_fakta) — SEMUA kecamatan yang dilintasi rute
    (bukan cuma kode_kecamatan dominan) + total penduduknya gabungan.
    Nilai yang tidak tersedia dihilangkan dari dict supaya prompt tetap
    ringkas. Cakupan bps_* mengikuti isi dalam_angka/ (parsial per
    provinsi) — tidak apa-apa kosong."""
    kode_kec = row.get("kode_kecamatan")
    kode_kab = _bappenas_kode_kab(row)
    fakta = {"ringkasan_indikator": aspek_b["keterangan"]}

    nama_kec = None
    if kode_kec:
        with db_cursor() as cur:
            cur.execute(
                "SELECT kecamatan FROM penduduk_kecamatan "
                "WHERE kode_kecamatan=%s ORDER BY tahun DESC LIMIT 1",
                (kode_kec,),
            )
            pk = cur.fetchone()
        if pk:
            nama_kec = pk["kecamatan"]
            fakta["kecamatan"] = nama_kec
    # bps_kecamatan_demografi tidak punya kode_kecamatan — dicocokkan lewat
    # kode_kab + nama kecamatan master; gagal cocok = lewati saja (best-effort).
    if kode_kab and nama_kec:
        with db_cursor() as cur:
            cur.execute(
                "SELECT tahun, jumlah_penduduk, laju_pertumbuhan_pct, kepadatan_per_km2, "
                "rasio_jenis_kelamin FROM bps_kecamatan_demografi "
                "WHERE kode_kab=%s AND UPPER(kecamatan)=UPPER(%s) ORDER BY tahun DESC LIMIT 1",
                (str(kode_kab), nama_kec),
            )
            demo = cur.fetchone()
        if demo:
            fakta["demografi_kecamatan_bps"] = {k: v for k, v in demo.items() if v is not None}
    if kode_kab:
        with db_cursor() as cur:
            cur.execute(
                "SELECT tahun, luas_panen_ha, produktivitas_ku_ha, produksi_ton "
                "FROM bps_kabupaten_padi WHERE kode_kab=%s ORDER BY tahun DESC LIMIT 1",
                (str(kode_kab),),
            )
            padi = cur.fetchone()
            cur.execute(
                "SELECT tahun, mobil_penumpang, bus, mobil_barang, sepeda_motor, jumlah "
                "FROM bps_kabupaten_kendaraan WHERE kode_kab=%s ORDER BY tahun DESC LIMIT 1",
                (str(kode_kab),),
            )
            kendaraan = cur.fetchone()
        if padi:
            fakta["padi_kabupaten_bps"] = {k: v for k, v in padi.items() if v is not None}
        if kendaraan:
            fakta["kendaraan_kabupaten_bps"] = {k: v for k, v in kendaraan.items() if v is not None}
    kemantapan = _kemantapan_ruas_fakta(row)
    if kemantapan:
        fakta["kemantapan_ruas"] = kemantapan
    konektivitas = _konektivitas_jalan_fakta(row)
    if konektivitas:
        fakta["konektivitas_jalan"] = konektivitas
    simpul = _simpul_transportasi_fakta(row)
    if simpul:
        fakta["simpul_transportasi"] = simpul
    kecamatan_dilalui = _kecamatan_dilalui_fakta(row)
    if kecamatan_dilalui:
        fakta["kecamatan_dilalui"] = kecamatan_dilalui
    komoditas = _komoditas_perkebunan_fakta(row)
    if komoditas:
        fakta["komoditas_perkebunan_kecamatan"] = komoditas
    return fakta


@app.post("/api/usulan-inpres/penilaian-bappenas/bulk")
def penilaian_bappenas_bulk(provinsi: str = "", force: bool = False, after_id: int = 0):
    """Generate narasi AI Aspek B massal — SATU batch (<= _PENILAIAN_BULK_BATCH
    usulan, satu panggilan LLM) per request; frontend memanggil berulang sampai
    sisa=0 supaya ada progres dan request tidak kena timeout. SENGAJA hanya
    per provinsi (bukan nasional) supaya pemakaian kuota LLM terkendali.
    Default resume-able: usulan yang sudah punya aspek_b_narasi_ai dilewati,
    TIDAK ditimpa. force=true membalik itu — proses ULANG semua usulan
    provinsi ini walau sudah punya narasi (dipakai setelah prompt/kaidah
    narasi berubah, mis. narasi lama dari sebelum prompt diperluas supaya
    menyinggung SEMUA indikator_ada, bukan cuma 3-5 kalimat pilihan model).
    Aspek A/B rule-based ikut di-upsert supaya panel detail tetap utuh;
    "kesimpulan" TETAP hanya digenerate per-usulan lewat
    POST /api/usulan-inpres/{id}/penilaian-bappenas."""
    provinsi = (provinsi or "").strip()
    if not provinsi:
        raise HTTPException(400, "Proses bulk narasi AI hanya bisa per provinsi — pilih filter provinsi dulu.")
    _ensure_penilaian_table()
    # force=True mengabaikan filter "narasi belum ada" (jadi TIDAK menyusut
    # otomatis antar panggilan) — pakai kursor id (after_id) supaya batch
    # berikutnya maju, bukan mengulang batch pertama selamanya.
    with db_cursor() as cur:
        if force:
            cur.execute(
                "SELECT u.* FROM usulan_inpres u "
                "WHERE u.provinsi = %s AND u.id > %s ORDER BY u.id",
                (provinsi, after_id),
            )
        else:
            cur.execute(
                "SELECT u.* FROM usulan_inpres u "
                "LEFT JOIN penilaian_bappenas_ai p ON p.usulan_id = u.id "
                "WHERE u.provinsi = %s AND (p.aspek_b_narasi_ai IS NULL OR p.aspek_b_narasi_ai = '') "
                "ORDER BY u.id",
                (provinsi,),
            )
        pending = cur.fetchall()
    if not pending:
        return {"diproses": 0, "sisa": 0, "provinsi": provinsi, "next_after_id": after_id}

    rows = pending[:_PENILAIAN_BULK_BATCH]
    hasil = {}
    payload = []
    for row in rows:
        aspek_a = _bappenas_aspek_a_lokus(row)
        aspek_b = _bappenas_aspek_b_ekonomi(row)
        hasil[row["id"]] = (aspek_a, aspek_b)
        payload.append({
            "id": row["id"],
            "nama_kegiatan": row.get("nama_kegiatan"),
            "nama_koridor": row.get("nama_koridor"),
            "provinsi": row.get("provinsi"),
            "kabupaten_kota": row.get("kabupaten_kota"),
            "jenis_penanganan": row.get("jenis_penanganan"),
            "panjang_penanganan_km": row.get("panjang_penanganan_pemda"),
            "indikator_ada": [BAPPENAS_ASPEK_B_INDIKATOR_LABEL.get(k, k) for k in aspek_b["indikator_ada"]],
            "fakta": _bappenas_fakta_pendukung(row, aspek_b),
        })

    provider, model, teks = _llm_plain(
        PENILAIAN_BULK_SYSTEM_PROMPT, json.dumps(jsonable_encoder(payload), ensure_ascii=False),
        max_tokens=_PENILAIAN_BULK_MAX_TOKENS,
    )
    teks = re.sub(r"^```(?:json)?\s*|\s*```$", "", teks.strip())
    try:
        narasi_by_id = {int(item["id"]): (item.get("narasi") or "").strip()
                        for item in json.loads(teks)}
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(502, f"Jawaban {provider} tidak sesuai format JSON narasi bulk: {e}")

    diproses = 0
    with db_cursor() as cur:
        for row in rows:
            narasi = narasi_by_id.get(row["id"])
            if not narasi:
                continue  # id tidak dijawab model — dicoba ulang di batch berikutnya
            aspek_a, aspek_b = hasil[row["id"]]
            poin_a = _bappenas_poin_from_total(aspek_a["total_kriteria"])
            poin_b = _bappenas_poin_b_from_total(aspek_b["total_indikator"])
            # kesimpulan sengaja TIDAK disentuh (kolom per-usulan, lihat docstring)
            cur.execute(
                "INSERT INTO penilaian_bappenas_ai (usulan_id, aspek_a_poin, aspek_a_checklist, "
                "aspek_a_total_kriteria, aspek_a_narasi, aspek_b_poin, aspek_b_checklist, "
                "aspek_b_total_indikator, aspek_b_narasi, aspek_b_narasi_ai, total_poin, provider, model) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (usulan_id) DO UPDATE SET aspek_a_poin=EXCLUDED.aspek_a_poin, "
                "aspek_a_checklist=EXCLUDED.aspek_a_checklist, aspek_a_total_kriteria=EXCLUDED.aspek_a_total_kriteria, "
                "aspek_a_narasi=EXCLUDED.aspek_a_narasi, aspek_b_poin=EXCLUDED.aspek_b_poin, "
                "aspek_b_checklist=EXCLUDED.aspek_b_checklist, aspek_b_total_indikator=EXCLUDED.aspek_b_total_indikator, "
                "aspek_b_narasi=EXCLUDED.aspek_b_narasi, aspek_b_narasi_ai=EXCLUDED.aspek_b_narasi_ai, "
                "total_poin=EXCLUDED.total_poin, provider=EXCLUDED.provider, model=EXCLUDED.model, "
                "generated_at=CURRENT_TIMESTAMP",
                (row["id"], poin_a, aspek_a["checklist"], aspek_a["total_kriteria"], aspek_a["narasi"],
                 poin_b, aspek_b["checklist"], aspek_b["total_indikator"], aspek_b["narasi"],
                 narasi, poin_a + poin_b, provider, model),
            )
            diproses += 1
    if diproses == 0:
        # lindungi frontend dari loop tak berujung kalau model menjawab tapi id-nya salah semua
        raise HTTPException(502, f"{provider} menjawab, tetapi tidak ada narasi valid untuk batch ini.")
    _ijd_bulk_cache.clear()  # narasi AI baru -> preview & export xlsx kadaluarsa
    return {"diproses": diproses, "sisa": len(pending) - (len(rows) if force else diproses),
            "provider": provider, "model": model, "provinsi": provinsi,
            "next_after_id": rows[-1]["id"] if force and rows else after_id}


_KML_COORD_RE = re.compile(
    r"<(?:LineString|Point|Polygon)\b[^>]*>.*?<coordinates>\s*([^<]+?)\s*</coordinates>",
    re.DOTALL,
)


def _parse_kml_linestrings(kml_text: str) -> Optional[dict]:
    lines = []
    for match in _KML_COORD_RE.finditer(kml_text):
        raw = match.group(1).strip()
        pts = []
        for token in raw.split():
            parts = token.split(",")
            if len(parts) < 2:
                continue
            lng, lat = float(parts[0]), float(parts[1])
            pts.append([lng, lat])
        if len(pts) >= 2:
            lines.append(pts)

    if not lines:
        return None
    if len(lines) == 1:
        return {"type": "LineString", "coordinates": lines[0]}
    return {"type": "MultiLineString", "coordinates": lines}


def _geojson_line_to_shapely(geojson: dict):
    """GeoJSON LineString/MultiLineString -> geometri shapely.
    MultiLineString(list_of_linestrings) segfaults-into-TypeError pada kombinasi
    shapely/numpy ini (shapely.creation.multilinestrings tersedak object array)
    — lewat WKT untuk menghindari jalur kode itu."""
    if geojson["type"] == "MultiLineString":
        lines = [LineString(coords) for coords in geojson["coordinates"] if len(coords) >= 2]
        wkt = "MULTILINESTRING (" + ", ".join(
            "(" + ", ".join(f"{c[0]} {c[1]}" for c in ls.coords) + ")" for ls in lines
        ) + ")"
        return shapely.wkt.loads(wkt)
    return LineString(geojson["coordinates"])


def _parse_usulan_geometry(content: bytes) -> Optional[dict]:
    """Parse unggahan geometri SITIA apa adanya: sebagian 'KML' ternyata
    KMZ (zip berisi doc.kml) atau bahkan shapefile ter-zip — deteksi dari
    header PK lalu tangani ketiganya. Return geojson LineString/
    MultiLineString atau None."""
    if content[:2] != b"PK":
        return _parse_kml_linestrings(content.decode("utf-8", "replace"))
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile:
        return None
    names = zf.namelist()

    kml = next((n for n in names if n.lower().endswith(".kml")), None)
    if kml:
        return _parse_kml_linestrings(zf.read(kml).decode("utf-8", "replace"))

    kmz = next((n for n in names if n.lower().endswith(".kmz")), None)
    if kmz:
        # zip berisi .kmz (arsip di dalam arsip) — rekursi sekali
        return _parse_usulan_geometry(zf.read(kmz))

    shp = next((n for n in names if n.lower().endswith(".shp")), None)
    if shp:
        with TemporaryDirectory() as tmp:
            # ekstraksi rata (basename saja) — hindari path traversal dari
            # nama entri arsip
            for n in names:
                base = Path(n).name
                if not base:
                    continue
                (Path(tmp) / base).write_bytes(zf.read(n))
            try:
                gdf = gpd.read_file(Path(tmp) / Path(shp).name)
                if gdf.crs and gdf.crs.to_epsg() != 4326:
                    gdf = gdf.to_crs(epsg=4326)
            except Exception:
                return None
        lines = []
        for geom in gdf.geometry:
            if geom is None:
                continue
            if geom.geom_type == "LineString":
                lines.append([[c[0], c[1]] for c in geom.coords])
            elif geom.geom_type == "MultiLineString":
                lines.extend([[c[0], c[1]] for c in g.coords] for g in geom.geoms)
        lines = [l for l in lines if len(l) >= 2]
        if not lines:
            return None
        if len(lines) == 1:
            return {"type": "LineString", "coordinates": lines[0]}
        return {"type": "MultiLineString", "coordinates": lines}
    return None


MAPS_DIR = BASE_DIR / "Maps"

# MAP_LAYER_LABELS / _map_layer_label pindah ke map_layer_labels.py (dipakai
# bersama scripts/import_maps_to_postgis.py, lihat import di atas). MAPS_DIR
# sendiri TETAP di sini apa adanya: masih dipakai scripts/spatial_join_*.py
# dan import_*.py yang baca Maps/ langsung dari disk (di luar cakupan
# migrasi PostGIS ini, lihat CLAUDE.md).
_map_layer_geojson_cache: dict = {}


# --- Layer khusus: Maps/BATAS_ADMINISTRASI.gdb (layer ADMINISTRASI_KECAMATAN_AR
# BIG, 7.283 poligon kecamatan definitif). Diimpor via
# scripts/import_batas_administrasi_kecamatan.py, MENGGANTIKAN sumber lama
# (SHP batas kecamatan nasional Dukcapil Des 2019, Maps/BATAS KECAMATAN/,
# 6.810 poligon TANPA kolom provinsi/kabupaten — dulu perlu dicocokkan lewat
# nama ke penduduk_kecamatan plus heuristik ketetanggaan utk kecamatan
# homonim lintas daerah, lihat riwayat git kalau perlu referensi). Sumber
# gdb ini sudah punya kolom provinsi/kabupaten/kecamatan ASLI per poligon,
# jadi disimpan LANGSUNG sbg kolom kabupaten (=provinsi asli) dan layer
# (=kabupaten/kota asli) di map_layers/map_layer_meta — bukan flat+attrs lagi
# — sehingga endpoint /api/maps/* yang GENERIK (maps_provinces/kabupaten/
# layers/layer di bawah) sudah otomatis melayani hierarki provinsi Indonesia
# -> kabupaten/kota -> poligon kecamatan tanpa pencocokan nama runtime sama
# sekali; tidak ada lagi cabang khusus BATAS_KEC_DIRNAME di endpoint2 itu.
# Provinsi bucket teratas dipatok konstan "BATAS KECAMATAN" supaya topbar
# picker tidak berubah bentuk (satu "provinsi" di picker = seluruh Indonesia,
# lalu "kabupaten" di picker = 34 provinsi asli, lalu "layer" = kabupaten/kota).
#
# _batas_kec_shp() (SHP Dukcapil lama, dibaca langsung dari disk) TETAP ada
# apa adanya — dipakai scripts/spatial_join_kecamatan*.py utk mengisi
# usulan_inpres.kode_kecamatan/usulan_kecamatan_dilalui, jalur yang independen
# dari map_layers/PostGIS dan sengaja TIDAK ikut diganti di sini (beda risiko:
# itu memberi makan skor IJD nasional, ganti sumbernya perlu proses verifikasi
# terpisah, bukan cuma tukar layer overlay peta).
BATAS_KEC_DIRNAME = "BATAS KECAMATAN"
_batas_kec_index_cache: Optional[dict] = None


def _batas_kec_shp() -> Optional[Path]:
    d = MAPS_DIR / BATAS_KEC_DIRNAME
    if not d.is_dir():
        return None
    return next(iter(sorted(d.glob("*.shp"))), None)


def _batas_kec_index() -> dict:
    """{provinsi: {kabupaten_kota: [{kecamatan, kode_kecamatan}]}} — dibaca
    langsung dari kolom kabupaten/layer di map_layers (bukan lagi fuzzy-match
    nama runtime, lihat catatan di atas). Dipakai HANYA oleh
    scripts/import_indeks_penanaman_raster.py sekarang (endpoint maps_*
    di bawah sudah generik). Cache sekali per proses — restart server utk
    lihat hasil impor ulang."""
    global _batas_kec_index_cache
    if _batas_kec_index_cache is not None:
        return _batas_kec_index_cache
    with db_cursor() as cur:
        cur.execute(
            "SELECT kabupaten AS provinsi, layer AS kabupaten_kota, "
            "attrs->>'KECAMATAN' AS kecamatan, (attrs->>'KODE_KECAMATAN')::int AS kode_kecamatan "
            "FROM map_layers WHERE provinsi=%s",
            (BATAS_KEC_DIRNAME,),
        )
        rows = cur.fetchall()
    if not rows:
        raise HTTPException(404, "Layer batas kecamatan belum diimpor ke PostGIS (map_layers) "
                                  "— jalankan scripts/import_batas_administrasi_kecamatan.py")
    index: dict = {}
    for r in rows:
        index.setdefault(r["provinsi"], {}).setdefault(r["kabupaten_kota"], []).append(
            {"kecamatan": r["kecamatan"], "kode_kecamatan": r["kode_kecamatan"]}
        )
    _batas_kec_index_cache = index
    return index


def _batas_kec_layer_geojson(prov: str, kab: str) -> dict:
    """FeatureCollection poligon kecamatan definitif satu kabupaten/kota.
    Dipakai HANYA oleh scripts/import_indeks_penanaman_raster.py (endpoint
    maps_layer() di bawah sudah generik lewat map_layers/map_layer_meta
    langsung). Query SQL biasa via ST_AsGeoJSON — BUKAN lagi WKB+shapely
    dengan heuristik pemilihan bagian poligon homonim spt versi lama: sumber
    gdb ini sudah punya kolom provinsi/kabupaten per poligon jadi tidak ada
    lagi homonim lintas daerah yang perlu dipilah."""
    index = _batas_kec_index()
    if prov not in index or kab not in index[prov]:
        raise HTTPException(404, "Provinsi/kabupaten tidak dikenal di layer batas kecamatan")
    with db_cursor() as cur:
        cur.execute(
            """SELECT jsonb_build_object(
                    'type', 'FeatureCollection',
                    'features', COALESCE(jsonb_agg(jsonb_build_object(
                        'type', 'Feature',
                        'geometry', ST_AsGeoJSON(geom)::jsonb,
                        'properties', attrs
                    )), '[]'::jsonb)
                ) AS fc
               FROM map_layers WHERE provinsi=%s AND kabupaten=%s AND layer=%s""",
            (BATAS_KEC_DIRNAME, prov, kab),
        )
        geojson = cur.fetchone()["fc"]
    geojson["label"] = f"Batas Kecamatan — {kab} ({prov})"
    geojson["kecamatan_tanpa_poligon"] = []
    return geojson


# Join atribut poligon kecamatan (identify di overlay BATAS KECAMATAN) ke
# tabel database — pengguna memilih tabel mana yang dilihat di popup.
KECAMATAN_JOIN_TABLES = {
    "kecamatan_data_turunan": "Data turunan (kepadatan, kendaraan)",
    "penduduk_kecamatan": "Master penduduk kecamatan",
    "usulan_inpres": "Usulan Inpres di kecamatan ini",
    "bps_kecamatan_potensi_tematik": "Potensi & Produksi Tematik (Dalam Angka)",
    "kawasan_tematik": "Kawasan Tematik (A3 IJD)",
    "bappenas_lokus_a": "Lokus Aspek A Bappenas",
}
_USULAN_JOIN_COLS = (
    "id", "nama_ruas", "jenis_penanganan", "panjang_ruas_km",
    "alokasi_usulan_pemda", "prioritas", "verifikasi_balai", "verifikasi_kompetensi",
)


@app.get("/api/kecamatan/{kode_kecamatan}/data")
def kecamatan_join_data(kode_kecamatan: int, tabel: str = "kecamatan_data_turunan"):
    if tabel not in KECAMATAN_JOIN_TABLES:
        raise HTTPException(400, "Tabel tidak dikenal untuk join kecamatan")
    kode_kab = kode_kecamatan // 1000
    kode_prov = kode_kab // 100
    with db_cursor() as cur:
        if tabel == "usulan_inpres":
            cur.execute(
                f"SELECT {', '.join(_USULAN_JOIN_COLS)} FROM usulan_inpres "
                "WHERE kode_kecamatan = %s ORDER BY id LIMIT 50",
                (kode_kecamatan,),
            )
        elif tabel == "kawasan_tematik":
            # Sebagian besar baris level KABUPATEN (kode_kecamatan NULL) --
            # WHERE kode_kecamatan=%s polos melewatkan hampir semuanya.
            # Cocokkan juga via kode_kabupaten turunan dari kode_kecamatan.
            cur.execute(
                f'SELECT * FROM "{tabel}" WHERE kode_kecamatan = %s '
                "OR (kode_kabupaten = %s AND kode_kecamatan IS NULL) LIMIT 20",
                (kode_kecamatan, kode_kab),
            )
        elif tabel == "bappenas_lokus_a":
            # Level bisa KABUPATEN, KECAMATAN, atau PROVINSI -- sama alasan
            # spt kawasan_tematik, ditambah fallback level provinsi.
            cur.execute(
                f'SELECT * FROM "{tabel}" WHERE kode_kecamatan = %s '
                "OR (kode_kabupaten = %s AND (level = 'KABUPATEN' OR kode_kecamatan IS NULL)) "
                "OR (kode_provinsi = %s AND level = 'PROVINSI') LIMIT 20",
                (kode_kecamatan, kode_kab, kode_prov),
            )
        else:
            cur.execute(
                f'SELECT * FROM "{tabel}" WHERE kode_kecamatan = %s LIMIT 20',
                (kode_kecamatan,),
            )
        rows = cur.fetchall()
    columns = [c for c in (rows[0].keys() if rows else []) if c not in DATA_TABLE_SKIP_COLS]
    return {
        "tabel": tabel,
        "label": KECAMATAN_JOIN_TABLES[tabel],
        "tabel_tersedia": [{"tabel": k, "label": v} for k, v in KECAMATAN_JOIN_TABLES.items()],
        "columns": columns,
        "rows": [[jsonable_encoder(r[c]) for c in columns] for r in rows],
    }


# Join identify-popup titik Kantor SAR/Pos SAR (layer map_layers, lihat
# scripts/import_basarnas_to_postgis.py) ke 3 tabel referensi BASARNAS
# (ALUT, Rescuer/Potensi, Ops SAR) -- pola sama dengan
# KECAMATAN_JOIN_TABLES/kecamatan_join_data di atas, tapi kuncinya BUKAN
# kode angka bersih spt kode_kecamatan: cuma nama kota, dan penulisannya
# TIDAK seragam antar sumber (diverifikasi manual):
#   map_layers.attrs "Nama Kantor SAR"/nama_kantor: "Kantor Pencarian dan
#     Pertolongan Ambon" (title case, prefix lengkap)
#   basarnas_alut.kantor_sar: "AMBON" (upper, cuma nama kota)
#   basarnas_rescuer_potensi.satuan_kerja: "Ambon" (title case, cuma nama kota)
#   basarnas_ops_sar.kantor_sar: "KANTOR PENCARIAN DAN PERTOLONGAN AMBON"
#     (upper, prefix lengkap, kadang spasi ganda -- lihat "...  JAKARTA")
# _kantor_sar_kota() mengekstrak nama kota dari prefix "Kantor Pencarian
# dan Pertolongan " (kalau ada), lalu tiap query di bawah ILIKE/ILIKE %..%
# sesuai formatnya -- best-effort text match, TIDAK dijamin 100% akurat
# utk kantor dengan nama kota yang ambigu, sama semangatnya dgn fuzzy-match
# lain di kodebase ini (mis. build_wilayah_mapping.py).
KANTOR_SAR_JOIN_TABLES = {
    "basarnas_alut": "Inventaris ALUT (Alat Utama)",
    "basarnas_rescuer_potensi": "Komposisi Tenaga & Potensi SAR",
    "basarnas_ops_sar": "Insiden Operasi SAR (2021-2025)",
}
_KANTOR_SAR_PREFIX_RE = re.compile(r"^kantor\s+pencarian\s+dan\s+pertolongan\s+", re.IGNORECASE)


def _kantor_sar_kota(nama_kantor: str) -> str:
    return _KANTOR_SAR_PREFIX_RE.sub("", nama_kantor.strip()).strip()


@app.get("/api/kantor-sar/data")
def kantor_sar_join_data(nama_kantor: str, tabel: str = "basarnas_alut"):
    if tabel not in KANTOR_SAR_JOIN_TABLES:
        raise HTTPException(400, "Tabel tidak dikenal untuk join Kantor SAR")
    kota = _kantor_sar_kota(nama_kantor)
    with db_cursor() as cur:
        if tabel == "basarnas_alut":
            cur.execute(
                "SELECT matra, kendaraan, plat_lambung, merk_type, tahun, kondisi_kategori, keterangan "
                "FROM basarnas_alut WHERE kantor_sar ILIKE %s ORDER BY matra, kendaraan LIMIT 100",
                (kota,),
            )
        elif tabel == "basarnas_rescuer_potensi":
            cur.execute(
                "SELECT satuan_kerja, tenaga_rescuer, tenaga_abk, tenaga_operator_komunikasi, tenaga_medis, "
                "tenaga_total, potensi_literasi, potensi_terlatih, potensi_kompeten, potensi_total, grand_total "
                "FROM basarnas_rescuer_potensi WHERE satuan_kerja ILIKE %s LIMIT 20",
                (kota,),
            )
        else:  # basarnas_ops_sar
            cur.execute(
                "SELECT tahun_sumber, jenis_kecelakaan, sub_jenis_kecelakaan, waktu_kejadian, korban, "
                "selamat, meninggal_dunia, dalam_pencarian_hilang FROM basarnas_ops_sar "
                "WHERE kantor_sar ILIKE %s ORDER BY waktu_kejadian DESC NULLS LAST LIMIT 50",
                (f"%{kota}%",),
            )
        rows = cur.fetchall()
    columns = [c for c in (rows[0].keys() if rows else []) if c not in DATA_TABLE_SKIP_COLS]
    return {
        "tabel": tabel,
        "label": KANTOR_SAR_JOIN_TABLES[tabel],
        "tabel_tersedia": [{"tabel": k, "label": v} for k, v in KANTOR_SAR_JOIN_TABLES.items()],
        "columns": columns,
        "rows": [[jsonable_encoder(r[c]) for c in columns] for r in rows],
    }


# Join identify-popup titik UPT BPSDM Perhubungan (bucket "BPSDM PERHUBUNGAN",
# scripts/import_bpsdm_perhubungan.py) ke tabel bpsdm_* -- pola sama dgn
# KANTOR_SAR_JOIN_TABLES, tapi kuncinya kode_upt exact (attrs "Kode UPT BPSDMP"),
# bukan pencocokan teks: nama UPT sudah dipetakan ke kode saat impor.
BPSDM_JOIN_TABLES = {
    "bpsdm_mahasiswa_lulusan": ("Peminat, Mahasiswa & Lulusan per Prodi",
        "SELECT program_studi, mahasiswa_2026, peminat_mandiri_2025, peminat_mandiri_2026, "
        "peminat_polbit_2025, lulusan_2023, lulusan_2024, lulusan_2025, lulusan_2026 "
        "FROM bpsdm_mahasiswa_lulusan WHERE kode_upt = %s ORDER BY id"),
    "bpsdm_penyerapan_lulusan": ("Penyerapan Lulusan 2025",
        "SELECT program_studi, pns, ppnpn, bumn_bumd, swasta, belum_bekerja, total_bekerja, total_lulusan, "
        "terserap_pct, catatan_data FROM bpsdm_penyerapan_lulusan WHERE kode_upt = %s ORDER BY id"),
    "bpsdm_dosen_prodi": ("Dosen & Akreditasi per Prodi",
        "SELECT jenjang, program_studi, akreditasi, asisten_ahli, lektor, lektor_kepala, guru_besar, jumlah_dosen "
        "FROM bpsdm_dosen_prodi WHERE kode_upt = %s ORDER BY id"),
    "bpsdm_prodi": ("Daftar Program Studi",
        "SELECT jenjang, program_studi FROM bpsdm_prodi WHERE kode_upt = %s ORDER BY id"),
    "bpsdm_sertifikat": ("Sertifikat Diterbitkan",
        "SELECT periode, jumlah_jenis_sertifikat, jumlah_orang_tersertifikasi, catatan_data "
        "FROM bpsdm_sertifikat WHERE kode_upt = %s ORDER BY id"),
    "bpsdm_fasilitas": ("Fasilitas per Tahun",
        "SELECT tahun, simulator_unit, kendaraan_kapal_pesawat_latih_unit, kelas_unit, kelas_kapasitas_orang, "
        "laboratorium_unit, asrama_unit, asrama_kapasitas_orang, aula_unit "
        "FROM bpsdm_fasilitas WHERE kode_upt = %s ORDER BY tahun DESC"),
}


# Join titik layer "PELABUHAN RIPN" (attr "ID Pelabuhan RIPN") ke tabel kinerja/fasilitas
# (scripts/import_pelabuhan_ripn.py). Kunci id_ripn, bukan kode pelabuhan (SEL/SAI/PJA ganda).
PELABUHAN_RIPN_JOIN_TABLES = {
    "pelabuhan_kinerja": ("Kinerja 2021-2024 (BPS)",
        "SELECT tahun, unit_dn, gt_dn, unit_ln, gt_ln, penumpang_datang_dn, penumpang_berangkat_dn, "
        "bongkar_dn_ton, muat_dn_ton, bongkar_ln_ton, muat_ln_ton, total_ton_bersih, keterangan, catatan_data "
        "FROM pelabuhan_kinerja WHERE id_ripn = %s ORDER BY tahun"),
    "pelabuhan_fasilitas_komponen": ("Fasilitas per komponen",
        "SELECT jenis_komponen, nama_komponen, panjang_m, lebar_m, luas, satuan_luas, keterangan, tahun "
        "FROM pelabuhan_fasilitas_komponen WHERE id_ripn = %s ORDER BY jenis_komponen, nama_komponen"),
    "pelabuhan_ripn": ("Profil & hierarki rencana RIPN",
        "SELECT kode_pelabuhan, hierarki, hierarki_2017, hierarki_2022, hierarki_2027, hierarki_2037, "
        "keterangan_ripn, tipe_khusus, kabupaten_kota, provinsi, dasar_kode, catatan_data "
        "FROM pelabuhan_ripn WHERE id_ripn = %s"),
}


@app.get("/api/pelabuhan-ripn/data")
def pelabuhan_ripn_join_data(id_ripn: int, tabel: str = "pelabuhan_kinerja"):
    if tabel not in PELABUHAN_RIPN_JOIN_TABLES:
        raise HTTPException(400, "Tabel tidak dikenal untuk join pelabuhan RIPN")
    label, sql = PELABUHAN_RIPN_JOIN_TABLES[tabel]
    with db_cursor() as cur:
        cur.execute(sql, (id_ripn,))
        rows = cur.fetchall()
    columns = list(rows[0].keys()) if rows else []
    return {
        "tabel": tabel,
        "label": label,
        "tabel_tersedia": [{"tabel": k, "label": v[0]} for k, v in PELABUHAN_RIPN_JOIN_TABLES.items()],
        "columns": columns,
        "rows": [[jsonable_encoder(r[c]) for c in columns] for r in rows],
    }


@app.get("/api/bpsdm/data")
def bpsdm_join_data(kode_upt: str, tabel: str = "bpsdm_mahasiswa_lulusan"):
    if tabel not in BPSDM_JOIN_TABLES:
        raise HTTPException(400, "Tabel tidak dikenal untuk join UPT BPSDM")
    label, sql = BPSDM_JOIN_TABLES[tabel]
    with db_cursor() as cur:
        cur.execute(sql, (kode_upt,))
        rows = cur.fetchall()
    columns = list(rows[0].keys()) if rows else []
    return {
        "tabel": tabel,
        "label": label,
        "tabel_tersedia": [{"tabel": k, "label": v[0]} for k, v in BPSDM_JOIN_TABLES.items()],
        "columns": columns,
        "rows": [[jsonable_encoder(r[c]) for c in columns] for r in rows],
    }


# Wilayah tanggung jawab SAR untuk satu Kantor SAR (24 Sep 2026): klik titik
# Kantor SAR/Pos SAR di peta (mode Identify) -> poligon wilayah kerjanya
# ditampilkan. Kunci = nama kota (prefix "Kantor Pencarian dan Pertolongan"
# dibuang, sama _kantor_sar_kota di atas) ke attrs "Nama Kantor Pencarian dan
# Pertolongan" layer WILAYAH TANGGUNG JAWAB SAR (43 poligon, 43/47 Kantor SAR
# cocok; Banyuwangi, Surakarta, Kantor Pusat, Balai SDM PP tidak punya poligon
# -> tersedia=false). Poligon aslinya ~20 MB total (maks 1,8 MB per kantor),
# jadi disederhanakan server-side (toleransi 0.002 derajat ~ 200 m) dan
# di-cache per kota di memori (restart untuk menyegarkan re-import).
_sar_wilayah_cache = {}


@app.get("/api/kantor-sar/wilayah")
def kantor_sar_wilayah(nama_kantor: str):
    kota = _kantor_sar_kota(nama_kantor)
    key = kota.lower()
    if key not in _sar_wilayah_cache:
        with db_cursor() as cur:
            cur.execute(
                "SELECT attrs, ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, 0.002)) AS gj, "
                "ST_Area(geom::geography) / 1e6 AS luas_km2 "
                "FROM map_layers WHERE provinsi = 'BASARNAS' AND layer = 'WILAYAH TANGGUNG JAWAB SAR' "
                "AND lower(attrs->>'Nama Kantor Pencarian dan Pertolongan') = %s LIMIT 1",
                (key,),
            )
            row = cur.fetchone()
        if row is None:
            _sar_wilayah_cache[key] = {"tersedia": False, "kantor": kota,
                                       "catatan": "Poligon wilayah tanggung jawab untuk kantor ini tidak ada di data sumber."}
        else:
            _sar_wilayah_cache[key] = {
                "tersedia": True, "kantor": kota,
                "call_sign": row["attrs"].get("Call Sign"), "tipe_kelas": row["attrs"].get("Tipe Kelas"),
                "luas_km2": round(float(row["luas_km2"]), 1),
                "geojson": {"type": "Feature", "properties": {}, "geometry": json.loads(row["gj"])},
            }
    return _sar_wilayah_cache[key]


# Join identify-popup layer "BATAS PROVINSI" (attrs.PROVINSI, nama provinsi
# lengkap) ke anev_laka_lantas_polda (scripts/schema_anev_laka_lantas.sql,
# statistik kecelakaan lalu lintas Korlantas POLRI per POLDA 2020-2025) --
# pola sama dengan KANTOR_SAR_JOIN_TABLES di atas, tapi kuncinya BUKAN nama
# kota melainkan nama polda, yang TIDAK selalu sama dengan nama provinsinya
# (mis. DKI Jakarta -> "METRO JAYA", bukan "DKI"/"JAKARTA") -- makanya perlu
# tabel padanan eksplisit, bukan strip-prefix best-effort spt
# _kantor_sar_kota. Papua Selatan & Papua Pegunungan (provinsi DOB 2022)
# SENGAJA tidak ada di peta ini -- anev_laka_lantas_polda belum punya baris
# POLDA tersendiri utk keduanya di sumber datanya.
PROVINSI_POLDA_MAP = {
    "ACEH": "ACEH", "SUMATERA UTARA": "SUMUT", "SUMATERA BARAT": "SUMBAR",
    "RIAU": "RIAU", "JAMBI": "JAMBI", "SUMATERA SELATAN": "SUMSEL",
    "BENGKULU": "BENGKULU", "LAMPUNG": "LAMPUNG",
    "KEPULAUAN BANGKA BELITUNG": "BABEL", "KEPULAUAN RIAU": "KEPRI",
    "DAERAH KHUSUS IBUKOTA JAKARTA": "METRO JAYA", "JAWA BARAT": "JABAR",
    "JAWA TENGAH": "JATENG", "DAERAH ISTIMEWA YOGYAKARTA": "DIY",
    "JAWA TIMUR": "JATIM", "BANTEN": "BANTEN", "BALI": "BALI",
    "NUSA TENGGARA BARAT": "NTB", "NUSA TENGGARA TIMUR": "NTT",
    "KALIMANTAN BARAT": "KALBAR", "KALIMANTAN TENGAH": "KALTENG",
    "KALIMANTAN SELATAN": "KALSEL", "KALIMANTAN TIMUR": "KALTIM",
    "KALIMANTAN UTARA": "KALTARA", "SULAWESI UTARA": "SULUT",
    "SULAWESI TENGAH": "SULTENG", "SULAWESI SELATAN": "SULSEL",
    "SULAWESI TENGGARA": "SULTRA", "GORONTALO": "GORONTALO",
    "SULAWESI BARAT": "SULBAR", "MALUKU": "MALUKU", "MALUKU UTARA": "MALUT",
    "PAPUA": "PAPUA", "PAPUA BARAT": "PAPUA BARAT",
    "PAPUA BARAT DAYA": "PAPUA BARAT DAYA", "PAPUA TENGAH": "PAPUA TENGAH",
}


@app.get("/api/provinsi/{provinsi}/laka-lantas")
def provinsi_laka_lantas(provinsi: str):
    polda = PROVINSI_POLDA_MAP.get(provinsi.strip().upper())
    if not polda:
        return {"tersedia": False, "provinsi": provinsi, "polda": None, "rows": []}
    with db_cursor() as cur:
        cur.execute(
            "SELECT tahun, kejadian, korban_md, korban_lb, korban_lr, kerugian_materi "
            "FROM anev_laka_lantas_polda WHERE polda=%s ORDER BY tahun",
            (polda,),
        )
        rows = cur.fetchall()
    return {
        "tersedia": bool(rows), "provinsi": provinsi, "polda": polda,
        "rows": [jsonable_encoder(dict(r)) for r in rows],
    }


@app.get("/api/maps/provinces")
def maps_provinces():
    with db_cursor() as cur:
        # kabupaten_count_tanpa_koridor: jumlah kabupaten yg punya layer SELAIN
        # "PETA KORIDOR" -- dipakai kategori "Jalan" di maps-overlay.js (yang
        # men-exclude PETA KORIDOR) supaya provinsi yg isinya cuma PETA KORIDOR
        # tidak tampil sbg node "N kab/kota" yang ternyata "Belum ada data".
        cur.execute(
            "SELECT provinsi, COUNT(DISTINCT kabupaten) AS kabupaten_count, "
            "COUNT(DISTINCT kabupaten) FILTER (WHERE layer <> 'PETA KORIDOR') AS kabupaten_count_tanpa_koridor "
            "FROM map_layer_meta GROUP BY provinsi ORDER BY provinsi"
        )
        rows = cur.fetchall()
    return [{"provinsi": r["provinsi"], "kabupaten_count": r["kabupaten_count"],
             "kabupaten_count_tanpa_koridor": r["kabupaten_count_tanpa_koridor"]} for r in rows]


# Pemecahan per provinsi utk bucket nasional FLAT (kabupaten="", mis. JALAN
# NASIONAL, PELABUHAN): scripts/build_map_layer_wilayah.py mengisi
# map_layers.wilayah_provinsi (array nama provinsi dari poligon BATAS PROVINSI).
# Nama provinsi itu lalu dipakai sbg "kabupaten virtual" -- kunci
# (bucket, "Aceh", layer) -- jadi frontend (mapLayerKey, cetak, unduh SHP)
# tak perlu tahu apa-apa. Aman krn bucket flat tak punya kabupaten asli selain "".
# Bucket yang masih punya baris NULL (baru diimpor ulang, skrip belum dijalankan
# ulang) otomatis kembali ke tampilan nasional saja.
_MAP_BUCKET_TANPA_PECAHAN = {"BATAS PROVINSI"}


def _map_layers_punya_kolom_wilayah(cur) -> bool:
    cur.execute("SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'map_layers' AND column_name = 'wilayah_provinsi'")
    return cur.fetchone() is not None


def _map_layer_pecahan_provinsi(cur, provinsi: str, exclude_layer: str = ""):
    """Daftar entri virtual per provinsi utk bucket flat, atau None bila tak berlaku."""
    if provinsi in _MAP_BUCKET_TANPA_PECAHAN or not _map_layers_punya_kolom_wilayah(cur):
        return None
    cur.execute("SELECT bool_and(kabupaten = '') AS flat, COUNT(*) FILTER (WHERE layer <> %s) AS n "
                "FROM map_layer_meta WHERE provinsi = %s", (exclude_layer, provinsi))
    meta = cur.fetchone()
    if not meta or not meta["flat"]:
        return None
    cur.execute("SELECT 1 FROM map_layers WHERE provinsi = %s AND kabupaten = '' "
                "AND wilayah_provinsi IS NULL LIMIT 1", (provinsi,))
    if cur.fetchone():
        return None
    cur.execute(
        "SELECT w, COUNT(DISTINCT layer) AS layer_count "
        "FROM map_layers, unnest(wilayah_provinsi) AS w "
        "WHERE provinsi = %s AND kabupaten = '' AND layer <> %s GROUP BY w ORDER BY w",
        (provinsi, exclude_layer),
    )
    rows = cur.fetchall()
    if len(rows) < 2:  # semua fitur di satu provinsi (mis. Klaster Merauke): tak perlu dipecah
        return None
    return ([{"kabupaten": "", "layer_count": meta["n"], "label": "Seluruh Indonesia"}]
            + [{"kabupaten": r["w"], "layer_count": r["layer_count"]} for r in rows])


def _map_layer_sumber(cur, provinsi: str, kabupaten: str, layer: str):
    """(meta, where_sql, params) satu layer overlay, termasuk kunci virtual per
    provinsi (lihat _map_layer_pecahan_provinsi). 404 bila tak ditemukan."""
    cur.execute(
        "SELECT label, feature_count, size_mb, imported_at FROM map_layer_meta "
        "WHERE provinsi=%s AND kabupaten=%s AND layer=%s",
        (provinsi, kabupaten, layer),
    )
    meta = cur.fetchone()
    if meta:
        return dict(meta), "provinsi=%s AND kabupaten=%s AND layer=%s", (provinsi, kabupaten, layer)
    if kabupaten and provinsi not in _MAP_BUCKET_TANPA_PECAHAN and _map_layers_punya_kolom_wilayah(cur):
        cur.execute(
            "SELECT label, feature_count, size_mb, imported_at FROM map_layer_meta "
            "WHERE provinsi=%s AND kabupaten='' AND layer=%s",
            (provinsi, layer),
        )
        meta = cur.fetchone()
        if meta:
            cur.execute(
                "SELECT COUNT(*) FILTER (WHERE wilayah_provinsi @> ARRAY[%s]) AS n, "
                "COUNT(*) FILTER (WHERE wilayah_provinsi IS NULL) AS belum "
                "FROM map_layers WHERE provinsi=%s AND kabupaten='' AND layer=%s",
                (kabupaten, provinsi, layer),
            )
            hit = cur.fetchone()
            if hit["n"] and not hit["belum"]:
                meta = dict(meta)
                total = meta["feature_count"] or hit["n"]
                meta["size_mb"] = (round(float(meta["size_mb"]) * hit["n"] / total, 2)
                                   if meta["size_mb"] is not None else None)
                meta["feature_count"] = hit["n"]
                meta["feature_count_sumber"] = total  # dasar keputusan simplifikasi = layer nasionalnya
                meta["label"] = f"{meta['label'] or _map_layer_label(layer)} — {kabupaten}"
                return (meta, "provinsi=%s AND kabupaten='' AND layer=%s AND wilayah_provinsi @> ARRAY[%s]",
                        (provinsi, layer, kabupaten))
    raise HTTPException(404, "Layer tidak ditemukan")


@app.get("/api/maps/kabupaten")
def maps_kabupaten(provinsi: str, exclude_layer: str = "", only_layer: str = "", per_provinsi: bool = False):
    # per_provinsi: hanya dikirim tree Overlay Peta (maps-overlay.js). Tool chat
    # daftar_layer_peta_overlay memanggil fungsi ini tanpa argumen tsb, jadi
    # tetap melihat bucket flat apa adanya (kabupaten="").
    if per_provinsi and not only_layer:
        with db_cursor() as cur:
            pecahan = _map_layer_pecahan_provinsi(cur, provinsi, exclude_layer)
        if pecahan:
            return pecahan
    # exclude_layer: dipakai frontend (lihat maps-overlay.js) supaya kabupaten
    # yang HANYA punya layer "PETA KORIDOR" (kabupaten itu dari shp PETA
    # KORIDOR yang tidak persis merge nama dgn folder Maps/ RBI lama, lihat
    # scripts/import_peta_koridor_to_postgis.py) tidak nyempil sbg entri
    # "layer_count" positif tapi ternyata kosong saat di-drill di kategori
    # "Jalan" biasa -- PETA KORIDOR sendiri sudah punya kategori tree terpisah.
    # only_layer: kebalikannya, dipakai kategori "Peta Koridor" itu sendiri
    # supaya "layer_count" yang tampil di node kabupaten menghitung cuma
    # layer itu (1), bukan seluruh layer kabupaten (mis. 2 kalau kabupaten
    # itu juga py layer jalan RBI) -- count harus konsisten dgn jumlah
    # checkbox yang benar2 dirender loadLayerChildren(onlyLayer=...).
    with db_cursor() as cur:
        if only_layer:
            cur.execute(
                "SELECT kabupaten, COUNT(*) AS layer_count FROM map_layer_meta "
                "WHERE provinsi=%s AND layer = %s GROUP BY kabupaten ORDER BY kabupaten",
                (provinsi, only_layer),
            )
        elif exclude_layer:
            cur.execute(
                "SELECT kabupaten, COUNT(*) AS layer_count FROM map_layer_meta "
                "WHERE provinsi=%s AND layer != %s GROUP BY kabupaten ORDER BY kabupaten",
                (provinsi, exclude_layer),
            )
        else:
            cur.execute(
                "SELECT kabupaten, COUNT(*) AS layer_count FROM map_layer_meta "
                "WHERE provinsi=%s GROUP BY kabupaten ORDER BY kabupaten",
                (provinsi,),
            )
        rows = cur.fetchall()
    return [
        {
            "kabupaten": r["kabupaten"],
            "layer_count": r["layer_count"],
            **({"label": provinsi} if r["kabupaten"] == "" else {}),
        }
        for r in rows
    ]


@app.get("/api/maps/layers")
def maps_layers(provinsi: str, kabupaten: str = ""):
    with db_cursor() as cur:
        cur.execute(
            "SELECT layer, label, size_mb FROM map_layer_meta "
            "WHERE provinsi=%s AND kabupaten=%s ORDER BY layer",
            (provinsi, kabupaten),
        )
        rows = cur.fetchall()
        if (not rows and kabupaten and provinsi not in _MAP_BUCKET_TANPA_PECAHAN
                and _map_layers_punya_kolom_wilayah(cur)):
            # kunci virtual per provinsi: layer bucket flat yang punya fitur di provinsi itu;
            # size_mb = perkiraan proporsional jumlah fitur
            cur.execute(
                """SELECT m.layer, meta.label,
                          ROUND(meta.size_mb * COUNT(*) / NULLIF(meta.feature_count, 0), 2) AS size_mb
                   FROM map_layers m JOIN map_layer_meta meta
                     ON meta.provinsi = m.provinsi AND meta.kabupaten = '' AND meta.layer = m.layer
                   WHERE m.provinsi=%s AND m.kabupaten='' AND m.wilayah_provinsi @> ARRAY[%s]
                   GROUP BY m.layer, meta.label, meta.size_mb, meta.feature_count ORDER BY m.layer""",
                (provinsi, kabupaten),
            )
            rows = cur.fetchall()
    return [
        {"layer": r["layer"], "label": r["label"] or _map_layer_label(r["layer"]),
         "size_mb": float(r["size_mb"]) if r["size_mb"] is not None else None}
        for r in rows
    ]


# Layer peta (PostGIS map_layers). Payload GeoJSON layer besar (Jalan Nasional
# ~9 MB, Subklaster ~11 MB) mahal dihitung (Jalan Nasional ~7 dtk di staging 2
# vCPU), jadi hasilnya disimpan sbg berkas .json.gz di DISK (.cache/maplayer/),
# BERSAMA semua worker uvicorn -- bukan dict per-proses spt dulu (tiap worker
# menghitung & menyimpan salinan sendiri di RAM). Kunci cache = hash
# (provinsi, kabupaten, layer) + map_layer_meta.imported_at + feature_count
# + versi format, jadi impor ulang (yang selalu mengisi ulang meta) OTOMATIS
# membuat cache lama tak terpakai -- tak perlu restart server. Klien selalu
# revalidasi lewat ETag (304 tanpa unduh ulang, Cache-Control: no-cache).
# Skrip yang mengubah attrs TANPA menyentuh meta (mis. import_iri_ruas_nasional.py)
# wajib memperbarui imported_at.
_MAP_LAYER_CACHE_DIR = Path(__file__).resolve().parent / ".cache" / "maplayer"
_MAP_LAYER_CACHE_VERSI = "v3-wilayah"  # ubah bila format payload berubah
_MAP_LAYER_WARM = [
    ("JALAN NASIONAL", "", "Jalan Nasional"), ("JALAN PROVINSI", "", "Jalan Provinsi_up"),
    ("JALAN TOL", "", "Jalan_Tol"), ("BANDARA", "", "Bandara"),
]
# Level of detail menurut zoom (maps-overlay.js mapLayerLodForZoom): 0 = zoom <=6
# (nasional), 1 = zoom 7-9 (provinsi), 2 = detail (perilaku lama). Toleransi
# dalam derajat (0.01 ~ 1 km, 0.002 ~ 200 m) -- di bawah 1 piksel pada zoom itu.
# Hanya berlaku utk layer garis/poligon BERAT (>= _MAP_LAYER_LOD_MIN_TITIK
# vertex); layer lain selalu dilayani lod 2 dan payload-nya memberi tahu klien
# (lod_tersedia=false) supaya tidak minta ulang saat zoom berubah.
_MAP_LAYER_LOD_TOLERANSI = {0: 0.01, 1: 0.002}
_MAP_LAYER_LOD_MIN_TITIK = 50_000


def _map_layer_payload(provinsi: str, kabupaten: str, layer: str, lod: int = 2):
    """(etag, bytes_gzip) payload GeoJSON layer; dibangun dari PostGIS bila belum ada di cache disk."""
    import hashlib
    if lod not in _MAP_LAYER_LOD_TOLERANSI:
        lod = 2

    def lokasi(lod_):
        kunci = f"{provinsi}|{kabupaten}|{layer}" + (f"|lod{lod_}" if lod_ != 2 else "")
        awalan_ = hashlib.sha1(kunci.encode()).hexdigest()[:16]
        versi = f"{meta['imported_at']}|{meta['feature_count']}|{_MAP_LAYER_CACHE_VERSI}"
        etag_ = f'"{awalan_}-{hashlib.sha1(versi.encode()).hexdigest()[:12]}"'
        return awalan_, etag_, _MAP_LAYER_CACHE_DIR / (etag_.strip('"') + ".json.gz")

    with db_cursor() as cur:
        meta, where_sql, where_params = _map_layer_sumber(cur, provinsi, kabupaten, layer)
        awalan, etag, berkas = lokasi(lod)
        if berkas.exists():
            return etag, berkas.read_bytes()

        cur.execute(
            f"SELECT COALESCE(SUM(ST_NPoints(geom)), 0) AS titik, MAX(ST_Dimension(geom)) AS dim "
            f"FROM map_layers WHERE {where_sql}",
            where_params,
        )
        info = cur.fetchone()
        lod_tersedia = (info["dim"] or 0) > 0 and info["titik"] >= _MAP_LAYER_LOD_MIN_TITIK
        if lod != 2 and not lod_tersedia:
            lod = 2
            awalan, etag, berkas = lokasi(lod)
            if berkas.exists():
                return etag, berkas.read_bytes()

        if lod != 2:
            geom_expr, presisi = f"ST_SimplifyPreserveTopology(geom, {_MAP_LAYER_LOD_TOLERANSI[lod]})", 4
        else:
            # Heavy layers (e.g. KONTUR, tens of MB of contour lines) are
            # simplified so the browser doesn't choke on rendering; tolerance is
            # in degrees (~0.00015 deg ~ 15-17m at this latitude), fine for
            # on-screen display. Koordinat dibulatkan 5 desimal (~1 m): ~30% lebih kecil.
            simplify = (meta.get("feature_count_sumber") or meta["feature_count"] or 0) > 3000
            geom_expr, presisi = ("ST_SimplifyPreserveTopology(geom, 0.00015)" if simplify else "geom"), 5

        # Satu pembangunan per layer pada satu waktu, lintas worker: request lain
        # utk layer yg sama menunggu berkas hasilnya alih-alih ikut membangun
        # (4 Okt 2026: 4 layer berat dibangun bersamaan -> PostgreSQL kena OOM-kill).
        _MAP_LAYER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        kunci_bangun = berkas.with_suffix(".lock")
        mulai = time.time()
        while not _ambil_kunci_berkas(kunci_bangun):
            if berkas.exists():
                return etag, berkas.read_bytes()
            if time.time() - mulai > _MAP_LAYER_TUNGGU_BANGUN_DETIK:
                break  # pemegang kunci terlalu lama -- bangun sendiri
            time.sleep(0.5)
        try:
            if berkas.exists():  # selesai dibangun proses lain tepat sebelum kunci didapat
                return etag, berkas.read_bytes()
            kepala = {"type": "FeatureCollection", "label": meta["label"] or _map_layer_label(layer),
                      "lod": lod, "lod_tersedia": lod_tersedia}
            tmp = berkas.with_name(berkas.name + f".{os.getpid()}.tmp")
            try:
                with open(tmp, "wb") as f:
                    _map_layer_tulis_geojson(cur, where_sql, where_params, geom_expr, presisi, kepala, f)
                os.replace(tmp, berkas)
                for lama in _MAP_LAYER_CACHE_DIR.glob(f"{awalan}-*.json.gz"):  # buang versi lama layer yg sama
                    if lama != berkas:
                        lama.unlink(missing_ok=True)
                return etag, berkas.read_bytes()
            except OSError as e:  # cache disk hanya optimasi; gagal tulis tak boleh menggagalkan request
                print(f"  [map-layer-cache] gagal menyimpan {berkas.name}: {e}")
                tmp.unlink(missing_ok=True)
                buf = io.BytesIO()
                _map_layer_tulis_geojson(cur, where_sql, where_params, geom_expr, presisi, kepala, buf)
                return etag, buf.getvalue()
        finally:
            kunci_bangun.unlink(missing_ok=True)


_MAP_LAYER_TUNGGU_BANGUN_DETIK = 300
_MAP_LAYER_BATCH_BARIS = 500


def _ambil_kunci_berkas(path: Path) -> bool:
    """Kunci lintas proses (O_EXCL). Kunci yg lebih tua dari 15 menit dianggap
    sisa proses yang mati. Sama dgn shared_cache._ambil_kunci."""
    from shared_cache import _ambil_kunci
    return _ambil_kunci(path)


def _map_layer_tulis_geojson(cur, where_sql, where_params, geom_expr, presisi, kepala: dict, fileobj):
    """Tulis FeatureCollection ber-gzip ke fileobj BARIS PER BARIS lewat cursor sisi
    server. Dulu seluruh koleksi dirakit sbg satu jsonb (jsonb_agg) di PostgreSQL lalu
    di-parse utuh di Python -- layer dgn atribut ratusan MB (SUBKLASTER DETAIL di
    staging, 4 Okt 2026) menghabiskan beberapa GB per request. Kini memori ~1 batch
    baris: geometri (ST_AsGeoJSON) & atribut (attrs::text) disisipkan apa adanya
    sbg teks JSON, tanpa parse ulang."""
    import gzip
    awal = json.dumps(kepala, ensure_ascii=False, separators=(",", ":"))[:-1] + ',"features":['
    with gzip.GzipFile(fileobj=fileobj, mode="wb", compresslevel=6) as gz:
        gz.write(awal.encode("utf-8"))
        pertama = True
        with cur.connection.cursor(name=f"maplayer_{os.getpid()}_{int(time.time() * 1000)}") as sc:
            sc.itersize = _MAP_LAYER_BATCH_BARIS
            sc.execute(f"SELECT ST_AsGeoJSON({geom_expr}, {presisi}) AS g, attrs::text AS a "
                       f"FROM map_layers WHERE {where_sql}", where_params)
            for baris in sc:
                g, a = (baris["g"], baris["a"]) if isinstance(baris, dict) else baris
                if g is None:
                    continue
                gz.write(((b"" if pertama else b",") + b'{"type":"Feature","geometry":' + g.encode("utf-8")
                          + b',"properties":' + (a or "{}").encode("utf-8") + b"}"))
                pertama = False
        gz.write(b"]}")


def _warm_map_layer_cache():
    """Bangun cache disk layer populer (pertama kali Jalan Nasional ~7 dtk). Dipanggil
    berurutan oleh warm-up startup tunggal (_warm_ijd_bulk_cache_nasional), yang sudah
    memastikan hanya satu worker menjalankannya."""
    for prov, kab, lay in _MAP_LAYER_WARM:
        for lod in (2, 0):  # detail + tampilan nasional (zoom awal peta)
            try:
                _map_layer_payload(prov, kab, lay, lod)
            except Exception as e:  # noqa: BLE001
                print(f"  [warm-cache] layer {lay} lod {lod}: {e}")


@app.get("/api/maps/layer")
def maps_layer(request: Request, provinsi: str, layer: str, kabupaten: str = "", lod: int = 2):
    import gzip
    etag, gz = _map_layer_payload(provinsi, kabupaten, layer, lod)
    kepala = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=kepala)
    if "gzip" in request.headers.get("accept-encoding", "").lower():
        return Response(content=gz, media_type="application/json", headers={**kepala, "Content-Encoding": "gzip"})
    return Response(content=gzip.decompress(gz), media_type="application/json", headers=kepala)


@app.get("/api/maps/layer/export/shp")
def maps_layer_export_shp(provinsi: str, layer: str, kabupaten: str = ""):
    """Unduh satu layer overlay peta (map_layers) sbg SHP + seluruh atribut
    sumbernya (attrs JSONB, apa adanya -- BUKAN yg sudah disederhanakan spt
    /api/maps/layer utk tampilan layar). Nama kolom SHP dibatasi format DBF
    (maks 10 karakter) -- KAMUS_KOLOM.txt di dalam zip memetakan balik ke nama
    aslinya, pola yang sama dgn KAMUS_KOLOM.txt di skrip import_*_to_postgis.py."""
    import shapely.wkb

    with db_cursor() as cur:
        meta, where_sql, where_params = _map_layer_sumber(cur, provinsi, kabupaten, layer)

        # Sebagian kecil layer (mis. SUBKLASTER) punya baris GeometryCollection nyasar di antara
        # Polygon/MultiPolygon (sisa proses geopandas dissolve/union saat impor) -- SHP mewajibkan
        # satu jenis geometri per file, jadi dipaksa ke dimensi geometri yang PALING BANYAK dulu
        # (0=titik, 1=garis, 2=poligon) via ST_CollectionExtract; baris yg jenisnya beda dilewati.
        cur.execute(
            f"SELECT ST_Dimension(geom) AS d, count(*) AS n FROM map_layers "
            f"WHERE {where_sql} GROUP BY 1 ORDER BY n DESC LIMIT 1",
            where_params,
        )
        dim_row = cur.fetchone()
        dim = int(dim_row["d"]) if dim_row and dim_row["d"] is not None else None
        geom_expr = f"ST_CollectionExtract(ST_MakeValid(geom), {dim + 1})" if dim is not None else "geom"

        cur.execute(
            f"SELECT attrs, ST_AsBinary({geom_expr}) AS g FROM map_layers WHERE {where_sql}",
            where_params,
        )
        rows = cur.fetchall()

    baris = [(r["attrs"] or {}, r["g"]) for r in rows if r["g"] is not None]
    if not baris:
        raise HTTPException(404, "Layer tidak memiliki data geometri yang bisa diekspor")

    nama_asli = []
    terlihat = set()
    for attrs, _ in baris:
        for k in attrs:
            if k not in terlihat and not str(k).startswith("_"):  # awalan "_" = atribut teknis internal
                terlihat.add(k)
                nama_asli.append(k)
    peta_kolom = _shp_nama_kolom_aman(nama_asli)

    records = []
    for attrs, wkb_bytes in baris:
        geom = shapely.force_2d(shapely.wkb.loads(bytes(wkb_bytes)))
        rec = {peta_kolom[k]: ("" if v is None else str(v)) for k, v in attrs.items() if k in peta_kolom}
        rec["geometry"] = geom
        records.append(rec)
    gdf = gpd.GeoDataFrame(records, crs="EPSG:4326")

    nama_dasar = re.sub(r"[^A-Za-z0-9_]+", "_", f"{layer} {kabupaten}").strip("_")[:60] or "layer"
    with TemporaryDirectory() as tmp:
        shp_path = Path(tmp) / f"{nama_dasar}.shp"
        gdf.to_file(shp_path, driver="ESRI Shapefile", engine="pyogrio", encoding="utf-8")
        kamus = "\n".join(f"{v} = {k}" for k, v in peta_kolom.items())
        (Path(tmp) / "KAMUS_KOLOM.txt").write_text(
            f"Layer: {meta['label'] or layer}\nProvinsi/kabupaten: {provinsi} / {kabupaten or '(nasional)'}\n"
            f"Jumlah fitur diekspor: {len(records)} dari {len(rows)}\n\n"
            "Nama kolom SHP dibatasi format DBF (maks 10 karakter) -- pemetaan ke nama atribut "
            f"aslinya:\n\n{kamus}\n", encoding="utf-8")

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in Path(tmp).iterdir():
                zf.write(f, arcname=f.name)
        zip_buffer.seek(0)
    fname = f"{nama_dasar}_{datetime.now():%Y%m%d%H%M%S}.zip"
    return StreamingResponse(
        zip_buffer, media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# Sumber referensi Darat/Laut (angkutan_perintis, bps_kinerja_pelabuhan) TIDAK
# punya koordinat sama sekali (lihat schema_angkutan_perintis.sql/
# schema_bps_kinerja_pelabuhan.sql) -- panel "Jelajahi Usulan Inpres" moda
# Darat/Laut/Udara mengisi kekosongan itu dengan mencocokkan namanya (best-
# effort, ILIKE, semangatnya sama dengan _kantor_sar_kota di bawah) ke titik
# SHP RBI yang sudah ada di map_layers (layer BANDARA / KONEKTIVITAS SIMPUL
# TRANSPORTASI > pelabuhan). Hanya layer yang benar-benar punya atribut nama
# terpakai -- "Pelabuhan Laut"/PELABUHAN_PT dilewati krn attrs-nya kosong
# (sumber SHP itu sendiri tidak punya kolom atribut, bukan bug di sini).
_CARI_TITIK_SOURCES = {
    "bandara": [("BANDARA", "", "Bandara")],
    "pelabuhan": [("KONEKTIVITAS SIMPUL TRANSPORTASI", "pelabuhan", "Pelabuhan Nasional")],
}
_CARI_TITIK_PREFIX_RE = re.compile(r"^(pelabuhan|bandara)\s+", re.IGNORECASE)


@app.get("/api/maps/cari-titik")
def maps_cari_titik(jenis: str, nama: str):
    sources = _CARI_TITIK_SOURCES.get(jenis)
    if not sources:
        raise HTTPException(400, "jenis harus 'bandara' atau 'pelabuhan'")
    inti = _CARI_TITIK_PREFIX_RE.sub("", nama.strip())
    if not inti:
        return {"ditemukan": False}
    with db_cursor() as cur:
        for provinsi, kabupaten, layer in sources:
            cur.execute(
                "SELECT attrs->>'Name' AS nama_titik, ST_Y(ST_PointOnSurface(geom)) AS lat, "
                "ST_X(ST_PointOnSurface(geom)) AS lon FROM map_layers "
                "WHERE provinsi=%s AND kabupaten=%s AND layer=%s AND attrs->>'Name' ILIKE %s "
                "ORDER BY length(attrs->>'Name') ASC LIMIT 1",
                (provinsi, kabupaten, layer, f"%{inti}%"),
            )
            row = cur.fetchone()
            if row:
                return {
                    "ditemukan": True, "nama_titik": row["nama_titik"],
                    "lat": row["lat"], "lon": row["lon"],
                    "provinsi": provinsi, "kabupaten": kabupaten, "layer": layer,
                    "sumber": f"{provinsi}/{layer}",
                }
    return {"ditemukan": False}


def _bandara_kemenhub_payload(cur, bandara_id: int) -> dict | None:
    cur.execute("SELECT * FROM bandara_kemenhub WHERE bandara_id = %s", (bandara_id,))
    bandara = cur.fetchone()
    if not bandara:
        return None
    cur.execute(
        "SELECT tipe, tujuan, maskapai, pesawat, frekuensi FROM bandara_kemenhub_rute "
        "WHERE bandara_id = %s ORDER BY tipe, tujuan", (bandara_id,),
    )
    rute = cur.fetchall()
    cur.execute(
        "SELECT nama_terdekat, jarak_km, bandara_terdekat_id FROM bandara_kemenhub_terdekat "
        "WHERE bandara_id = %s ORDER BY jarak_km", (bandara_id,),
    )
    terdekat = cur.fetchall()
    cur.execute(
        "SELECT kategori, jenis_fasilitas, nama_item, atribut FROM bandara_kemenhub_fasilitas "
        "WHERE bandara_id = %s ORDER BY kategori, jenis_fasilitas", (bandara_id,),
    )
    fasilitas = cur.fetchall()
    return {
        "bandara": jsonable_encoder(dict(bandara)),
        "rute": [dict(r) for r in rute],
        "terdekat": [dict(r) for r in terdekat],
        "fasilitas": [jsonable_encoder(dict(r)) for r in fasilitas],
    }


@app.get("/api/bandara-kemenhub/{bandara_id}")
def bandara_kemenhub_detail(bandara_id: int):
    """Data pengayaan (rute/fasilitas/bandara terdekat/galeri) dari hasil
    scrape hubud.kemenhub.go.id -- dipakai panel detail Udara di "Jelajahi
    Usulan Inpres" saat baris bps_data_bandara yang diklik sudah punya
    bandara_kemenhub_id (hasil name-match, lihat
    scripts/match_bps_data_bandara_kemenhub.py). TIDAK terkait
    usulan_inpres/IJD."""
    with db_cursor() as cur:
        payload = _bandara_kemenhub_payload(cur, bandara_id)
    if not payload:
        raise HTTPException(404, "Bandara tidak ditemukan")
    return payload


@app.get("/api/maps/bandara-kemenhub-by-nama")
def bandara_kemenhub_by_nama(nama: str):
    """Padanan attachBandaraKemenhubJoin di identify popup layer overlay
    "BANDARA" (SHP RBI, map_layers, attrs.Name) -- name-match best-effort
    (ILIKE) ke bandara_kemenhub, BUKAN join berbasis kode spt
    kecamatan_join_data. Sumber peta ini beda tanggal/vintage dari
    bandara_kemenhub (live scrape) jadi penamaan bisa sedikit beda
    (mis. "Soekarno Hatta" vs "Soekarno-Hatta") -- best-match terpendek
    yg cocok, pola sama dgn maps_cari_titik."""
    inti = _CARI_TITIK_PREFIX_RE.sub("", nama.strip())
    if not inti:
        raise HTTPException(404, "Tidak ditemukan padanan di bandara_kemenhub")
    with db_cursor() as cur:
        cur.execute(
            "SELECT bandara_id FROM bandara_kemenhub WHERE nama_bandara ILIKE %s "
            "ORDER BY length(nama_bandara) ASC LIMIT 1",
            (f"%{inti}%",),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Tidak ditemukan padanan di bandara_kemenhub")
        payload = _bandara_kemenhub_payload(cur, row["bandara_id"])
    return payload


@app.get("/api/bandara-kemenhub/{bandara_id}/lalu-lintas")
def bandara_kemenhub_lalu_lintas(bandara_id: int):
    """Statistik lalu lintas udara BULANAN per bandara (pesawat/penumpang/
    kargo/bagasi/pos, datang & berangkat, domestik/internasional) dari
    lalu_lintas_udara_bandara (scripts/scrape_lalu_lintas_udara_bandara.py)
    -- jauh lebih detail dari lalu_lintas_tahun/_pesawat/_penumpang/_kargo_kg
    di bandara_kemenhub sendiri (cuma snapshot 1 tahun terakhir dari tab
    Data Umum). Di-join via IATA (kolom kode_bandara di sumbernya = kode
    IATA persis, diverifikasi 20 Agu 2026), BUKAN bandara_id -- bandara
    tanpa IATA (banyak landasan perintis kecil) tidak akan punya data di
    sini sama sekali. TIDAK terkait usulan_inpres/IJD."""
    with db_cursor() as cur:
        cur.execute("SELECT nama_bandara, iata FROM bandara_kemenhub WHERE bandara_id = %s", (bandara_id,))
        bandara = cur.fetchone()
        if not bandara:
            raise HTTPException(404, "Bandara tidak ditemukan")
        if not bandara["iata"] or bandara["iata"] == "-":
            return {"nama_bandara": bandara["nama_bandara"], "iata": None, "rows": []}
        cur.execute(
            "SELECT periode, kategori, pesawat_datang, pesawat_berangkat, "
            "penumpang_datang, penumpang_berangkat, penumpang_transit_datang, penumpang_transit_berangkat, "
            "kargo_kg_datang, kargo_kg_berangkat, bagasi_kg_datang, bagasi_kg_berangkat, "
            "pos_kg_datang, pos_kg_berangkat, scraped_at "
            "FROM lalu_lintas_udara_bandara WHERE kode_bandara = %s ORDER BY periode, kategori",
            (bandara["iata"],),
        )
        rows = cur.fetchall()
    return {
        "nama_bandara": bandara["nama_bandara"],
        "iata": bandara["iata"],
        "bulan_berjalan": datetime.now().strftime("%Y-%m"),
        "scraped_at": jsonable_encoder(max((r["scraped_at"] for r in rows), default=None)),
        "rows": [jsonable_encoder(dict(r)) for r in rows],
    }


def _tambah_bulan(d, n):
    m = d.month - 1 + n
    return d.replace(year=d.year + m // 12, month=m % 12 + 1, day=1)


@app.post("/api/bandara-kemenhub/{bandara_id}/lalu-lintas/scrape")
def bandara_kemenhub_lalu_lintas_scrape(bandara_id: int, request: Request):
    """Tombol "Perbarui dari Hubud" di dialog Lalu Lintas Udara Bulanan:
    scrape ulang SATU bandara dari hubud.kemenhub.go.id dan UPSERT ke
    lalu_lintas_udara_bandara (logika scraper di
    scripts/scrape_lalu_lintas_udara_bandara.py, bukan diduplikasi).

    Rentang bulan: mulai dari bulan tersimpan paling awal yang di-scrape
    sebelum bulan itu "matang" (scraped_at < awal bulan ke-2 sesudahnya --
    angka Hubud masih bertambah selama bulan berjalan, contoh: Agu 2026 CGK
    diambil 20 Agu, tercatat 7.182 pesawat datang padahal final 8.982),
    atau bulan sesudah periode terakhir; sampai bulan berjalan. Bandara
    belum pernah di-scrape: Jan tahun ini. Admin saja (menulis ke DB)."""
    _require_admin(request)
    with db_cursor() as cur:
        cur.execute("SELECT nama_bandara, iata FROM bandara_kemenhub WHERE bandara_id = %s", (bandara_id,))
        bandara = cur.fetchone()
        if not bandara:
            raise HTTPException(404, "Bandara tidak ditemukan")
        iata = bandara["iata"]
        if not iata or iata == "-":
            raise HTTPException(400, "Bandara ini tidak punya kode IATA, sumber Hubud dikunci per IATA")
        cur.execute(
            "SELECT periode, MIN(scraped_at) AS scraped_at, MAX(nama_bandara) AS nama "
            "FROM lalu_lintas_udara_bandara WHERE kode_bandara = %s GROUP BY periode ORDER BY periode",
            (iata,),
        )
        tersimpan = cur.fetchall()

    akhir = datetime.now().date().replace(day=1)
    belum_matang = [
        r["periode"] for r in tersimpan
        if r["scraped_at"].date() < _tambah_bulan(r["periode"], 2)
    ]
    if belum_matang:
        mulai = belum_matang[0]
    elif tersimpan:
        mulai = _tambah_bulan(tersimpan[-1]["periode"], 1)
    else:
        mulai = akhir.replace(month=1)
    periode_list = []
    p = min(mulai, akhir)
    while p <= akhir:
        periode_list.append(p.strftime("%Y-%m"))
        p = _tambah_bulan(p, 1)

    nama = (tersimpan[0]["nama"] if tersimpan else None) or bandara["nama_bandara"]
    jumlah, gagal = lalu_lintas_udara_scraper.scrape_bandara(iata, nama, periode_list)
    return {"iata": iata, "periode": periode_list, "tersimpan": jumlah, "gagal": gagal}


def _fetch_usulan_geometry(usulan_id: int) -> dict:
    with db_cursor() as cur:
        cur.execute(
            "SELECT kml_original_url, geom_geojson FROM usulan_inpres WHERE id = %s",
            (usulan_id,),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Usulan tidak ditemukan")

        if row["geom_geojson"]:
            return json.loads(row["geom_geojson"])

        if not row["kml_original_url"]:
            raise HTTPException(404, "Usulan ini tidak memiliki data geometri (KML)")

        try:
            resp = requests.get(row["kml_original_url"], timeout=15)
            resp.raise_for_status()
        except requests.RequestException as e:
            raise HTTPException(502, f"Gagal mengambil KML dari SITIA Bina Marga: {e}")

        geojson = _parse_usulan_geometry(resp.content)
        if not geojson:
            raise HTTPException(404, "KML tidak berisi geometri jalur yang dapat dibaca")

        cur.execute(
            "UPDATE usulan_inpres SET geom_geojson = %s, geom_fetched_at = NOW() WHERE id = %s",
            (json.dumps(geojson), usulan_id),
        )

    return geojson


# Riwayat pengusulan ruas yang sama di tahun-tahun sebelumnya (24 Sep 2026),
# dari usulan_inpres_riwayat (scripts/import_usulan_riwayat.py, ekspor SITIA
# 2023-2026) -- TABEL TERPISAH dari usulan_inpres supaya query 2026 yang ada
# (ranking, skor, export) tidak tercampur data tahun lama.
#
# Kunci ruas lintas tahun (30 Sep 2026): Kode Ruas SITIA BERGANTI FORMAT tiap
# tahun (mis. Prambanan-Gayamharjo: 26PUVL8 di 2023-24, 26D2D2R di 2025,
# 34-00-101 di 2026) -- cocok kode saja cuma menemukan riwayat utk 518/3.072
# usulan 2026. Kini: kode ruas SAMA **atau** kode_kabupaten sama + nama ruas
# sama setelah dinormalisasi (huruf+angka saja) -> 1.216 usulan. Dasar
# cocoknya dikembalikan per baris. Nama yg ditulis beda isi (mis. "SP WAIKOMO
# - BELOBATANG - WULANDONI" vs "Waikomo - Wulandoni") tetap tidak tertangkap.
def _ruas_nama_kunci_sql(col: str) -> str:
    return f"regexp_replace(upper(coalesce({col}, '')), '[^A-Z0-9]', '', 'g')"


def _ruas_nama_kunci(nama) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(nama or "").upper())


# Infrastruktur di sekitar rute usulan (panel detail, blok "Infrastruktur di Sekitar Ruas"):
# (label, bucket map_layers, layer). Semua bucket nasional flat (kabupaten = ''), lihat
# scripts/import_infrastruktur_2026.py & import_pelabuhan_ripn.py. Informasi saja, bukan skor.
USULAN_INFRA_SEKITAR = [
    ("Pelabuhan umum (RIPN)", "PELABUHAN RIPN", "Pelabuhan Umum (RIPN)"),
    ("Pelabuhan perikanan", "LOGISTIK & EKONOMI", "Pelabuhan Perikanan"),
    ("Pasar", "LOGISTIK & EKONOMI", "Pasar"),
    ("Terminal BBM", "LOGISTIK & EKONOMI", "Terminal BBM"),
    ("Bendungan eksisting", "SUMBER DAYA AIR", "Bendungan Eksisting"),
    ("Bendungan rencana", "SUMBER DAYA AIR", "Bendungan Rencana"),
    ("Daerah irigasi rawa (fungsional)", "SUMBER DAYA AIR", "Daerah Irigasi Rawa - Fungsional"),
    ("Daerah irigasi tambak (fungsional)", "SUMBER DAYA AIR", "Daerah Irigasi Tambak - Fungsional"),
    ("Gardu induk listrik", "ENERGI & KELISTRIKAN", "Gardu Induk"),
    ("Pembangkit listrik", "ENERGI & KELISTRIKAN", "Pembangkit Listrik (ESDM)"),
    ("SPAM (air minum)", "PERMUKIMAN & LAYANAN DASAR", "SPAM (Air Minum)"),
    ("Rencana umum jalan nasional non-tol", "JALAN NASIONAL", "Rencana Umum Jalan Nasional Non-Tol (SK 367/2023)"),
]


@app.get("/api/usulan-inpres/{usulan_id}/layer-kecamatan")
def usulan_inpres_layer_kecamatan(usulan_id: int):
    """Layer BATAS KECAMATAN (provinsi bucket, kabupaten = provinsi asli, layer =
    kab/kota) untuk kab/kota usulan + kab/kota lain yang dilalui rutenya
    (usulan_kecamatan_dilalui). Frontend menyalakannya otomatis saat rute usulan
    digambar supaya sorotan kecamatan dilintasi (updateKecamatanLintasan) tampil."""
    with db_cursor() as cur:
        cur.execute(
            """
            WITH kab AS (
              SELECT provinsi AS prov, kabupaten_kota AS kab FROM usulan_inpres WHERE id = %s
              UNION
              SELECT DISTINCT r.nama_provinsi, r.jenis_kabupaten || ' ' || r.nama_kabupaten_kota
              FROM usulan_kecamatan_dilalui d
              JOIN ref_wilayah r ON r.kode_kecamatan = d.kode_kecamatan
              WHERE d.usulan_id = %s
            )
            SELECT DISTINCT m.provinsi, m.kabupaten, m.layer
            FROM kab k
            JOIN map_layer_meta m ON m.provinsi = %s
             AND lower(m.kabupaten) = lower(k.prov) AND lower(m.layer) = lower(k.kab)
            """,
            (usulan_id, usulan_id, BATAS_KEC_DIRNAME),
        )
        return {"layers": cur.fetchall()}


@app.get("/api/usulan-inpres/{usulan_id}/infrastruktur-sekitar")
def usulan_inpres_infrastruktur_sekitar(usulan_id: int, radius_km: float = 15):
    radius_km = max(1.0, min(radius_km, 50.0))
    with db_cursor() as cur:
        cur.execute("SELECT geom_geojson FROM usulan_inpres WHERE id = %s", (usulan_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Usulan tidak ditemukan")
        if not row["geom_geojson"]:
            return {"tersedia": False, "radius_km": radius_km, "items": [],
                    "catatan": "Usulan ini belum punya geometri rute (KML SITIA belum diambil)."}
        nilai = ", ".join(["(%s, %s, %s, %s)"] * len(USULAN_INFRA_SEKITAR))
        params = [v for i, (lbl, b, lay) in enumerate(USULAN_INFRA_SEKITAR) for v in (i, lbl, b, lay)]
        # Terdekat: 5 kandidat KNN planar (<->, pakai indeks) lalu jarak geodesik terkecil.
        # Jumlah: prefilter bbox (&& ST_Expand, derajat dilebihkan) lalu ST_DWithin geodesik.
        cur.execute(f"""
            WITH t AS (SELECT ST_Simplify(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326), 0.0002) AS g)
            SELECT x.label, x.bucket, x.layer, n.nama, n.jarak_m, c.jumlah
            FROM (VALUES {nilai}) AS x(urut, label, bucket, layer)
            CROSS JOIN t
            LEFT JOIN LATERAL (
                SELECT k.nama, k.jarak_m FROM (
                    SELECT COALESCE(m.attrs->>'Nama', m.attrs->>'Nama Pelabuhan', m.attrs->>'Nama ruas') AS nama,
                           ST_Distance(m.geom::geography, t.g::geography) AS jarak_m
                    FROM map_layers m
                    WHERE m.provinsi = x.bucket AND m.kabupaten = '' AND m.layer = x.layer
                    ORDER BY m.geom <-> t.g LIMIT 5) k
                ORDER BY k.jarak_m LIMIT 1) n ON true
            LEFT JOIN LATERAL (
                SELECT COUNT(*) AS jumlah FROM map_layers m
                WHERE m.provinsi = x.bucket AND m.kabupaten = '' AND m.layer = x.layer
                  AND m.geom && ST_Expand(t.g, %s)
                  AND ST_DWithin(m.geom::geography, t.g::geography, %s)) c ON true
            ORDER BY x.urut""",
            [row["geom_geojson"], *params, radius_km / 100.0 + 0.05, radius_km * 1000])
        hasil = cur.fetchall()
    return {
        "tersedia": True, "radius_km": radius_km,
        "items": [{"label": r["label"], "bucket": r["bucket"], "layer": r["layer"], "terdekat": r["nama"],
                   "jarak_km": round(r["jarak_m"] / 1000, 1) if r["jarak_m"] is not None else None,
                   "jumlah_dalam_radius": r["jumlah"]} for r in hasil],
        "catatan": ("Jarak garis lurus dari rute usulan (bukan jarak tempuh). Sumber: SHP Infrastruktur 2026 & "
                    "daftar pelabuhan RIPN; informasi pendukung, tidak dipakai dalam skor."),
    }


@app.get("/api/usulan-inpres/{usulan_id}/riwayat-ruas")
def usulan_inpres_riwayat_ruas(usulan_id: int):
    with db_cursor() as cur:
        # to_jsonb: kode_kabupaten baru ada setelah scripts/build_ref_wilayah.py / import_usulan_inpres.py
        # (staging sempat belum punya kolom ini -> dulu 500); tanpa kolom -> cocok kode ruas saja.
        cur.execute("SELECT kode_ruas, nama_ruas, (to_jsonb(u) ->> 'kode_kabupaten')::int AS kode_kabupaten "
                    "FROM usulan_inpres u WHERE id = %s", (usulan_id,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Usulan tidak ditemukan")
        kode_ruas = row["kode_ruas"] or None
        nama_kunci = _ruas_nama_kunci(row["nama_ruas"])
        kode_kab = row["kode_kabupaten"]
        if not kode_ruas and not (nama_kunci and kode_kab):
            return {"kode_ruas": None, "riwayat": [], "ringkasan": None,
                    "catatan": "Usulan ini tidak memiliki kode ruas maupun nama ruas + kabupaten, riwayat tidak dapat dicari."}
        cur.execute("SELECT to_regclass('public.usulan_inpres_riwayat') AS t")
        if cur.fetchone()["t"] is None:
            return {"kode_ruas": kode_ruas, "riwayat": [], "ringkasan": None,
                    "catatan": "Tabel usulan_inpres_riwayat belum diimpor (scripts/import_usulan_riwayat.py)."}
        nama_sql = _ruas_nama_kunci_sql("nama_ruas")
        cur.execute(
            "SELECT tahun, id, kabupaten_kota, kode_ruas, nama_ruas, nama_kegiatan, jenis_penanganan, prioritas, "
            "alokasi_usulan_pemda, alokasi_usulan_kompetensi, seleksi_sistem, verifikasi_balai, "
            "verifikasi_kompetensi, verifikasi_pfid, nilai_dpp, diprogramkan, panjang_ruas_km, "
            "kondisi_baik_km, kondisi_sedang_km, kondisi_ringan_km, kondisi_berat_km, "
            "CASE WHEN kode_ruas = %(kode)s THEN 'kode ruas' ELSE 'nama ruas + kab/kota' END AS dasar_cocok "
            "FROM usulan_inpres_riwayat "
            f"WHERE (kode_ruas = %(kode)s OR (kode_kabupaten = %(kab)s AND %(nama)s <> '' AND {nama_sql} = %(nama)s)) "
            "AND NOT (tahun = 2026 AND id = %(id)s) "
            "ORDER BY tahun DESC, id",
            {"kode": kode_ruas, "kab": kode_kab, "nama": nama_kunci, "id": usulan_id},
        )
        riwayat = cur.fetchall()
    for r in riwayat:
        k = _kemantapan_baris(r)
        r["pct_mantap"] = k[0] if k else None
    tahun_lama = sorted({r["tahun"] for r in riwayat if r["tahun"] < 2026})
    return jsonable_encoder({
        "kode_ruas": kode_ruas,
        "riwayat": riwayat,
        "ringkasan": {
            "tahun_diusulkan_sebelumnya": tahun_lama,
            "pernah_ber_dpp": any(r["nilai_dpp"] for r in riwayat if r["tahun"] < 2026),
            "pernah_diterima_kompetensi": any(r["verifikasi_kompetensi"] == "TERIMA" for r in riwayat if r["tahun"] < 2026),
            "tahun_lolos_kompetensi": sorted({r["tahun"] for r in riwayat
                                               if r["tahun"] < 2026 and (r["alokasi_usulan_kompetensi"] or 0) > 0}),
        },
        "catatan": "Ruas dicocokkan lewat kode ruas yang sama, atau nama ruas yang sama di kab/kota yang sama "
                   "(Kode Ruas SITIA berganti format tiap tahun). Satu ruas dapat memiliki beberapa usulan per "
                   "tahun (mis. per segmen/penanganan). Nilai DPP kosong belum tentu berarti tidak didanai.",
    })


# Tren biaya konstruksi jalan per provinsi 2023-2026 (30 Sep 2026, dari slide
# Bappenas "Tren biaya pembangunan jalan per provinsi"). Metode slide TIDAK bisa
# direproduksi dari ekspor SITIA yang sama (kombinasi terdekat masih meleset
# ~0,6 Rp M/km per titik) -- jadi metode dibuat eksplisit & bisa diatur user:
# nilai per usulan = alokasi / panjang_penanganan_pemda (Rp miliar/km), lalu
# diagregasi per (provinsi, tahun). Usulan dgn panjang/alokasi kosong atau <=0
# dilewati (2024: ~1/3 usulan tanpa panjang penanganan di sumber).
# sumber -> (kolom alokasi, kolom panjang penanganan TAHAP YANG SAMA). Sebelum
# 30 Sep 2026 Balai/Kompetensi keliru dibagi panjang Pemda (kolom panjangnya
# belum diimpor ke usulan_inpres_riwayat).
_BIAYA_SUMBER = {"pemda": ("alokasi_usulan_pemda", "panjang_penanganan_pemda"),
                 "balai": ("alokasi_usulan_balai", "panjang_penanganan_balai"),
                 "kompetensi": ("alokasi_usulan_kompetensi", "panjang_penanganan_kompetensi")}
_BIAYA_JENIS = {
    "jalan": "jenis_penanganan NOT ILIKE '%jembatan%'",  # execute() tanpa params -> '%' literal
    "semua": "TRUE",
    "peningkatan": "jenis_penanganan = 'Peningkatan Jalan'",
    "pembangunan": "jenis_penanganan = 'Pembangunan Jalan Baru'",
    "pelebaran": "jenis_penanganan = 'Pelebaran Jalan'",
    "perbaikan": "jenis_penanganan = 'Perbaikan Jalan'",
}
_BIAYA_TAHUN = (2023, 2024, 2025, 2026)
_BIAYA_N_TIPIS = 5
# sumber "program" (3 Okt 2026): kegiatan IJD yang DIPROGRAMKAN (DPP final) dari
# program_ijd_riwayat (scripts/import_program_ijd_riwayat.py) -- file yang sama
# dgn deck Bappenas "20261002 Preparation, Implementation and Validation of IJD".
# "rasio" = "Total per km" deck, "rata" = "Rata-rata per km" deck; keduanya
# tereproduksi persis (Preservasi nasional 4,2/6,0/5,2/6,0). Jenis: kategori
# Preservasi (sumber: PENINGKATAN) / Pembangunan; jembatan tak terpisah di sumber,
# baris tanpa panjang jalan otomatis terlewat (panjang_jalan_km > 0).
_BIAYA_JENIS_PROGRAM = {
    "jalan": "TRUE",
    "semua": "TRUE",
    "preservasi": "kategori = 'preservasi'",
    "pembangunan": "kategori = 'pembangunan'",
}


@app.get("/api/biaya-konstruksi/tren")
def biaya_konstruksi_tren(sumber: str = "pemda", jenis: str = "jalan", statistik: str = "median"):
    program = sumber == "program"
    jenis_map = _BIAYA_JENIS_PROGRAM if program else _BIAYA_JENIS
    if (not program and sumber not in _BIAYA_SUMBER) or jenis not in jenis_map \
            or statistik not in ("median", "rata", "rasio"):
        raise HTTPException(400, "Parameter sumber/jenis/statistik tidak dikenal untuk sumber ini.")
    if program:
        tabel, kol, pnj = "program_ijd_riwayat", "alokasi_rp", "panjang_jalan_km"
        where = f"{pnj} > 0 AND {kol} > 0 AND provinsi IS NOT NULL AND {jenis_map[jenis]}"
        importer = "scripts/import_program_ijd_riwayat.py"
    else:
        tabel, (kol, pnj) = "usulan_inpres_riwayat", _BIAYA_SUMBER[sumber]
        where = (f"{pnj} > 0 AND {kol} > 0 AND provinsi IS NOT NULL "
                 f"AND jenis_penanganan IS NOT NULL AND {jenis_map[jenis]}")
        importer = "scripts/import_usulan_riwayat.py"
    agg = {
        "median": f"percentile_cont(0.5) WITHIN GROUP (ORDER BY {kol} / {pnj})",
        "rata": f"AVG({kol} / {pnj})",
        "rasio": f"SUM({kol}) / SUM({pnj})",
    }[statistik]
    with db_cursor() as cur:
        cur.execute(f"SELECT to_regclass('public.{tabel}') AS t")
        if cur.fetchone()["t"] is None:
            raise HTTPException(503, f"Tabel {tabel} belum diimpor ({importer}).")
        cur.execute(
            f"SELECT UPPER(provinsi) AS provinsi, tahun, {agg} / 1e9 AS nilai, COUNT(*) AS n "
            f"FROM {tabel} WHERE {where} GROUP BY 1, 2"
        )
        per_prov = cur.fetchall()
        cur.execute(f"SELECT tahun, {agg} / 1e9 AS nilai, COUNT(*) AS n FROM {tabel} "
                    f"WHERE {where} GROUP BY 1")
        nasional = cur.fetchall()

    def _seri(rows):
        by = {r["tahun"]: r for r in rows}
        titik = []
        for t in _BIAYA_TAHUN:
            r = by.get(t)
            titik.append({"tahun": t, "nilai": round(float(r["nilai"]), 2) if r else None,
                          "n": int(r["n"]) if r else 0, "tipis": bool(r) and r["n"] < _BIAYA_N_TIPIS})
        ada = [p for p in titik if p["nilai"] is not None]
        # Perubahan total: titik pertama -> terakhir yg ada (bukan harus 2023 -> 2026)
        total = (round((ada[-1]["nilai"] / ada[0]["nilai"] - 1) * 100, 1)
                 if len(ada) >= 2 and ada[0]["nilai"] else None)
        return {"titik": titik, "perubahan_total_pct": total,
                "dari_tahun": ada[0]["tahun"] if len(ada) >= 2 else None,
                "ke_tahun": ada[-1]["tahun"] if len(ada) >= 2 else None}

    grup = {}
    for r in per_prov:
        grup.setdefault(r["provinsi"], []).append(r)
    provinsi = [{"provinsi": p, **_seri(rows)} for p, rows in grup.items()]
    provinsi.sort(key=lambda x: (x["perubahan_total_pct"] is None, -(x["perubahan_total_pct"] or 0)))
    if program:
        return {
            "sumber": sumber, "jenis": jenis, "statistik": statistik, "satuan": "Rp miliar/km",
            "unit": "kegiatan", "ambang_n_tipis": _BIAYA_N_TIPIS, "nasional": _seri(nasional),
            "provinsi": provinsi,
            "catatan": ("Program IJD yang diprogramkan (DPP final) 2023–2026, Riwayat IJD Revisi R1 "
                        "(2.083 kegiatan, sumber yang sama dengan deck Bappenas Okt 2026). Nilai per kegiatan = "
                        "alokasi ÷ panjang jalan; kegiatan tanpa panjang jalan (jembatan murni) dilewati. "
                        "Preservasi = Jenis Kegiatan PENINGKATAN di sumber. Provinsi apa adanya dari sumber "
                        "(Papua/Papua Barat 2023–2024 masih label sebelum pemekaran). Nominal, tidak "
                        "disesuaikan inflasi. Tanda * = n<5 (indikatif)."),
        }
    return {
        "sumber": sumber, "jenis": jenis, "statistik": statistik, "satuan": "Rp miliar/km",
        "unit": "usulan", "ambang_n_tipis": _BIAYA_N_TIPIS, "nasional": _seri(nasional), "provinsi": provinsi,
        "catatan": ("Nilai per usulan = alokasi usulan ÷ panjang penanganan pada tahap yang sama (Pemda, "
                    "Balai, atau Kompetensi), SITIA 2023–2026 (usulan_inpres_riwayat). Usulan tanpa "
                    "panjang/alokasi dilewati. Nilai usulan, bukan realisasi "
                    "kontrak. Tanda * = n<5 (indikatif). Angka slide Bappenas berasal dari program "
                    "IJD final, bukan usulan -- pilih sumber \"Program IJD\" untuk mereproduksinya."),
    }


# Acuan biaya per provinsi utk menilai usulan baru ("Kerangka Berpikir Jalan",
# docs/30092026/, hal. "Biaya per provinsi untuk menilai usulan IJD baru"):
# acuan = rata-rata tertimbang basis Kompetensi 2025-2026 (Σ alokasi ÷ Σ panjang,
# penanganan jalan), dipakai hanya bila n>=5 -- selain itu acuan nasional.
# Usulan = alokasi Pemda ÷ panjang penanganan Pemda (angka yg diajukan daerah).
# >115% acuan -> "Mahal" (reviu RAB), <85% -> "Murah" (cek kelengkapan cakupan).
# eskalasi_pct: opsional, mis. utk menilai usulan 2027 (kerangka menyebut ~9%/th).
_ACUAN_TAHUN = (2025, 2026)
_ACUAN_BATAS = (0.85, 1.15)


def _biaya_acuan(eskalasi_pct: float = 0.0) -> dict:
    kondisi = ("alokasi_usulan_kompetensi > 0 AND panjang_penanganan_kompetensi > 0 "
               "AND jenis_penanganan NOT ILIKE '%%jembatan%%' AND provinsi IS NOT NULL")
    faktor = 1 + (eskalasi_pct or 0) / 100
    with db_cursor() as cur:
        cur.execute("SELECT to_regclass('public.usulan_inpres_riwayat') AS t")
        if cur.fetchone()["t"] is None:
            raise HTTPException(503, "Tabel usulan_inpres_riwayat belum diimpor (scripts/import_usulan_riwayat.py).")
        cur.execute(
            "SELECT UPPER(provinsi) AS provinsi, SUM(alokasi_usulan_kompetensi) / SUM(panjang_penanganan_kompetensi) / 1e9 AS v, "
            f"COUNT(*) AS n FROM usulan_inpres_riwayat WHERE tahun = ANY(%s) AND {kondisi} GROUP BY 1",
            (list(_ACUAN_TAHUN),),
        )
        per_prov = {r["provinsi"]: r for r in cur.fetchall()}
        cur.execute(
            "SELECT SUM(alokasi_usulan_kompetensi) / SUM(panjang_penanganan_kompetensi) / 1e9 AS v, COUNT(*) AS n "
            f"FROM usulan_inpres_riwayat WHERE tahun = ANY(%s) AND {kondisi}", (list(_ACUAN_TAHUN),),
        )
        nas = cur.fetchone()
        # Laju kenaikan tahunan (CAGR) Peningkatan Jalan 2023->2026, basis sama -- info eskalasi
        cur.execute(
            "SELECT tahun, SUM(alokasi_usulan_kompetensi) / SUM(panjang_penanganan_kompetensi) / 1e9 AS v "
            f"FROM usulan_inpres_riwayat WHERE tahun IN (2023, 2026) AND {kondisi} "
            "AND jenis_penanganan = 'Peningkatan Jalan' GROUP BY 1"
        )
        cagr_src = {r["tahun"]: float(r["v"]) for r in cur.fetchall()}
    nasional = float(nas["v"]) * faktor
    acuan = {}
    for p, r in per_prov.items():
        cukup = r["n"] >= _BIAYA_N_TIPIS
        acuan[p] = {"provinsi": p, "acuan": round((float(r["v"]) * faktor) if cukup else nasional, 2),
                    "acuan_provinsi_mentah": round(float(r["v"]) * faktor, 2), "n": int(r["n"]),
                    "dasar": "provinsi" if cukup else "nasional (n<5)"}
        a = acuan[p]["acuan"] / nasional
        acuan[p]["kelas_vs_nasional"] = "Mahal" if a >= _ACUAN_BATAS[1] else "Murah" if a <= _ACUAN_BATAS[0] else "Wajar"
    cagr = (round(((cagr_src[2026] / cagr_src[2023]) ** (1 / 3) - 1) * 100, 1)
            if cagr_src.get(2023) and cagr_src.get(2026) else None)
    return {"acuan": acuan, "nasional": round(nasional, 2), "n_nasional": int(nas["n"]),
            "cagr_peningkatan_pct": cagr, "eskalasi_pct": eskalasi_pct or 0}


def _nilai_biaya_usulan(biaya, acuan_prov: Optional[dict], nasional: float) -> dict:
    acuan = acuan_prov["acuan"] if acuan_prov else nasional
    rasio = biaya / acuan if acuan else None
    if rasio is None:
        kat, tindak = None, None
    elif rasio > _ACUAN_BATAS[1]:
        kat, tindak = "Mahal", "reviu RAB"
    elif rasio < _ACUAN_BATAS[0]:
        kat, tindak = "Murah", "cek kelengkapan cakupan pekerjaan"
    else:
        kat, tindak = "Wajar", None
    return {"biaya_per_km": round(biaya, 2), "acuan": round(acuan, 2),
            "dasar_acuan": acuan_prov["dasar"] if acuan_prov else "nasional (provinsi tanpa data)",
            "rasio_pct": round(rasio * 100) if rasio is not None else None, "kategori": kat, "tindak_lanjut": tindak}


_ACUAN_CATATAN = ("Acuan = rata-rata tertimbang (Σ alokasi ÷ Σ panjang) usulan basis Kompetensi 2025–2026, "
                  "penanganan jalan tanpa jembatan, per provinsi bila n≥5 (selain itu acuan nasional). "
                  "Biaya usulan = alokasi Pemda ÷ panjang penanganan Pemda. >115% acuan = Mahal (reviu RAB), "
                  "<85% = Murah (cek kelengkapan cakupan). Sumber: Kerangka Berpikir Jalan (Bappenas, 30 Sep 2026). "
                  "Acuan tidak membedakan jenis penanganan, jadi perbaikan ringan cenderung tampil Murah.")


@app.get("/api/biaya-konstruksi/acuan")
def biaya_konstruksi_acuan(eskalasi_pct: float = 0.0, kategori: str = "luar-wajar"):
    """Acuan per provinsi + penilaian seluruh usulan 2026 (penanganan jalan).
    kategori: 'luar-wajar' (Mahal+Murah, default), 'Mahal', 'Murah', 'Wajar', 'semua'."""
    ac = _biaya_acuan(eskalasi_pct)
    with db_cursor() as cur:
        cur.execute(
            "SELECT id, provinsi, kabupaten_kota, nama_ruas, jenis_penanganan, panjang_penanganan_pemda, "
            "alokasi_usulan_pemda, alokasi_usulan_pemda / panjang_penanganan_pemda / 1e9 AS biaya "
            "FROM usulan_inpres_riwayat WHERE tahun = 2026 AND jenis_penanganan NOT ILIKE '%%jembatan%%' "
            "AND alokasi_usulan_pemda > 0 AND panjang_penanganan_pemda > 0"
        )
        usulan = cur.fetchall()
    hasil, hitung = [], {"Mahal": 0, "Wajar": 0, "Murah": 0}
    for u in usulan:
        n = _nilai_biaya_usulan(float(u["biaya"]), ac["acuan"].get((u["provinsi"] or "").upper()), ac["nasional"])
        hitung[n["kategori"]] += 1
        if kategori == "semua" or n["kategori"] == kategori or (kategori == "luar-wajar" and n["kategori"] != "Wajar"):
            hasil.append({"id": u["id"], "provinsi": u["provinsi"], "kabupaten_kota": u["kabupaten_kota"],
                          "nama_ruas": u["nama_ruas"], "jenis_penanganan": u["jenis_penanganan"],
                          "panjang_km": float(u["panjang_penanganan_pemda"]),
                          "alokasi_m": round(float(u["alokasi_usulan_pemda"]) / 1e9, 2), **n})
    hasil.sort(key=lambda x: -abs((x["rasio_pct"] or 100) - 100))
    return {"acuan_provinsi": sorted(ac["acuan"].values(), key=lambda x: -x["acuan"]),
            "nasional": ac["nasional"], "n_nasional": ac["n_nasional"],
            "cagr_peningkatan_pct": ac["cagr_peningkatan_pct"], "eskalasi_pct": ac["eskalasi_pct"],
            "jumlah_per_kategori": hitung, "usulan": hasil, "catatan": _ACUAN_CATATAN}


@app.get("/api/usulan-inpres/{usulan_id}/biaya-acuan")
def usulan_inpres_biaya_acuan(usulan_id: int):
    with db_cursor() as cur:
        cur.execute("SELECT provinsi, jenis_penanganan, panjang_penanganan_pemda, alokasi_usulan_pemda "
                    "FROM usulan_inpres WHERE id = %s", (usulan_id,))
        u = cur.fetchone()
    if u is None:
        raise HTTPException(404, "Usulan tidak ditemukan")
    jenis = u["jenis_penanganan"] or ""
    pnj, alok = u["panjang_penanganan_pemda"], u["alokasi_usulan_pemda"]
    if "jembatan" in jenis.lower():
        return {"tersedia": False, "alasan": "Penanganan jembatan tidak dinilai dengan acuan Rp/km jalan."}
    if not pnj or not alok or float(pnj) <= 0 or float(alok) <= 0:
        return {"tersedia": False, "alasan": "Alokasi atau panjang penanganan (Pemda) kosong."}
    ac = _biaya_acuan()
    prov = ac["acuan"].get((u["provinsi"] or "").upper())
    return {"tersedia": True, "provinsi": u["provinsi"], "jenis_penanganan": jenis,
            **_nilai_biaya_usulan(float(alok) / float(pnj) / 1e9, prov, ac["nasional"]),
            "cagr_peningkatan_pct": ac["cagr_peningkatan_pct"], "catatan": _ACUAN_CATATAN}


# Frekuensi ruas lolos Alokasi Kompetensi 2023-2026 ("Kerangka Berpikir Jalan",
# hal. 7 & 11). "Entitas ruas" = gabungan baris lintas tahun yg berbagi (kode_kabupaten
# + nama ruas ternormalisasi) ATAU (kode_kabupaten + kode ruas) -- union-find, krn
# Kode Ruas berganti format tiap tahun sementara nama kadang ditulis ulang.
# "Lolos" = Alokasi Usulan (Kompetensi) > 0 pada tahun itu. Hasil 30 Sep 2026:
# 8.973 entitas (slide 9.032), 5.541 tak pernah lolos (slide 5.563), 15 lolos 4 th
# (slide 14 -- selisih Era-Bencue/Morowali Utara yg kode ruasnya berganti di 2026).
def _ruas_entitas(rows) -> list:
    """Kelompokkan baris usulan_inpres_riwayat (urut tahun, id) menjadi entitas
    ruas lintas tahun (union-find): kab/kota sama dan nama ruas sama setelah
    dinormalisasi, ATAU kab/kota sama dan kode ruas sama. Kode Ruas SITIA berganti
    format tiap tahun, jadi kode saja tidak cukup. Hasil: list of list baris."""
    induk = list(range(len(rows)))

    def akar(x):
        while induk[x] != x:
            induk[x] = induk[induk[x]]
            x = induk[x]
        return x

    kunci_ke_baris = {}
    for i, r in enumerate(rows):
        nk = _ruas_nama_kunci(r["nama_ruas"])
        kunci = []
        if r["kode_kabupaten"] and nk:
            kunci.append(("N", r["kode_kabupaten"], nk))
        if r["kode_kabupaten"] and r["kode_ruas"]:
            kunci.append(("K", r["kode_kabupaten"], r["kode_ruas"]))
        for k in kunci or [("ID", r["tahun"], r["id"])]:
            if k in kunci_ke_baris:
                induk[akar(i)] = akar(kunci_ke_baris[k])
            else:
                kunci_ke_baris[k] = i
    entitas = {}
    for i, r in enumerate(rows):
        entitas.setdefault(akar(i), []).append(r)
    return list(entitas.values())


def _cek_tabel_riwayat_usulan(cur):
    cur.execute("SELECT to_regclass('public.usulan_inpres_riwayat') AS t")
    if cur.fetchone()["t"] is None:
        raise HTTPException(503, "Tabel usulan_inpres_riwayat belum diimpor (scripts/import_usulan_riwayat.py).")


@app.get("/api/usulan-riwayat/lolos-kompetensi")
def usulan_riwayat_lolos_kompetensi():
    with db_cursor() as cur:
        _cek_tabel_riwayat_usulan(cur)
        cur.execute("SELECT tahun, id, kode_kabupaten, provinsi, kabupaten_kota, kode_ruas, nama_ruas, status_ruas, "
                    "alokasi_usulan_kompetensi FROM usulan_inpres_riwayat ORDER BY tahun, id")
        rows = cur.fetchall()
    entitas = _ruas_entitas(rows)

    lolos = lambda rs: sorted({r["tahun"] for r in rs if (r["alokasi_usulan_kompetensi"] or 0) > 0})
    distribusi = {n: 0 for n in range(5)}
    berulang = berulang_nol = 0
    selalu = []
    for rs in entitas:
        th_lolos = lolos(rs)
        distribusi[len(th_lolos)] += 1
        if len({r["tahun"] for r in rs}) >= 2:
            berulang += 1
            berulang_nol += not th_lolos
        if len(th_lolos) == 4:
            akhir = rs[-1]
            selalu.append({"provinsi": akhir["provinsi"], "kabupaten_kota": akhir["kabupaten_kota"],
                           "nama_ruas": akhir["nama_ruas"], "status_ruas": akhir["status_ruas"],
                           "kode_ruas_per_tahun": sorted({f"{r['tahun']}:{r['kode_ruas']}" for r in rs}),
                           "total_kompetensi_m": round(sum(float(r["alokasi_usulan_kompetensi"] or 0) for r in rs) / 1e9, 1)})
    selalu.sort(key=lambda x: -x["total_kompetensi_m"])

    per_kab = {}
    for r in rows:
        per_kab.setdefault(r["kode_kabupaten"], []).append(r)
    tak_pernah = sorted(
        ({"kabupaten_kota": rs[-1]["kabupaten_kota"], "provinsi": rs[-1]["provinsi"], "n_usulan": len(rs),
          "tahun_mengusul": sorted({r["tahun"] for r in rs})}
         for k, rs in per_kab.items() if k and not lolos(rs)),
        key=lambda x: (-len(x["tahun_mengusul"]), -x["n_usulan"]))
    return jsonable_encoder({
        "n_entitas": len(entitas), "distribusi_tahun_lolos": distribusi,
        "n_berulang": berulang, "n_berulang_tak_pernah_lolos": berulang_nol,
        "n_kab_mengusul": sum(1 for k in per_kab if k), "kab_tak_pernah_lolos": tak_pernah,
        "n_usulan_tanpa_kab": len(per_kab.get(None, [])),
        "ruas_selalu_lolos": selalu,
        "catatan": ("Entitas ruas = baris lintas tahun dengan kab/kota sama dan nama ruas sama (setelah "
                    "dinormalisasi) atau kode ruas sama. Lolos = Alokasi Usulan (Kompetensi) > 0. "
                    "Kab/kota tanpa kode BPS (baris SITIA tanpa provinsi/kab) tidak dihitung per kab."),
    })


# Histori Kemantapan Jalan (4 Okt 2026, deck "20261002 Preparation, Implementation
# and Validation of IJD" hal. 2, Tahap 3 Monev: "Peningkatan Kemantapan Jalan:
# Histori Kemantapan Jalan dari tahun 2023-2026"). Sumber kondisi = kolom Kondisi
# Ruas Jalan Baik/Sedang/Ringan/Berat (km) yg diisi Pemda saat mengusulkan di SITIA
# (usulan_inpres_riwayat) -- ekspor 2023 TIDAK memuat kolom ini, jadi histori
# efektif 2024-2026. % mantap = (baik + sedang) / panjang_ruas_km, dibatasi 100%
# (rumus & penyebut sama dgn parameter B `_ijd_score_kemantapan_v2`).
# Kondisi hanya teramati bila ruas DIUSULKAN LAGI: ruas yg sudah baik setelah
# ditangani biasanya tidak diusulkan ulang, jadi panel perubahan cenderung berisi
# ruas yg masih bermasalah (bias seleksi) -- dinyatakan di catatan respons.
_KEMANTAPAN_TAHUN = (2024, 2025, 2026)
_KEMANTAPAN_AMBANG_POIN = 5.0  # |Δ % mantap| < 5 poin dianggap "tetap"


def _kemantapan_baris(r):
    """(pct_mantap, panjang_ruas, km_mantap) satu baris, atau None bila kondisi
    tidak lengkap (baik/sedang NULL, keempat kolom nol, atau panjang ruas <= 0)."""
    pr = float(r["panjang_ruas_km"] or 0)
    if r["kondisi_baik_km"] is None or r["kondisi_sedang_km"] is None or pr <= 0:
        return None
    vals = [float(r[k] or 0) for k in ("kondisi_baik_km", "kondisi_sedang_km", "kondisi_ringan_km", "kondisi_berat_km")]
    if sum(vals) <= 0:
        return None
    km_mantap = min(vals[0] + vals[1], pr)
    return round(km_mantap / pr * 100, 1), pr, km_mantap


@app.get("/api/usulan-riwayat/kemantapan")
def usulan_riwayat_kemantapan():
    with db_cursor() as cur:
        _cek_tabel_riwayat_usulan(cur)
        cur.execute("SELECT tahun, id, kode_provinsi, kode_kabupaten, provinsi, kabupaten_kota, kode_ruas, nama_ruas, "
                    "nama_kegiatan, status_ruas, panjang_ruas_km, kondisi_baik_km, kondisi_sedang_km, "
                    "kondisi_ringan_km, kondisi_berat_km, nilai_dpp, diprogramkan "
                    "FROM usulan_inpres_riwayat ORDER BY tahun, id")
        rows = cur.fetchall()
        program = []
        cur.execute("SELECT to_regclass('public.program_ijd_riwayat') AS t")
        if cur.fetchone()["t"] is not None:
            cur.execute("SELECT tahun, kode_provinsi, kode_kabupaten, nama_kegiatan, usulan_inpres_id "
                        "FROM program_ijd_riwayat")
            program = cur.fetchall()

    # Tahun didanai per kunci nama (Program IJD DPP final), sama dgn _program_ijd_info
    prog_kab, prog_prov, prog_2026 = {}, {}, set()
    for p in program:
        if p["tahun"] == 2026 and p["usulan_inpres_id"]:
            prog_2026.add(p["usulan_inpres_id"])
        k = _program_ijd_kunci(p["nama_kegiatan"])
        if len(k) < 6:
            continue
        if p["kode_kabupaten"]:
            prog_kab.setdefault((p["kode_kabupaten"], k), set()).add(p["tahun"])
        else:
            prog_prov.setdefault((p["kode_provinsi"], k), set()).add(p["tahun"])

    def tahun_didanai(rs):
        th = set()
        for r in rs:
            if (r["nilai_dpp"] or 0) > 0 or r["diprogramkan"] == "YA":
                th.add(r["tahun"])
            if r["tahun"] == 2026 and r["id"] in prog_2026:
                th.add(2026)
            for k in {_program_ijd_kunci(r["nama_ruas"]), _program_ijd_kunci(r["nama_kegiatan"])} - {""}:
                th |= prog_kab.get((r["kode_kabupaten"], k), set())
                th |= prog_prov.get((r["kode_provinsi"], k), set())
        return sorted(th)

    nama_prov = {}
    agregat = {}  # (kode_provinsi | None, tahun) -> [n, Σpanjang, Σmantap]
    daftar = []
    for rs in _ruas_entitas(rows):
        obs = {}
        for r in rs:
            if r["tahun"] not in _KEMANTAPAN_TAHUN:
                continue
            k = _kemantapan_baris(r)
            # Beberapa usulan (segmen) satu ruas per tahun: ambil panjang ruas terbesar
            if k and (r["tahun"] not in obs or k[1] > obs[r["tahun"]][1]):
                obs[r["tahun"]] = k
        akhir = rs[-1]
        if akhir["kode_provinsi"]:
            nama_prov[akhir["kode_provinsi"]] = akhir["provinsi"]
        for th, (_pct, pr, km) in obs.items():
            for kp in (None, akhir["kode_provinsi"]):
                a = agregat.setdefault((kp, th), [0, 0.0, 0.0])
                a[0] += 1
                a[1] += pr
                a[2] += km
        if len(obs) < 2:
            continue
        ths = sorted(obs)
        dari, ke = ths[0], ths[-1]
        didanai = tahun_didanai(rs)
        delta = round(obs[ke][0] - obs[dari][0], 1)
        daftar.append({
            "provinsi": akhir["provinsi"], "kabupaten_kota": akhir["kabupaten_kota"], "nama_ruas": akhir["nama_ruas"],
            "status_ruas": akhir["status_ruas"], "panjang_ruas_km": round(obs[ke][1], 2),
            "pct_mantap": {str(t): obs[t][0] for t in ths}, "dari_tahun": dari, "ke_tahun": ke, "delta_poin": delta,
            "tahun_didanai": didanai,
            # Dana tahun t memengaruhi kondisi yg dilaporkan di usulan tahun > t
            "didanai_di_antara": any(dari <= t < ke for t in didanai),
            "arah": "naik" if delta >= _KEMANTAPAN_AMBANG_POIN else "turun" if delta <= -_KEMANTAPAN_AMBANG_POIN else "tetap",
        })

    def _ringkas(kp):
        out = []
        for th in _KEMANTAPAN_TAHUN:
            n, pr, km = agregat.get((kp, th), (0, 0.0, 0.0))
            out.append({"tahun": th, "n_ruas": n, "panjang_km": round(pr, 1),
                        "pct_mantap": round(km / pr * 100, 1) if pr else None})
        return out

    def _kelompok(xs):
        ds = sorted(x["delta_poin"] for x in xs)
        n = len(ds)
        return {"n": n, "naik": sum(x["arah"] == "naik" for x in xs), "tetap": sum(x["arah"] == "tetap" for x in xs),
                "turun": sum(x["arah"] == "turun" for x in xs),
                "rata_delta": round(sum(ds) / n, 1) if n else None,
                "median_delta": (round((ds[(n - 1) // 2] + ds[n // 2]) / 2, 1) if n else None)}

    provinsi = sorted(({"kode_provinsi": kp, "provinsi": nama_prov[kp], "seri": _ringkas(kp)}
                       for kp in nama_prov), key=lambda x: x["kode_provinsi"])
    daftar.sort(key=lambda x: (not x["didanai_di_antara"], x["delta_poin"]))
    return jsonable_encoder({
        "tahun": list(_KEMANTAPAN_TAHUN), "ambang_poin": _KEMANTAPAN_AMBANG_POIN,
        "nasional": _ringkas(None), "provinsi": provinsi,
        "perubahan": {"didanai": _kelompok([x for x in daftar if x["didanai_di_antara"]]),
                      "tidak_didanai": _kelompok([x for x in daftar if not x["didanai_di_antara"]])},
        "daftar": daftar,
        "catatan": ("Kondisi = isian Pemda saat mengusulkan di SITIA (km Baik/Sedang/Ringan/Berat), bukan survei "
                    "IRI; ekspor SITIA 2023 tidak memuat kolom kondisi, jadi histori dimulai 2024. % mantap = "
                    "(baik + sedang) ÷ panjang ruas, maks. 100%. Usulan dengan kondisi kosong/nol dilewati. Ruas "
                    "lintas tahun dicocokkan lewat kab/kota + nama ruas atau kode ruas. Kondisi hanya terlihat bila "
                    "ruas diusulkan lagi; ruas yang membaik setelah ditangani umumnya tidak diusulkan ulang, jadi "
                    "perubahan di sini cenderung berisi ruas yang masih bermasalah. Didanai = Nilai DPP/Diprogramkan "
                    "di SITIA atau tercatat di Riwayat Program IJD (nama ruas sama di kab/kota sama) pada tahun "
                    "pertama s.d. sebelum tahun terakhir pengamatan. |Δ| < 5 poin = tetap."),
    })


# --- Logic Frame IJD (4 Okt 2026, deck "20261002 Preparation, Implementation
# and Validation of IJD" hal. 2 & 4: "Keluaran sistem berupa Logic Frame, yaitu
# kerangka analisis yang menjelaskan hubungan antara input data, proses
# analisis, hingga output"). Rangkaian Input -> Proses -> Output disusun di sini
# (bukan di frontend) supaya status tiap input dibaca LANGSUNG dari database:
# input yg tabelnya kosong/belum ada tampil apa adanya, bukan diklaim tersedia.
# Kelompok input mengikuti Tahap 1 deck (Bappenas, PU, BPS, K/L lain, Pemda).
# Spesifikasi input: (id, kelompok, label, tabel, filter WHERE utk hitung
# sebagian usulan_inpres atau None, catatan). tabel None = belum ada sumber.
_LF_INPUT = [
    ("usulan", "Pemda (SITIA)", "Usulan ruas IJD", "usulan_inpres", None, "Tarikan SITIA tahun berjalan"),
    ("geom", "Pemda (SITIA)", "Geometri ruas (KML)", "usulan_inpres", "geom_geojson IS NOT NULL",
     "fetch_kml_massal.py"),
    ("kondisi", "Kementerian PU (DJBM)", "Kondisi ruas baik/sedang/rusak", "usulan_inpres",
     "kondisi_baik_km IS NOT NULL AND kondisi_sedang_km IS NOT NULL", "Isian SITIA per usulan"),
    ("tematik", "Kementerian PU (DJBM)", "Tematik hasil verifikasi Kompetensi", "usulan_inpres",
     "NULLIF(tematik_kawasan_kompetensi, '') IS NOT NULL", "Kolom AL SITIA"),
    ("prioritas_pu", "Kementerian PU (DJBM)", "Urutan prioritas Kompetensi/Balai", "usulan_inpres",
     "prioritas_kompetensi IS NOT NULL", "Dasar Skor Prioritas Nasional"),
    ("kemantapan_kab", "Kementerian PU (DJBM)", "Kemantapan jalan daerah per kab/kota", "kemantapan_ijd_2026", None,
     "5_IJD 2026 - DATA.xlsx"),
    ("iri", "Kementerian PU (DJBM)", "Kondisi jalan nasional (IRI)", "iri_ruas_nasional", None, "Referensi, belum dipakai skor"),
    ("lhr", "Kementerian PU (DJBM)", "LHR ruas nasional", "bps_lhr_ruas_nasional", None, "Referensi, belum dipakai skor"),
    ("dpp2025", "Kementerian PU (DJBM)", "Realisasi IJD sebelumnya (DPP 2025)", "dpp_ijd_2025", None, ""),
    ("program", "Kementerian PU (DJBM)", "Riwayat Program IJD 2023-2026", "program_ijd_riwayat", None, "DPP final R1"),
    ("riwayat_usulan", "Kementerian PU (DJBM)", "Riwayat usulan SITIA 2023-2026", "usulan_inpres_riwayat", None, ""),
    ("lokus", "Bappenas", "Lokus Aspek A (LOKPRI, PKPN, KNMP, KI, ...)", "bappenas_lokus_a", None, ""),
    ("kawasan", "Bappenas", "Kawasan tematik (pangan, perkebunan, KI, transmigrasi)", "kawasan_tematik", None, ""),
    ("koridor", "Bappenas", "Koridor IJD Bappenas", "bappenas_koridor", None, ""),
    ("koridor_radius", "Bappenas", "Ruas dalam 50 m PETA KORIDOR", "usulan_inpres", "koridor_radius_50m IS NOT NULL",
     "spatial_join_koridor_radius.py"),
    ("simpul", "Bappenas", "Simpul transportasi (bandara, pelabuhan)", "simpul_transportasi", None, ""),
    ("indikasi_bappenas", "Bappenas", "Indikasi prioritas Bappenas per usulan", "usulan_inpres",
     "UPPER(TRIM(indikasi_prioritas_bappenas)) = 'YA'", ""),
    ("penduduk", "BPS", "Penduduk per kecamatan", "penduduk_kecamatan", None, ""),
    ("kec_dilalui", "BPS", "Kecamatan yang dilalui ruas", "usulan_kecamatan_dilalui", None,
     "spatial_join_kecamatan_multi.py"),
    ("padi", "BPS", "Produksi padi per kab/kota", "bps_kabupaten_padi", None, ""),
    ("ip", "BPS", "Indeks Penanaman dan luas lahan sawah", "bps_kabupaten_indeks_penanaman", None, "IP OPLAH 2024"),
    ("kendaraan", "BPS", "Kendaraan dan panjang jalan per kab/kota", "bps_kabupaten_kendaraan", None, ""),
    ("potensi", "BPS", "Produksi perkebunan/peternakan/perikanan per kecamatan", "bps_kecamatan_potensi_tematik", None, ""),
    ("jalan_prov", "BPS", "Panjang jalan per provinsi (SI 2026)", "si_panjang_jalan_provinsi", None, ""),
    ("fiskal", "K/L lain", "Kapasitas fiskal daerah (Kemenkeu, via SITIA)", "usulan_inpres",
     "kapasitas_fiskal IS NOT NULL", ""),
    ("sawah", "K/L lain", "Lahan sawah per provinsi (ATR/BPN)", "si_lahan_sawah_provinsi", None,
     "Proksi KP2B/LP2B: sawah saja"),
    ("indikasi_kemenko", "K/L lain", "Indikasi prioritas Kemenko IPK per usulan", "usulan_inpres",
     "UPPER(TRIM(indikasi_prioritas_kemenko)) = 'YA'", ""),
    ("ikk", "K/L lain", "Indeks Kemahalan Konstruksi (BPS)", None, None, "Belum ada sumber yang diimpor"),
]

# Proses: (id, tahap, label, bobot, input ids, kode parameter teknokratis atau None, catatan)
_LF_PROSES = [
    ("A", "Skor teknokratis", None, None, ["tematik", "kawasan", "potensi", "usulan"], "A", ""),
    ("B", "Skor teknokratis", None, None, ["kondisi"], "B", ""),
    ("C", "Skor teknokratis", None, None, ["kec_dilalui", "penduduk", "padi", "ip", "kendaraan"], "C", ""),
    ("D", "Skor teknokratis", None, None, ["koridor", "koridor_radius"], "D", ""),
    ("E", "Skor teknokratis", None, None, ["dpp2025"], "E", ""),
    ("spn", "Komposisi skor", "Skor Prioritas Nasional", "Teknokratis 70% · PU 10% · Bappenas 10% · Kemenko IPK 10%",
     ["prioritas_pu", "indikasi_bappenas", "indikasi_kemenko"], None,
     "Usulan tanpa indikasi Bappenas/Kemenko bernilai 0 pada komponen itu"),
    ("npr", "Penilaian ruas", "Nilai Prioritas Ruas (NPR)", "Skor Intensitas 70% · Skor Cakupan 30%",
     ["penduduk", "potensi", "kawasan", "lokus", "simpul"], None, "Model alternatif/eksperimental"),
    ("lokpri", "Penilaian kab/kota", "Lokasi Prioritas kab/kota (Aspek A/B)", "Checklist 15 kriteria + Daya Ungkit",
     ["lokus", "kawasan", "penduduk", "potensi"], None, ""),
    ("pagu", "Pagu provinsi", "Pagu Indikatif Provinsi", "Jalan 20 · Kemantapan 30 · Pangan 20 · Fiskal 15 · IKK 15",
     ["jalan_prov", "kemantapan_kab", "sawah", "fiskal", "ikk"], None, "Parsial: IKK belum tersedia (85/100)"),
    ("monev", "Validasi & Monev", "Riwayat Program, Histori Kemantapan, Tren Biaya", "",
     ["program", "riwayat_usulan"], None, "Tahap 3: umpan balik ke kriteria siklus berikutnya"),
]

# Output: (id, label, proses ids, aksi frontend, butuh akses penilaian)
_LF_OUTPUT = [
    ("ranking", "Daftar ruas prioritas & ranking nasional", ["A", "B", "C", "D", "E", "spn", "npr"], "ijd-preview", True),
    ("dashboard", "Dashboard skor IJD", ["A", "B", "C", "D", "E"], "ijd-dashboard", True),
    ("lokasi", "Lokasi prioritas kab/kota", ["lokpri"], "lokasi-prioritas", True),
    ("pagu", "Pagu per provinsi", ["pagu"], "pagu", True),
    ("monev", "Laporan monev & rekomendasi", ["monev"], "program-ijd", False),
]


def _lf_cakupan_teknokratis(tahun: int) -> dict:
    """Kode parameter -> jumlah usulan yg parameternya TERSEDIA, dari kolom
    Kelengkapan Data hasil skoring massal nasional (_ijd_bulk_cache, di-warm saat
    startup). Gagal -> {} (Logic Frame tetap tampil tanpa angka cakupan)."""
    try:
        header, _, data = _ijd_score_bulk_rows((), tahun)
        i = header.index(IJD_EXPORT_KELENGKAPAN_LABEL)
    except Exception:
        return {}
    hilang = {k: 0 for k in IJD_EXPORT_TEKNOKRATIS_KODE}
    for row in data:
        teks = str(row[i] or "")
        if "—" in teks:
            for k in teks.split("—", 1)[1].split("belum", 1)[0].strip().split("/"):
                if k in hilang:
                    hilang[k] += 1
    return {"total": len(data), **{k: len(data) - n for k, n in hilang.items()}}


@app.get("/api/logic-frame")
def logic_frame(tahun: int = 2026):
    rules = _load_ijd_rules(tahun)
    if not rules:
        raise HTTPException(404, f"Kaidah IJD tahun {tahun} belum ada di ijd_scoring_rules.")
    with db_cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
        ada = {r["table_name"] for r in cur.fetchall()}
        cur.execute("SELECT COUNT(*) AS n FROM usulan_inpres")
        n_usulan = cur.fetchone()["n"]
        inputs = []
        for iid, kel, label, tabel, filt, cat in _LF_INPUT:
            n = None
            if tabel and tabel in ada:
                cur.execute(f'SELECT COUNT(*) AS n FROM "{tabel}"' + (f" WHERE {filt}" if filt else ""))
                n = cur.fetchone()["n"]
            if n is None:
                status = "belum"
            elif n == 0:
                status = "kosong"
            elif filt and tabel == "usulan_inpres" and n < n_usulan:
                status = "parsial"
            else:
                status = "tersedia"
            inputs.append({"id": iid, "kelompok": kel, "label": label, "tabel": tabel, "n": n,
                           "n_dari": n_usulan if filt and tabel == "usulan_inpres" else None,
                           "status": status, "catatan": cat})
    cakupan = _lf_cakupan_teknokratis(tahun)
    proses = []
    for pid, tahap, label, bobot, inp, kode, cat in _LF_PROSES:
        if kode:
            if kode not in rules:
                continue  # parameter tidak dipakai kaidah tahun ini (mis. F di 2026)
            label = f"{kode}. {rules[kode]['label']}"
            bobot = f"Bobot {rules[kode]['bobot_maks']:.0f}"
        proses.append({"id": pid, "tahap": tahap, "label": label, "bobot": bobot, "input": inp,
                       "cakupan": cakupan.get(kode) if kode else None,
                       "cakupan_dari": cakupan.get("total") if kode else None, "catatan": cat})
    ids_proses = {p["id"] for p in proses}
    output = [{"id": oid, "label": label, "proses": [p for p in pro if p in ids_proses], "aksi": aksi,
               "penilaian": pen} for oid, label, pro, aksi, pen in _LF_OUTPUT]
    return {
        "tahun": tahun, "input": inputs, "proses": proses, "output": output,
        "catatan": ("Status input dihitung langsung dari database saat ini. Parsial = hanya sebagian usulan yang "
                    "memiliki data itu. Cakupan parameter = jumlah usulan yang parameternya dapat dihitung "
                    "(skor dinormalisasi ke bobot tersedia, parameter tanpa data tidak dihitung nol)."),
    }

# Dashboard dari program_ijd_riwayat (DPP final R1, sama dgn sumber deck Bappenas
# "20261002 Preparation, Implementation and Validation of IJD"): peta 3 level
# Indonesia -> provinsi -> kab/kota (deck hal. 4), sebaran Barat-Timur & pulau
# (hal. 15-16), ruas berulang x fiskal (hal. 17-18), kab/kota tanpa IJD
# (hal. 19-20), rekap per tahun (hal. 22-33). Murni informasi -- tidak memengaruhi
# skor/ranking apa pun.
# Pulau mengikuti deck (Bali terpisah dari Nusa Tenggara, masuk Barat) -- beda dgn
# wilayah_pulau.py ("Bali & Nusa Tenggara") yg dipakai filter viewer Data.
_PROGRAM_PULAU = (
    ("Sumatera", "Barat", (11, 12, 13, 14, 15, 16, 17, 18, 19, 21)),
    ("Jawa", "Barat", (31, 32, 33, 34, 35, 36)),
    ("Bali", "Barat", (51,)),
    ("Nusa Tenggara", "Timur", (52, 53)),
    ("Kalimantan", "Timur", (61, 62, 63, 64, 65)),
    ("Sulawesi", "Timur", (71, 72, 73, 74, 75, 76)),
    ("Maluku", "Timur", (81, 82)),
    ("Papua", "Timur", (91, 92, 94, 95, 96, 97)),
)
_PROGRAM_PULAU_BY_PROV = {k: (p, w) for p, w, ks in _PROGRAM_PULAU for k in ks}
_PROGRAM_FISKAL_URUT = ("Sangat Tinggi", "Tinggi", "Sedang", "Rendah", "Sangat Rendah")
_program_geom_cache = SharedCache("program_geom", 7 * 24 * 3600)


def _program_ijd_cek_tabel(cur):
    cur.execute("SELECT to_regclass('public.program_ijd_riwayat') AS t")
    if cur.fetchone()["t"] is None:
        raise HTTPException(503, "Data Program IJD belum diimpor (scripts/import_program_ijd_riwayat.py).")


def _program_ijd_filter(tahun: str, kategori: str):
    """(klausa WHERE, params) utk filter tahun ('semua' | 2023..2026) & kategori."""
    where, params = ["TRUE"], []
    if tahun != "semua":
        if not tahun.isdigit() or int(tahun) not in _BIAYA_TAHUN:
            raise HTTPException(400, "tahun harus 'semua' atau 2023-2026.")
        where.append("tahun = %s")
        params.append(int(tahun))
    if kategori != "semua":
        if kategori not in ("preservasi", "pembangunan"):
            raise HTTPException(400, "kategori harus semua/preservasi/pembangunan.")
        where.append("kategori = %s")
        params.append(kategori)
    return " AND ".join(where), params


def _program_nama_kunci(nama: str) -> str:
    """Nama wilayah -> kunci pencocokan: buang awalan administratif, samakan
    singkatan, sisakan huruf+angka. Hanya fallback utk poligon batas yg kodenya
    kosong (DIY, DKI, Kep. Sitaro di layer BATAS_ADMINISTRASI.gdb)."""
    s = str(nama or "").upper()
    s = s.replace("DAERAH ISTIMEWA", "DI").replace("DAERAH KHUSUS IBUKOTA", "DKI").replace("KEP.", "KEPULAUAN")
    s = re.sub(r"^(KABUPATEN ADMINISTRASI|KOTA ADMINISTRASI|KABUPATEN|KOTA|KAB\.)\s+", "", s.strip())
    return re.sub(r"[^A-Z0-9]", "", s)


def _program_fiskal(cur):
    """Kategori kapasitas fiskal (kolom SITIA usulan_inpres.kapasitas_fiskal):
    kab/kota dari usulan bupati/walikota, provinsi dari usulan gubernur. Deck
    memakai KFD PMK 97/2025 -- kategorinya sama (5 kelas) tapi sumbernya beda."""
    norm = {k.upper(): k for k in _PROGRAM_FISKAL_URUT}
    cur.execute("SELECT kode_kabupaten AS k, MAX(UPPER(kapasitas_fiskal)) AS f FROM usulan_inpres "
                "WHERE kapasitas_fiskal IS NOT NULL AND kode_kabupaten IS NOT NULL "
                "AND nama_pengusul NOT ILIKE 'Gubernur%%' GROUP BY 1")
    kab = {r["k"]: norm.get(r["f"]) for r in cur.fetchall()}
    cur.execute("SELECT kode_provinsi AS k, MAX(UPPER(kapasitas_fiskal)) AS f FROM usulan_inpres "
                "WHERE kapasitas_fiskal IS NOT NULL AND kode_provinsi IS NOT NULL "
                "AND nama_pengusul ILIKE 'Gubernur%%' GROUP BY 1")
    prov = {r["k"]: norm.get(r["f"]) for r in cur.fetchall()}
    return kab, prov


def _program_geom(cur, level: str, kode_provinsi: Optional[int]):
    """Poligon batas (map_layers BATAS PROVINSI / BATAS KABUPATEN) yg sudah
    disederhanakan utk choropleth: pulau sangat kecil dibuang (poligon terbesar
    tiap wilayah tetap dipertahankan supaya kab kepulauan kecil tidak hilang).
    Aslinya ~940 ribu titik utk provinsi -> ~0,8 MB. Cache dibagi antar worker
    lewat disk (shared_cache, TTL 7 hari -- geometri batas jarang berubah; impor
    ulang BATAS_ADMINISTRASI terlihat paling lambat 7 hari, atau hapus
    .cache/shared/program_geom). `cur` tidak dipakai: hitungan membuka koneksi
    sendiri supaya refresh background tidak memakai cursor yg sudah ditutup."""
    return _program_geom_cache.get((level, kode_provinsi), lambda: _program_geom_hitung(level, kode_provinsi))


def _program_geom_hitung(level: str, kode_provinsi: Optional[int]):
    with db_cursor() as cur:
        return _program_geom_query(cur, level, kode_provinsi)


def _program_geom_query(cur, level: str, kode_provinsi: Optional[int]):
    if level == "provinsi":
        filt, params, tol, min_area = "l.provinsi = 'BATAS PROVINSI'", [], 0.01, 0.001
        cur.execute("SELECT kode_provinsi AS k, nama_provinsi AS n FROM ref_wilayah_provinsi")
        ref = {_program_nama_kunci(r["n"]): r["k"] for r in cur.fetchall()}
    else:
        filt, tol, min_area = ("l.provinsi = 'BATAS KABUPATEN' AND (l.attrs->>'KODE_KABUPATEN' IS NULL "
                               "OR (l.attrs->>'KODE_KABUPATEN')::int / 100 = %s)"), 0.003, 0.0002
        params = [kode_provinsi]
        cur.execute("SELECT kode_kabupaten AS k, kode_provinsi AS p, jenis_kabupaten AS j, nama_kabupaten_kota AS n "
                    "FROM ref_wilayah_kabupaten")
        ref = {(r["p"], r["j"] == "KOTA", _program_nama_kunci(r["n"])): r["k"] for r in cur.fetchall()}
        cur.execute("SELECT kode_provinsi AS k, nama_provinsi AS n FROM ref_wilayah_provinsi")
        ref_prov = {_program_nama_kunci(r["n"]): r["k"] for r in cur.fetchall()}
    cur.execute(f"""
        WITH bagian AS (
            SELECT l.id, l.attrs, (ST_Dump(l.geom)).geom AS g FROM map_layers l WHERE {filt}
        ), urut AS (
            SELECT id, attrs, g, ST_Area(g) AS a,
                   row_number() OVER (PARTITION BY id ORDER BY ST_Area(g) DESC) AS rn FROM bagian
        )
        SELECT id, attrs, ST_AsGeoJSON(ST_SimplifyPreserveTopology(ST_Collect(g), %s), 4) AS gj
        FROM urut WHERE rn = 1 OR a > %s GROUP BY id, attrs""", params + [tol, min_area])
    fitur = []
    for r in cur.fetchall():
        a = r["attrs"] or {}
        if level == "provinsi":
            kode = a.get("KODE_PROVINSI") or ref.get(_program_nama_kunci(a.get("PROVINSI")))
            nama = a.get("PROVINSI")
        else:
            kode = a.get("KODE_KABUPATEN")
            nama = a.get("KABUPATEN_KOTA") or ""
            if kode is None:
                kp = ref_prov.get(_program_nama_kunci(a.get("PROVINSI")))
                if kp != kode_provinsi:
                    continue
                kode = ref.get((kp, nama.upper().startswith("KOTA"), _program_nama_kunci(nama)))
        if kode is None:
            continue
        # Geometri disimpan sbg string GeoJSON mentah, BUKAN dict: program_ijd_peta
        # menyisipkannya apa adanya ke respons. jsonable_encoder + json.dumps atas
        # ~70 ribu pasangan koordinat makan ~4 dtk per request di staging (2 core).
        fitur.append({"kode": int(kode), "nama": nama, "geometry_json": r["gj"]})
    return fitur


_INDIKATOR_JALAN_CACHE = {"waktu": 0.0, "data": None}


def _program_indikator_jalan(cur) -> dict:
    """Indikator jaringan jalan per wilayah utk peta Program IJD (deck 20261007
    slide 4): kemantapan, kepadatan (km/km²) & kerapatan (km per 1.000 jiwa).
    - Panjang & mantap: kemantapan_ijd_2026 (jalan DAERAH; provinsi = jalan
      provinsi + seluruh jalan kab/kota di provinsi itu). Satu-satunya sumber
      resmi per wilayah, dan HANYA tahun 2026.
    - Luas: poligon BATAS KABUPATEN (ST_Area geografi; 514/514 kab/kota).
    - Penduduk: penduduk_kecamatan 2025.
    Kode 98xx (Papua Barat Daya) di kemantapan_ijd_2026 dipetakan ke kode master
    lewat jenis + nama kab/kota, bukan ditebak. Cache 10 menit."""
    if _INDIKATOR_JALAN_CACHE["data"] and time.time() - _INDIKATOR_JALAN_CACHE["waktu"] < 600:
        return _INDIKATOR_JALAN_CACHE["data"]
    cur.execute("SELECT kode_kabupaten, kode_provinsi, jenis_kabupaten, nama_kabupaten_kota FROM ref_wilayah_kabupaten")
    ref = cur.fetchall()
    ref_kode = {r["kode_kabupaten"]: r["kode_provinsi"] for r in ref}

    def _kunci(jenis, nama):
        jenis = "KOTA" if str(jenis).upper().startswith("KOTA") else "KAB"
        return jenis, re.sub(r"[^A-Z0-9]", "", re.sub(r"^(KAB\.?|KABUPATEN|KOTA)\s+", "", str(nama).upper()))

    ref_nama = {}
    for r in ref:
        ref_nama.setdefault(_kunci(r["jenis_kabupaten"], r["nama_kabupaten_kota"]), []).append(r["kode_kabupaten"])
    cur.execute("SELECT kode_provinsi, kode_wilayah, jenis_adm, kabupaten_kota, panjang_km, mantap_km FROM kemantapan_ijd_2026")
    kab, prov = {}, {}
    for r in cur.fetchall():
        km, mantap = float(r["panjang_km"] or 0), float(r["mantap_km"] or 0)
        if r["jenis_adm"] == "Prov":
            kode_prov = r["kode_provinsi"]
        else:
            kode = r["kode_wilayah"] if r["kode_wilayah"] in ref_kode else None
            if kode is None:
                kandidat = ref_nama.get(_kunci(r["jenis_adm"], r["kabupaten_kota"]), [])
                kode = kandidat[0] if len(kandidat) == 1 else None
            if kode is None:
                continue
            kode_prov = ref_kode[kode]
            d = kab.setdefault(kode, {"panjang_jalan_km": 0.0, "mantap_km": 0.0})
            d["panjang_jalan_km"] += km
            d["mantap_km"] += mantap
        if kode_prov == 98:  # PBD versi lama di sumber -> master 92
            kode_prov = 92
        d = prov.setdefault(kode_prov, {"panjang_jalan_km": 0.0, "mantap_km": 0.0})
        d["panjang_jalan_km"] += km
        d["mantap_km"] += mantap
    cur.execute("""SELECT (attrs->>'KODE_KABUPATEN')::int AS kode, SUM(ST_Area(geom::geography)) / 1e6 AS luas
                   FROM map_layers WHERE provinsi = 'BATAS KABUPATEN' AND attrs->>'KODE_KABUPATEN' ~ '^[0-9]+$'
                   GROUP BY 1""")
    luas = {r["kode"]: float(r["luas"]) for r in cur.fetchall()}
    cur.execute("SELECT kode_kabupaten AS kode, SUM(jumlah_penduduk) AS n FROM penduduk_kecamatan GROUP BY 1")
    penduduk = {int(r["kode"]): float(r["n"] or 0) for r in cur.fetchall()}

    def _isi(d, l, p):
        km = d.get("panjang_jalan_km") or 0
        d["luas_km2"] = round(l, 1) if l else None
        d["penduduk"] = int(p) if p else None
        d["kemantapan_pct"] = round(d["mantap_km"] / km * 100, 1) if km else None
        d["kepadatan_jalan"] = round(km / l, 4) if km and l else None
        d["kerapatan_jalan"] = round(km / p * 1000, 4) if km and p else None
        d["panjang_jalan_km"] = round(km, 1)
        return d

    luas_prov, penduduk_prov = {}, {}
    for kode, v in luas.items():
        kp = ref_kode.get(kode)
        if kp:
            luas_prov[kp] = luas_prov.get(kp, 0) + v
    for kode, v in penduduk.items():
        kp = ref_kode.get(kode)
        if kp:
            penduduk_prov[kp] = penduduk_prov.get(kp, 0) + v
    nas_km = sum(d["panjang_jalan_km"] for d in prov.values())
    nas_mantap = sum(d["mantap_km"] for d in prov.values())
    data = {
        "kab": {k: _isi(d, luas.get(k), penduduk.get(k)) for k, d in kab.items()},
        "prov": {k: _isi(d, luas_prov.get(k), penduduk_prov.get(k)) for k, d in prov.items()},
        "nasional": {
            "kemantapan_pct": round(nas_mantap / nas_km * 100, 1) if nas_km else None,
            "kepadatan_jalan": round(nas_km / sum(luas.values()), 4) if luas else None,
            "kerapatan_jalan": round(nas_km / sum(penduduk.values()) * 1000, 4) if penduduk else None,
        },
    }
    _INDIKATOR_JALAN_CACHE.update(waktu=time.time(), data=data)
    return data


@app.get("/api/program-ijd/peta")
def program_ijd_peta(level: str = "provinsi", kode_provinsi: Optional[int] = None,
                     tahun: str = "semua", kategori: str = "semua"):
    """Choropleth 3 level (deck hal. 4): level=provinsi (Indonesia) atau
    level=kabupaten&kode_provinsi=XX. Nilai per wilayah dari program_ijd_riwayat;
    wilayah tanpa poligon batas tetap ada di 'wilayah' (tabel) dgn ada_poligon=false."""
    if level not in ("provinsi", "kabupaten") or (level == "kabupaten" and not kode_provinsi):
        raise HTTPException(400, "level=provinsi, atau level=kabupaten dengan kode_provinsi.")
    where, params = _program_ijd_filter(tahun, kategori)
    agg = ("COUNT(*) AS n_kegiatan, SUM(alokasi_rp) / 1e9 AS alokasi_m, SUM(panjang_jalan_km) AS panjang_km, "
           "SUM(panjang_jembatan_m) AS jembatan_m, COUNT(DISTINCT tahun) AS n_tahun, "
           "SUM(alokasi_rp) FILTER (WHERE panjang_jalan_km > 0) / 1e9 AS alokasi_jalan_m, "
           "array_agg(DISTINCT tahun ORDER BY tahun) AS tahun_list")
    with db_cursor() as cur:
        _program_ijd_cek_tabel(cur)
        geom = _program_geom(cur, level, kode_provinsi)
        tingkat_prov = None
        if level == "provinsi":
            cur.execute("SELECT kode_provinsi AS kode, nama_provinsi AS nama FROM ref_wilayah_provinsi")
            nama_ref = {r["kode"]: r["nama"].title().replace("Dki", "DKI").replace("Di ", "DI ") for r in cur.fetchall()}
            cur.execute(f"SELECT kode_provinsi AS kode, COUNT(DISTINCT kode_kabupaten) AS n_kab, {agg} "
                        f"FROM program_ijd_riwayat WHERE {where} AND kode_provinsi IS NOT NULL GROUP BY 1", params)
        else:
            cur.execute("SELECT kode_kabupaten AS kode, jenis_kabupaten AS j, nama_kabupaten_kota AS n "
                        "FROM ref_wilayah_kabupaten WHERE kode_provinsi = %s", (kode_provinsi,))
            nama_ref = {r["kode"]: f"{'Kota' if r['j'] == 'KOTA' else 'Kab.'} {r['n'].title()}" for r in cur.fetchall()}
            cur.execute(f"SELECT {agg} FROM program_ijd_riwayat WHERE {where} AND kode_provinsi = %s "
                        "AND kode_kabupaten IS NULL", params + [kode_provinsi])
            tingkat_prov = cur.fetchone()
            cur.execute(f"SELECT kode_kabupaten AS kode, {agg} FROM program_ijd_riwayat "
                        f"WHERE {where} AND kode_provinsi = %s AND kode_kabupaten IS NOT NULL GROUP BY 1",
                        params + [kode_provinsi])
        nilai = {r["kode"]: r for r in cur.fetchall()}
        fiskal_kab, fiskal_prov = _program_fiskal(cur)
        indikator = _program_indikator_jalan(cur)
        # Alokasi tipikal nasional pada filter yg sama (pembanding indeks).
        cur.execute(f"SELECT SUM(alokasi_rp) / 1e9 AS m, SUM(panjang_jalan_km) AS km FROM program_ijd_riwayat WHERE {where}", params)
        nas_prog = cur.fetchone()
    nasional = dict(indikator["nasional"])
    nasional["alokasi_tipikal"] = (round(float(nas_prog["m"]) / float(nas_prog["km"]), 2)
                                   if nas_prog and nas_prog["km"] else None)
    ind_wil = indikator["prov"] if level == "provinsi" else indikator["kab"]

    def _baris(kode, nama):
        v = nilai.get(kode) or {}
        km = float(v.get("panjang_km") or 0)
        alok = float(v.get("alokasi_m") or 0)
        alok_jalan = float(v.get("alokasi_jalan_m") or 0)
        b = {
            "kode": kode, "nama": nama,
            "fiskal": (fiskal_prov if level == "provinsi" else fiskal_kab).get(kode),
            "n_kegiatan": v.get("n_kegiatan") or 0, "n_kab": v.get("n_kab"),
            "alokasi_m": round(alok, 2), "panjang_km": round(km, 2),
            "jembatan_m": round(float(v.get("jembatan_m") or 0), 1),
            "rp_per_km_semua": round(alok / km, 2) if km else None,
            "rp_per_km_jalan": round(alok_jalan / km, 2) if km else None,
            "tahun_list": v.get("tahun_list") or [],
        }
        # Indikator deck 20261007 slide 4 + indeks = nilai wilayah ÷ nilai nasional (1,0 = setara).
        b["alokasi_tipikal"] = b["rp_per_km_semua"]
        ij = ind_wil.get(kode) or {}
        for k in ("kemantapan_pct", "kepadatan_jalan", "kerapatan_jalan", "panjang_jalan_km", "luas_km2", "penduduk"):
            b[k] = ij.get(k)
        for k in ("alokasi_tipikal", "kemantapan_pct", "kepadatan_jalan", "kerapatan_jalan"):
            b[f"indeks_{k}"] = round(b[k] / nasional[k], 2) if b[k] is not None and nasional.get(k) else None
        return b

    poligon = {f["kode"] for f in geom}
    semua_kode = set(nama_ref) | set(nilai)
    wilayah = []
    for kode in semua_kode:
        b = _baris(kode, nama_ref.get(kode, str(kode)))
        b["ada_poligon"] = kode in poligon
        wilayah.append(b)
    wilayah.sort(key=lambda b: -b["alokasi_m"])
    per_kode = {b["kode"]: b for b in wilayah}
    features = ",".join(
        '{"type":"Feature","geometry":%s,"properties":%s}' % (
            f["geometry_json"],
            json.dumps(jsonable_encoder({**per_kode.get(f["kode"], _baris(f["kode"], f["nama"])),
                                         "nama_batas": f["nama"]}), ensure_ascii=False))
        for f in geom)
    total = {k: round(sum(b[k] for b in wilayah), 2) for k in ("alokasi_m", "panjang_km", "jembatan_m", "n_kegiatan")}
    if tingkat_prov and tingkat_prov["n_kegiatan"]:
        tp = {"n_kegiatan": tingkat_prov["n_kegiatan"],
              "alokasi_m": round(float(tingkat_prov["alokasi_m"] or 0), 2),
              "panjang_km": round(float(tingkat_prov["panjang_km"] or 0), 2)}
        for k in ("alokasi_m", "panjang_km", "n_kegiatan"):
            total[k] = round(total[k] + tp[k], 2)
    else:
        tp = None
    payload = jsonable_encoder({
        "level": level, "kode_provinsi": kode_provinsi, "tahun": tahun, "kategori": kategori,
        "type": "FeatureCollection", "wilayah": wilayah,
        "tingkat_provinsi": tp, "total": total, "nasional": nasional,
        "tanpa_poligon": [b["nama"] for b in wilayah if not b["ada_poligon"] and b["n_kegiatan"]],
        "catatan": ("Sumber: Riwayat Program IJD 2023-2026 (DPP final, Revisi R1). Nilai nominal. "
                    "Rp/km (semua) = Σ alokasi ÷ Σ panjang jalan, termasuk alokasi jembatan (rumus deck hal. 26); "
                    "Rp/km (jalan) = hanya kegiatan dengan panjang jalan > 0. Kegiatan usulan provinsi tidak "
                    "punya kab/kota, ditampilkan terpisah di level kabupaten. Fiskal = kategori SITIA. "
                    "Kemantapan/kepadatan/kerapatan: jalan daerah dari data kemantapan IJD 2026 (hanya tahun "
                    "2026, tidak ikut filter tahun), luas dari poligon batas kab/kota, penduduk 2025; "
                    "indeks = nilai wilayah ÷ nilai nasional."),
    })
    body = json.dumps(payload, ensure_ascii=False)[:-1] + ',"features":[' + features + "]}"
    return Response(content=body.encode("utf-8"), media_type="application/json")


def _warm_program_geom():
    """Geometri choropleth provinsi (~11 dtk lokal, ~25 dtk staging) -- dipanggil
    warm-up startup tunggal supaya klik pertama peta Riwayat Program IJD tidak menunggu."""
    _program_geom(None, "provinsi", None)


@app.get("/api/program-ijd/kegiatan")
def program_ijd_kegiatan(kode_provinsi: int, kode_kabupaten: Optional[int] = None,
                         tahun: str = "semua", kategori: str = "semua"):
    """Daftar kegiatan satu kab/kota (atau kegiatan usulan provinsi bila
    kode_kabupaten kosong) -- rincian Level 3 peta."""
    where, params = _program_ijd_filter(tahun, kategori)
    if kode_kabupaten:
        where += " AND kode_kabupaten = %s"
        params.append(kode_kabupaten)
    else:
        where += " AND kode_provinsi = %s AND kode_kabupaten IS NULL"
        params.append(kode_provinsi)
    with db_cursor() as cur:
        _program_ijd_cek_tabel(cur)
        cur.execute(f"SELECT tahun, tahap, nama_kegiatan, kategori, status_jalan, kab_kota, panjang_jalan_km, "
                    f"panjang_jembatan_m, alokasi_rp / 1e9 AS alokasi_m, tematik, catatan_data "
                    f"FROM program_ijd_riwayat WHERE {where} ORDER BY tahun, alokasi_rp DESC", params)
        return jsonable_encoder({"kegiatan": cur.fetchall()})


@app.get("/api/program-ijd/ringkasan")
def program_ijd_ringkasan(tahun: Optional[int] = None):
    """Barat-Timur & pulau (deck hal. 15-16), ruas berulang x fiskal (hal. 17-18),
    kab/kota tanpa IJD (hal. 19-20). Dengan `tahun`: Barat-Timur/pulau dan tanpa
    IJD hanya tahun itu; ruas berulang = ruas yang dialokasikan ≥ 2 tahun (dihitung
    atas 2023-2026) DAN salah satunya tahun itu -- alokasi/porsinya alokasi tahun itu."""
    if tahun is not None and tahun not in _BIAYA_TAHUN:
        raise HTTPException(400, "tahun harus 2023-2026.")
    with db_cursor() as cur:
        _program_ijd_cek_tabel(cur)
        cur.execute("SELECT tahun, kode_provinsi, kode_kabupaten, provinsi, kab_kota, nama_kegiatan, kategori, "
                    "panjang_jalan_km, alokasi_rp FROM program_ijd_riwayat ORDER BY tahun, id")
        rows = cur.fetchall()
        cur.execute("SELECT kode_kabupaten AS kode, kode_provinsi AS kp, nama_provinsi AS prov, "
                    "jenis_kabupaten AS j, nama_kabupaten_kota AS n FROM ref_wilayah_kabupaten "
                    "WHERE kode_provinsi <> 31")
        ref_kab = cur.fetchall()
        fiskal_kab, fiskal_prov = _program_fiskal(cur)
    tahun_list = [tahun] if tahun else list(_BIAYA_TAHUN)
    rows_th = [r for r in rows if r["tahun"] in tahun_list]  # semua baris bila tanpa filter

    # 1. Barat-Timur & pulau
    def _kosong():
        return {t: {"alokasi_t": 0.0, "n_kegiatan": 0, "panjang_km": 0.0} for t in tahun_list}
    wil, pulau = {"Barat": _kosong(), "Timur": _kosong()}, {p: _kosong() for p, _, _ in _PROGRAM_PULAU}
    for r in rows_th:
        p, w = _PROGRAM_PULAU_BY_PROV.get(r["kode_provinsi"], (None, None))
        if not p:
            continue
        for d in (wil[w][r["tahun"]], pulau[p][r["tahun"]]):
            d["alokasi_t"] += float(r["alokasi_rp"] or 0) / 1e12
            d["n_kegiatan"] += 1
            d["panjang_km"] += float(r["panjang_jalan_km"] or 0)
    total_th = {t: wil["Barat"][t]["alokasi_t"] + wil["Timur"][t]["alokasi_t"] for t in tahun_list}

    def _seri(d):
        return [{"tahun": t, "alokasi_t": round(d[t]["alokasi_t"], 2), "n_kegiatan": d[t]["n_kegiatan"],
                 "panjang_km": round(d[t]["panjang_km"], 1),
                 "porsi_pct": round(d[t]["alokasi_t"] / total_th[t] * 100, 1) if total_th[t] else None}
                for t in tahun_list]
    kal = {t: pulau["Kalimantan"][t]["alokasi_t"] for t in tahun_list}
    sensitivitas = [{"tahun": t, "barat_pct": round((wil["Barat"][t]["alokasi_t"] + kal[t]) / total_th[t] * 100, 1)}
                    for t in tahun_list if total_th[t]]

    # 2. Ruas berulang (kunci nama ruas persis setelah dinormalisasi, per kab/kota;
    #    kegiatan usulan provinsi dikunci per provinsi)
    grup = {}
    for r in rows:
        kn = _program_ijd_kunci(r["nama_kegiatan"])
        if not kn:
            continue
        wk = ("K", r["kode_kabupaten"]) if r["kode_kabupaten"] else ("P", r["kode_provinsi"] or r["provinsi"])
        grup.setdefault((wk, kn), []).append(r)
    berulang = []
    for (wk, _), rs in grup.items():
        th = sorted({r["tahun"] for r in rs})
        if len(th) < 2 or (tahun and tahun not in th):
            continue
        akhir = rs[-1]
        fiskal = fiskal_kab.get(wk[1]) if wk[0] == "K" else fiskal_prov.get(akhir["kode_provinsi"])
        berulang.append({
            "nama_kegiatan": akhir["nama_kegiatan"], "kab_kota": akhir["kab_kota"], "provinsi": akhir["provinsi"],
            "tahun": th, "frekuensi": len(th), "berturut": th[-1] - th[0] + 1 == len(th),
            "fiskal": fiskal or "Tidak ada data",
            "total_alokasi_m": round(sum(float(r["alokasi_rp"] or 0) for r in rs) / 1e9, 1),
            "alokasi_filter_m": round(sum(float(r["alokasi_rp"] or 0) for r in rs if r["tahun"] in tahun_list) / 1e9, 1),
            "kategori": sorted({r["kategori"] for r in rs if r["kategori"]}),
        })
    berulang.sort(key=lambda x: (-x["frekuensi"], -x["total_alokasi_m"]))
    fiskal_kolom = list(_PROGRAM_FISKAL_URUT) + ["Tidak ada data"]
    silang = {f: {n: 0 for n in (4, 3, 2)} for f in fiskal_kolom}
    for b in berulang:
        silang[b["fiskal"]][b["frekuensi"]] += 1
    total_alok = sum(float(r["alokasi_rp"] or 0) for r in rows_th)
    alok_berulang = sum(b["alokasi_filter_m"] for b in berulang) * 1e9

    # 3. Kab/kota tanpa IJD 2023-2026 / tahun terpilih (DKI di luar lingkup IJD)
    ada = {r["kode_kabupaten"] for r in rows_th if r["kode_kabupaten"]}
    nihil = [{"kode": k["kode"], "provinsi": k["prov"].title(),
              "kab_kota": f"{'Kota' if k['j'] == 'KOTA' else 'Kab.'} {k['n'].title()}",
              "fiskal": fiskal_kab.get(k["kode"]) or "Tidak ada data"}
             for k in ref_kab if k["kode"] not in ada]
    per_fiskal = {f: {"n_kab": 0, "n_nihil": 0} for f in fiskal_kolom}
    for k in ref_kab:
        f = fiskal_kab.get(k["kode"]) or "Tidak ada data"
        per_fiskal[f]["n_kab"] += 1
        per_fiskal[f]["n_nihil"] += k["kode"] not in ada
    nihil.sort(key=lambda x: (fiskal_kolom.index(x["fiskal"]), x["provinsi"], x["kab_kota"]))

    return jsonable_encoder({
        "wilayah": {w: _seri(d) for w, d in wil.items()},
        "pulau": [{"pulau": p, "wilayah": w, "seri": _seri(pulau[p]),
                   "total_t": round(sum(pulau[p][t]["alokasi_t"] for t in tahun_list), 2)}
                  for p, w, _ in _PROGRAM_PULAU],
        "sensitivitas_kalimantan_barat": sensitivitas,
        "tahun": tahun, "total_t": round(total_alok / 1e12, 2), "n_kegiatan": len(rows_th),
        "ruas_berulang": {
            "n": len(berulang), "per_frekuensi": {n: sum(1 for b in berulang if b["frekuensi"] == n) for n in (4, 3, 2)},
            "berturut": {n: sum(1 for b in berulang if b["frekuensi"] == n and b["berturut"]) for n in (4, 3, 2)},
            "alokasi_t": round(alok_berulang / 1e12, 2),
            "porsi_pct": round(alok_berulang / total_alok * 100, 1) if total_alok else None,
            "silang_fiskal": [{"fiskal": f, **{str(n): v for n, v in silang[f].items()}} for f in fiskal_kolom],
            "daftar": berulang,
        },
        "tanpa_ijd": {"n_kab_lingkup": len(ref_kab), "daftar": nihil,
                      "per_fiskal": [{"fiskal": f, **v} for f, v in per_fiskal.items()]},
        "catatan": ("Sumber: Riwayat Program IJD 2023-2026 (DPP final, Revisi R1). Barat = Sumatera, Jawa, Bali; "
                    "Timur = Nusa Tenggara, Kalimantan, Sulawesi, Maluku, Papua (pembagian deck Bappenas). "
                    "Ruas berulang = nama kegiatan sama setelah dinormalisasi (kata kerja penanganan, isi kurung, "
                    "segmen/STA dibuang) di kab/kota yang sama; deck memakai pencocokan toleran penulisan sehingga "
                    "angkanya lebih besar (275 ruas). Tanpa IJD = kab/kota di ref_wilayah (DKI dikeluarkan) yang tidak "
                    "punya satu pun kegiatan. Fiskal = kategori SITIA (deck: KFD PMK 97/2025)."),
    })


@app.get("/api/program-ijd/rekap")
def program_ijd_rekap(tahun: int = 2026, kode_provinsi: Optional[int] = None):
    """Rekap satu tahun program (deck hal. 22-33 utk 2026): per provinsi, per
    kategori, tematik, kab/kota terbanyak/tersedikit, anomali data. Dengan
    kode_provinsi: + `rincian` kab/kota provinsi itu (deck hal. 33: alokasi,
    kegiatan jalan vs jembatan, alokasi jalan vs jembatan, rata-rata per
    kegiatan, komposisi tematik). Kegiatan jembatan = panjang_jembatan_m > 0
    (di sumber tidak pernah bersamaan dgn panjang jalan)."""
    if tahun not in _BIAYA_TAHUN:
        raise HTTPException(400, "tahun harus 2023-2026.")
    with db_cursor() as cur:
        _program_ijd_cek_tabel(cur)
        cur.execute("SELECT * FROM program_ijd_riwayat WHERE tahun = %s ORDER BY id", (tahun,))
        rows = cur.fetchall()
    f = lambda v: float(v or 0)
    per_prov, per_kab, per_kat, tem = {}, {}, {}, {}
    for r in rows:
        p = per_prov.setdefault(r["provinsi"], {"provinsi": r["provinsi"], "kode_provinsi": r["kode_provinsi"],
                                                "n_kegiatan": 0, "alokasi_m": 0.0,
                                                "panjang_km": 0.0, "jembatan_m": 0.0, "alokasi_jalan_m": 0.0,
                                                "kab": set()})
        p["n_kegiatan"] += 1
        p["alokasi_m"] += f(r["alokasi_rp"]) / 1e9
        p["panjang_km"] += f(r["panjang_jalan_km"])
        p["jembatan_m"] += f(r["panjang_jembatan_m"])
        if f(r["panjang_jalan_km"]) > 0:
            p["alokasi_jalan_m"] += f(r["alokasi_rp"]) / 1e9
        if r["kode_kabupaten"]:
            p["kab"].add(r["kode_kabupaten"])
            k = per_kab.setdefault(r["kode_kabupaten"], {"kab_kota": r["kab_kota"], "provinsi": r["provinsi"],
                                                         "n_kegiatan": 0, "alokasi_m": 0.0, "panjang_km": 0.0,
                                                         "jembatan_m": 0.0})
            k["n_kegiatan"] += 1
            k["alokasi_m"] += f(r["alokasi_rp"]) / 1e9
            k["panjang_km"] += f(r["panjang_jalan_km"])
            k["jembatan_m"] += f(r["panjang_jembatan_m"])
        kt = per_kat.setdefault(r["kategori"] or "lainnya", {"kategori": r["kategori"] or "lainnya", "n_kegiatan": 0,
                                                             "alokasi_m": 0.0, "panjang_km": 0.0, "jembatan_m": 0.0})
        kt["n_kegiatan"] += 1
        kt["alokasi_m"] += f(r["alokasi_rp"]) / 1e9
        kt["panjang_km"] += f(r["panjang_jalan_km"])
        kt["jembatan_m"] += f(r["panjang_jembatan_m"])
        kel = (r["tematik"] or "Tidak diisi").split(" - ")[0].strip()
        t = tem.setdefault(kel, {"tematik": kel, "n_kegiatan": 0, "alokasi_m": 0.0, "detail": {}})
        t["n_kegiatan"] += 1
        t["alokasi_m"] += f(r["alokasi_rp"]) / 1e9
        det = (r["tematik"] or "Tidak diisi").strip()
        t["detail"][det] = t["detail"].get(det, 0) + 1
    total_alok = sum(p["alokasi_m"] for p in per_prov.values())
    provinsi = []
    for p in per_prov.values():
        km = p["panjang_km"]
        provinsi.append({**{k: (round(v, 2) if isinstance(v, float) else v) for k, v in p.items() if k != "kab"},
                         "n_kab": len(p["kab"]),
                         "rp_per_km_semua": round(p["alokasi_m"] / km, 2) if km else None,
                         "rp_per_km_jalan": round(p["alokasi_jalan_m"] / km, 2) if km else None})
    provinsi.sort(key=lambda x: -x["alokasi_m"])
    rnd = lambda d: {k: (round(v, 2) if isinstance(v, float) else v) for k, v in d.items()}
    kab = sorted((rnd(k) for k in per_kab.values()), key=lambda x: (-x["n_kegiatan"], -x["alokasi_m"]))
    tematik = sorted(({**rnd({k: v for k, v in t.items() if k != "detail"}),
                       "porsi_alokasi_pct": round(t["alokasi_m"] / total_alok * 100, 1) if total_alok else None,
                       "porsi_kegiatan_pct": round(t["n_kegiatan"] / len(rows) * 100, 1) if rows else None,
                       "detail": sorted(t["detail"].items(), key=lambda x: -x[1])}
                      for t in tem.values()), key=lambda x: -x["alokasi_m"])
    anomali = [{"provinsi": r["provinsi"], "kab_kota": r["kab_kota"], "nama_kegiatan": r["nama_kegiatan"],
                "alokasi_m": round(f(r["alokasi_rp"]) / 1e9, 2), "panjang_km": f(r["panjang_jalan_km"]),
                "catatan": r["catatan_data"]} for r in rows if r.get("catatan_data")]
    rincian = None
    if kode_provinsi is not None:
        rk, tem_prov = {}, {}
        for r in rows:
            if r["kode_provinsi"] != kode_provinsi:
                continue
            kunci = r["kode_kabupaten"] or 0
            k = rk.setdefault(kunci, {"kab_kota": r["kab_kota"] if r["kode_kabupaten"] else "Kegiatan usulan provinsi",
                                      "n_jalan": 0, "n_jembatan": 0, "alokasi_jalan_m": 0.0,
                                      "alokasi_jembatan_m": 0.0, "tematik": {}})
            jbt = f(r["panjang_jembatan_m"]) > 0
            k["n_jembatan" if jbt else "n_jalan"] += 1
            k["alokasi_jembatan_m" if jbt else "alokasi_jalan_m"] += f(r["alokasi_rp"]) / 1e9
            kel = (r["tematik"] or "Tidak diisi").split(" - ")[0].strip()
            k["tematik"][kel] = k["tematik"].get(kel, 0) + 1
            tem_prov[kel] = tem_prov.get(kel, 0) + 1
        kab_rinci = []
        for k in rk.values():
            n = k["n_jalan"] + k["n_jembatan"]
            alok = k["alokasi_jalan_m"] + k["alokasi_jembatan_m"]
            kab_rinci.append({**rnd({x: v for x, v in k.items() if x != "tematik"}), "n_kegiatan": n,
                              "alokasi_m": round(alok, 2), "rata_per_kegiatan_m": round(alok / n, 2) if n else None,
                              "tematik": sorted(k["tematik"].items(), key=lambda x: -x[1])})
        kab_rinci.sort(key=lambda x: -x["alokasi_m"])
        rincian = {"kode_provinsi": kode_provinsi,
                   "provinsi": next((r["provinsi"] for r in rows if r["kode_provinsi"] == kode_provinsi), None),
                   "kab": kab_rinci,
                   "tematik": sorted(({"tematik": t, "n_kegiatan": n} for t, n in tem_prov.items()),
                                     key=lambda x: -x["n_kegiatan"])}
    return jsonable_encoder({
        "tahun": tahun,
        "total": {"n_kegiatan": len(rows), "n_provinsi": len(per_prov), "n_kab": len(per_kab),
                  "n_kegiatan_tingkat_provinsi": sum(1 for r in rows if not r["kode_kabupaten"]),
                  "alokasi_t": round(total_alok / 1000, 2),
                  "panjang_km": round(sum(f(r["panjang_jalan_km"]) for r in rows), 2),
                  "jembatan_m": round(sum(f(r["panjang_jembatan_m"]) for r in rows), 1)},
        "provinsi": provinsi, "kategori": [rnd(v) for v in per_kat.values()], "tematik": tematik,
        "kab_terbanyak": kab[:20], "kab_tersedikit": sorted(kab, key=lambda x: (x["n_kegiatan"], x["alokasi_m"]))[:20],
        "anomali": anomali, "rincian": rincian,
        "catatan": ("Sumber: Riwayat Program IJD 2023-2026 (DPP final, Revisi R1), nilai nominal. Jumlah kab/kota "
                    "tidak menghitung kegiatan usulan provinsi (tanpa kab/kota). Rp/km (semua) = Σ alokasi ÷ Σ "
                    "panjang jalan termasuk alokasi jembatan (rumus deck hal. 26, meski judulnya menyebut tanpa "
                    "jembatan); Rp/km (jalan) = hanya kegiatan dengan panjang jalan > 0. Tematik dikelompokkan "
                    "menurut teks sebelum ' - '; label tematik 2023-2024 berbeda skema dengan 2025-2026."),
    })


@app.get("/api/usulan-inpres/{usulan_id}/geometry")
def usulan_inpres_geometry(usulan_id: int):
    return _fetch_usulan_geometry(usulan_id)


_BPS_API_BASE = "https://webapi.bps.go.id/v1/api/list"


def _dalam_angka_domain_code(kode_wilayah: int, jenis_wilayah: str) -> str:
    """Format domain BPS Web API: provinsi = 2 digit kode + '00', kabupaten/
    kota = 4 digit kode_kabupaten apa adanya."""
    return f"{kode_wilayah:02d}00" if jenis_wilayah == "PROVINSI" else f"{kode_wilayah:04d}"


def _dalam_angka_fresh_url(pub_id: str, domain_code: str) -> Optional[str]:
    """Regenerasi link download.php?f=<token> segar dari pub_id lewat BPS
    Web API -- token yang tersimpan di dalam_angka_publikasi.url_publikasi
    BISA KEDALUWARSA (lihat schema_dalam_angka_publikasi.sql), jadi selalu
    diregenerasi live tiap kali endpoint ini dipanggil, bukan andalkan
    cache. Butuh BPS_API_KEY di .env -- return None kalau key tidak ada
    atau request gagal (caller fallback ke url_publikasi tersimpan)."""
    key = os.getenv("BPS_API_KEY")
    if not key:
        return None
    try:
        r = requests.get(_BPS_API_BASE, params={
            "model": "publication", "lang": "ind", "domain": domain_code,
            "id": pub_id, "key": key,
        }, timeout=15)
        r.raise_for_status()
        data = r.json()
        items = data.get("data", [])
        items = items[1] if len(items) > 1 else []
        # BPS Web API tidak benar-benar memfilter berdasarkan param "id" --
        # ia balikin listing default domain tsb (terbaru dulu), jadi
        # items[0] bisa jadi publikasi lain sama sekali (mis. PDRB, bukan
        # Dalam Angka). Cocokkan eksplisit ke pub_id yang diminta.
        for item in items:
            if str(item.get("pub_id")) == str(pub_id):
                return item.get("pdf")
        return None
    except (requests.RequestException, ValueError, KeyError, IndexError):
        return None


@app.get("/api/usulan-inpres/{usulan_id}/dalam-angka")
def usulan_inpres_dalam_angka(usulan_id: int):
    """Link publikasi resmi BPS "<Kabupaten/Kota> Dalam Angka <tahun>" utk
    kabupaten/kota usulan ini -- diisi scripts/sync_dalam_angka_bps_api.py
    (BELUM cakupan nasional penuh per 24 Jul 2026, cuma provinsi/kab yang
    sudah disinkron -- "tersedia": false kalau belum ada baris utk kab ini,
    bukan error). Dipakai tombol preview PDF di panel detail usulan."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT provinsi, kabupaten_kota FROM usulan_inpres WHERE id = %s",
            (usulan_id,),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Usulan tidak ditemukan")

        cur.execute(
            "SELECT kode_kabupaten FROM wilayah_mapping "
            "WHERE provinsi_sitia = %s AND kabupaten_kota_sitia = %s",
            (row["provinsi"], row["kabupaten_kota"]),
        )
        kab = cur.fetchone()
        if not kab:
            return {"tersedia": False, "keterangan": "Kabupaten/kota usulan ini belum "
                    "terpetakan ke kode BPS (wilayah_mapping)."}
        kode_kab = kab["kode_kabupaten"]

        cur.execute(
            "SELECT tahun, judul, pub_id, url_publikasi FROM dalam_angka_publikasi "
            "WHERE kode_wilayah = %s ORDER BY tahun DESC",
            (kode_kab,),
        )
        pubs = cur.fetchall()

    if not pubs:
        return {"tersedia": False, "kode_kabupaten": kode_kab,
                "keterangan": "Belum ada link Dalam Angka tersinkron utk kabupaten/kota "
                "ini -- jalankan scripts/sync_dalam_angka_bps_api.py."}

    domain_code = _dalam_angka_domain_code(kode_kab, "KABUPATEN_KOTA")
    hasil = []
    for p in pubs:
        url = _dalam_angka_fresh_url(p["pub_id"], domain_code) or p["url_publikasi"]
        hasil.append({"tahun": p["tahun"], "judul": p["judul"], "url": url})

    return {"tersedia": True, "kode_kabupaten": kode_kab, "publikasi": hasil}


@app.get("/api/dalam-angka/list")
def dalam_angka_list(q: str = "", jenis: str = ""):
    """Daftar seluruh publikasi "Dalam Angka" (provinsi + kabupaten/kota)
    yang sudah tersinkron (scripts/sync_dalam_angka_bps_api.py), dikelompokkan
    per wilayah dengan daftar tahun tersedia. Dipakai panel topbar "Dalam
    Angka" (list + pencarian nama wilayah). Mengembalikan url_publikasi
    TERSIMPAN apa adanya (bukan diregenerasi live) supaya daftar ratusan
    wilayah tetap cepat dimuat -- link segar per baris diambil on-demand
    lewat /api/dalam-angka/preview saat tombol Pratinjau diklik."""
    jenis = jenis.upper() if jenis else ""
    if jenis and jenis not in ("PROVINSI", "KABUPATEN_KOTA"):
        raise HTTPException(400, "jenis harus PROVINSI atau KABUPATEN_KOTA")

    sql = ("SELECT kode_wilayah, jenis_wilayah, nama_wilayah, tahun, pub_id, "
           "judul, url_publikasi FROM dalam_angka_publikasi WHERE 1=1")
    params: list = []
    if q:
        sql += " AND nama_wilayah ILIKE %s"
        params.append(f"%{q}%")
    if jenis:
        sql += " AND jenis_wilayah = %s"
        params.append(jenis)
    sql += " ORDER BY nama_wilayah, tahun DESC"

    with db_cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    wilayah: dict = {}
    for r in rows:
        key = (r["jenis_wilayah"], r["kode_wilayah"])
        entry = wilayah.setdefault(key, {
            "kode_wilayah": r["kode_wilayah"],
            "jenis_wilayah": r["jenis_wilayah"],
            "nama_wilayah": r["nama_wilayah"],
            "publikasi": [],
        })
        entry["publikasi"].append({
            "tahun": r["tahun"], "judul": r["judul"], "pub_id": r["pub_id"],
            "url": r["url_publikasi"],
        })

    return sorted(wilayah.values(), key=lambda w: (w["nama_wilayah"], -w["publikasi"][0]["tahun"]))


@app.get("/api/dalam-angka/preview")
def dalam_angka_preview(kode_wilayah: int, jenis_wilayah: str, tahun: int):
    """Regenerasi satu link "Dalam Angka" segar on-demand (dipanggil saat
    tombol Pratinjau/Tab Baru diklik di panel list), bukan untuk seluruh
    daftar sekaligus -- lihat catatan performa di dalam_angka_list()."""
    jenis_wilayah = jenis_wilayah.upper()
    with db_cursor() as cur:
        cur.execute(
            "SELECT pub_id, judul, url_publikasi FROM dalam_angka_publikasi "
            "WHERE kode_wilayah = %s AND jenis_wilayah = %s AND tahun = %s",
            (kode_wilayah, jenis_wilayah, tahun),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Publikasi tidak ditemukan")

    domain_code = _dalam_angka_domain_code(kode_wilayah, jenis_wilayah)
    url = _dalam_angka_fresh_url(row["pub_id"], domain_code) or row["url_publikasi"]
    return {"judul": row["judul"], "url": url}


# User-Agent "browser-like" wajib -- webapi.bps.go.id/download.php ada di
# belakang WAF anti-bot (cookie sesi "TS...", pola khas Imperva/F5 ASM) yang
# menolak (403, atau malah hang/timeout tanpa respons) request dgn UA default
# requests/curl, tapi meloloskan UA browser biasa -- dikonfirmasi manual 24
# Jul 2026 (curl UA default -> 403 instan; UA "Mozilla/5.0" -> 200 + PDF).
_BPS_DOWNLOAD_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


@app.get("/api/dalam-angka/pdf")
def dalam_angka_pdf(kode_wilayah: int, jenis_wilayah: str, tahun: int):
    """Proxy PDF "Dalam Angka" lewat backend (bukan iframe langsung ke
    webapi.bps.go.id) -- iframe cross-origin ke link BPS kena WAF anti-bot
    tsb secara tidak konsisten (kadang lolos kadang tidak, tergantung
    Referer/fingerprint browser saat itu terhadap WAF-nya, di luar kendali
    kita); server-side fetch dgn _BPS_DOWNLOAD_UA sudah terbukti selalu
    lolos, jadi klien cukup embed URL same-origin ini, tidak pernah bicara
    langsung ke BPS. Lihat static/js/utils.js openPdfPreviewModal()."""
    jenis_wilayah = jenis_wilayah.upper()
    with db_cursor() as cur:
        cur.execute(
            "SELECT pub_id, url_publikasi FROM dalam_angka_publikasi "
            "WHERE kode_wilayah = %s AND jenis_wilayah = %s AND tahun = %s",
            (kode_wilayah, jenis_wilayah, tahun),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Publikasi tidak ditemukan")

    domain_code = _dalam_angka_domain_code(kode_wilayah, jenis_wilayah)
    url = _dalam_angka_fresh_url(row["pub_id"], domain_code) or row["url_publikasi"]
    try:
        r = requests.get(url, headers={"User-Agent": _BPS_DOWNLOAD_UA}, timeout=30, stream=True)
        r.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(502, f"Gagal mengambil PDF dari BPS: {e}")
    return StreamingResponse(r.iter_content(chunk_size=65536), media_type="application/pdf")


# Tab "Data per Subjek" di panel Dalam Angka -- jelajah data tabel dinamis
# BPS Web API per kategori/subjek/variabel (terpisah dari katalog publikasi
# PDF di atas). Restart server bersihkan cache -- pola sama dgn
# _map_layer_geojson_cache/_npr_kelas_cache. UA browser dipakai konsisten
# di semua panggilan (bukan cuma download.php) -- dikonfirmasi manual 24 Jul
# 2026 endpoint model=list JUGA bisa kena "Perimeter WAF Block" tanpa UA,
# meski _dalam_angka_fresh_url() di atas (model=publication) kebetulan lolos
# tanpa UA -- tidak diandalkan utk endpoint baru ini.
_bps_subjek_cache: dict = {}


def _bps_api_get(model: str, **params) -> Optional[dict]:
    key = os.getenv("BPS_API_KEY")
    if not key:
        return None
    params = {"model": model, "key": key, **params}
    try:
        r = requests.get(_BPS_API_BASE, params=params,
                          headers={"User-Agent": _BPS_DOWNLOAD_UA}, timeout=20)
        r.raise_for_status()
        data = r.json()
    except (requests.RequestException, ValueError):
        return None
    if data.get("status") != "OK":
        return None
    return data


def _bps_api_list_all(model: str, **params) -> list:
    """Kumpulkan semua halaman model=list (subcat/subject/var/th) jadi satu
    list flat -- endpoint ini page-nya kecil (puluhan item), aman diagregasi
    sekali panggil daripada bikin frontend urus paging BPS sendiri."""
    out: list = []
    page = 1
    while True:
        data = _bps_api_get(model, page=page, **params)
        if not data:
            break
        payload = data.get("data", [])
        if len(payload) < 2:
            break
        meta, items = payload[0], payload[1]
        out.extend(items)
        if page >= meta.get("pages", 1):
            break
        page += 1
    return out


def _bps_subjek_cached(cache_key: tuple, builder) -> list:
    if cache_key not in _bps_subjek_cache:
        _bps_subjek_cache[cache_key] = builder()
    return _bps_subjek_cache[cache_key]


_BPS_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _bps_clean_wilayah_label(label: Optional[str]) -> tuple:
    """vervar.label BPS suka dibungkus <b>...</b> utk baris level provinsi
    saat 1 variabel mencampur provinsi & kab/kota sekaligus (indikasi
    hierarki visual dari portal BPS sendiri, mis. var Angka Harapan Hidup,
    546 wilayah) -- dipetakan jadi flag is_provinsi drpd ditampilkan mentah
    (escapeHtml() di frontend bikin tag-nya kelihatan literal sbg teks,
    bukan dirender sbg bold)."""
    if not label:
        return "", False
    is_provinsi = bool(re.search(r"<b>", label, re.IGNORECASE))
    return _BPS_HTML_TAG_RE.sub("", label).strip(), is_provinsi


@app.get("/api/bps-subjek/subcat")
def bps_subjek_subcat():
    """Kategori subjek BPS (Sosial-Kependudukan, Ekonomi-Perdagangan, dst) --
    level teratas navigasi tab "Data per Subjek"."""
    if not os.getenv("BPS_API_KEY"):
        raise HTTPException(503, "BPS_API_KEY belum dikonfigurasi di .env")
    return _bps_subjek_cached(("subcat",),
                               lambda: _bps_api_list_all("subcat", lang="ind", domain="0000"))


@app.get("/api/bps-subjek/subject")
def bps_subjek_subject(subcat: int):
    return _bps_subjek_cached(("subject", subcat),
                               lambda: _bps_api_list_all("subject", lang="ind", domain="0000", subcat=subcat))


@app.get("/api/bps-subjek/var")
def bps_subjek_var(subject: int):
    return _bps_subjek_cached(("var", subject),
                               lambda: _bps_api_list_all("var", lang="ind", domain="0000", subject=subject))


@app.get("/api/bps-subjek/{var_id}/tahun")
def bps_subjek_tahun(var_id: int):
    return _bps_subjek_cached(("th", var_id),
                               lambda: _bps_api_list_all("th", domain="0000", var=var_id))


@app.get("/api/bps-subjek/{var_id}/turvar")
def bps_subjek_turvar(var_id: int):
    """Kategori turunan (turvar) variabel ini, kalau ada -- mis. Perkotaan/
    Perdesaan/Perkotaan+Perdesaan utk variabel kemiskinan P0/P1/P2. List
    kosong berarti variabel ini tak punya sub-kategori sama sekali (frontend
    sembunyikan dropdown-nya, turvar dianggap 0 di /data). HANYA bergantung
    pada var (dikonfirmasi manual: tidak butuh th)."""
    return _bps_subjek_cached(("turvar", var_id),
                               lambda: _bps_api_list_all("turvar", domain="0000", var=var_id))


@app.get("/api/bps-subjek/{var_id}/turth")
def bps_subjek_turth(var_id: int, th: int):
    """Periode turunan (turth) variabel ini utk 1 tahun tertentu, kalau ada --
    mis. Semester 1 (Maret)/Semester 2 (September)/Tahunan utk variabel yg
    disurvei 2x setahun (Susenas). BEDA dari turvar: turth bergantung pada th
    yg dipilih, bisa jadi beda opsi antar tahun -- jadi selalu refetch tiap
    tahun berganti, bukan cuma sekali per var spt turvar."""
    return _bps_subjek_cached(("turth", var_id, th),
                               lambda: _bps_api_list_all("turth", domain="0000", var=var_id, th=th))


@app.get("/api/bps-subjek/{var_id}/data")
def bps_subjek_data(var_id: int, th: int, turvar: int = 0, turth: int = 0):
    """Nilai 1 variabel BPS utk 1 tahun (+ turvar/turth kalau berlaku), seluruh
    wilayah yg tersedia (granularitas ditentukan definisi variabel itu sendiri
    oleh BPS, bukan dipilih di sini). turvar/turth WAJIB dipilih dulu oleh
    caller lewat /turvar /turth kalau list-nya tidak kosong -- dibiarkan 0
    (default) kalau variabelnya memang tak punya dimensi itu. Kunci
    datacontent dikonfirmasi manual = f"{vervar_val}{var_id}{turvar}{th}
    {turth}" (var 128 IKK tanpa turvar/turth: "1100"+"128"+"0"+"125"+"0" =
    "110012801250"; var 503 Kemiskinan P1 dgn turvar=191 Perkotaan+Perdesaan,
    turth=61 Semester 1: "1100"+"503"+"191"+"125"+"61" = "110050319112561" --
    keduanya dites cocok 24 Jul 2026). vervar di-lookup per-key (bukan
    order-zip) krn vervar suka menyelipkan baris agregat "INDONESIA" tanpa
    entri datacontent-nya sendiri (39 vervar vs 38 datacontent utk var 128)."""
    if not os.getenv("BPS_API_KEY"):
        raise HTTPException(503, "BPS_API_KEY belum dikonfigurasi di .env")

    data = _bps_api_get("data", domain="0000", var=var_id, th=th)
    if not data:
        raise HTTPException(502, "Gagal mengambil data dari BPS Web API.")

    vervar = data.get("vervar") or []
    datacontent = data.get("datacontent") or {}
    if not vervar or not datacontent:
        raise HTTPException(502, "Data BPS kosong utk variabel/tahun ini.")

    var_meta = (data.get("var") or [{}])[0]
    tahun_meta = (data.get("tahun") or [{}])[0]
    rows = []
    for v in vervar:
        key = f"{v.get('val')}{var_id}{turvar}{th}{turth}"
        if key not in datacontent:
            continue
        label, is_provinsi = _bps_clean_wilayah_label(v.get("label"))
        rows.append({"kode_wilayah": v.get("val"), "wilayah": label,
                     "is_provinsi": is_provinsi, "nilai": datacontent[key]})
    if not rows:
        raise HTTPException(502, "Tidak ada wilayah yang cocok dgn data BPS -- "
                             "kombinasi turvar/turth mungkin tidak sesuai.")
    rows.sort(key=lambda r: r["wilayah"] or "")

    return {
        "var": var_meta.get("label"), "unit": var_meta.get("unit"),
        "tahun": tahun_meta.get("label"), "last_update": data.get("last_update"),
        "rows": rows,
    }


@app.get("/api/usulan-inpres/{usulan_id}/export/shp")
def usulan_inpres_export_shp(usulan_id: int):
    geojson = _fetch_usulan_geometry(usulan_id)

    with db_cursor() as cur:
        cur.execute(
            "SELECT nama_kegiatan, nama_ruas, kode_ruas, kabupaten_kota, provinsi, "
            "jenis_penanganan, panjang_ruas_km FROM usulan_inpres WHERE id = %s",
            (usulan_id,),
        )
        u = cur.fetchone()
    if not u:
        raise HTTPException(404, "Usulan tidak ditemukan")

    geometry = _geojson_line_to_shapely(geojson)

    gdf = gpd.GeoDataFrame(
        [{
            "nama": (u["nama_kegiatan"] or u["nama_ruas"] or "")[:80],
            "kode_ruas": u["kode_ruas"],
            "kab_kota": u["kabupaten_kota"],
            "provinsi": u["provinsi"],
            "penanganan": u["jenis_penanganan"],
            "panjang_km": u["panjang_ruas_km"],
            "geometry": geometry,
        }],
        geometry="geometry",
        crs="EPSG:4326",
    )

    with TemporaryDirectory() as tmp:
        shp_path = Path(tmp) / "usulan_inpres.shp"
        gdf.to_file(shp_path, driver="ESRI Shapefile", engine="pyogrio")

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in Path(tmp).glob("usulan_inpres.*"):
                zf.write(f, arcname=f.name)
        zip_buffer.seek(0)
        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename=usulan_inpres_{usulan_id}_shp.zip"},
        )


_CHAT_LOG_SCHEMA_PATH = Path(__file__).resolve().parent / "scripts" / "schema_chat_log.sql"
_CHAT_LOG_RETENSI_HARI = 180
_chat_log_siap = False


def _catat_chat_log(pengguna, peran, pertanyaan, meta=None, actions=None, galat=None):
    """Satu baris chat_log per pertanyaan (scripts/schema_chat_log.sql).
    Kegagalan mencatat TIDAK boleh menggagalkan jawaban chat -- diredam
    dan cukup dicetak ke log server. Return id baris atau None."""
    global _chat_log_siap
    meta = meta or {}
    try:
        with db_cursor() as cur:
            if not _chat_log_siap:
                cur.execute(_CHAT_LOG_SCHEMA_PATH.read_text(encoding="utf-8"))
                _chat_log_siap = True
            cur.execute(
                "INSERT INTO chat_log (pengguna, peran, pertanyaan, provider, model, cadangan, gagal_sebelumnya, "
                "durasi_detik, token_masuk, token_keluar, tools, sql_dijalankan, dataset_ids, galat, "
                "catatan, direvisi, sql_galat, tingkat_model, token_cache_baca, token_cache_tulis, "
                "biaya_usd, pencarian_web, versi_prompt) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s) "
                "RETURNING id",
                (
                    pengguna, peran, (pertanyaan or "")[:4000], meta.get("provider"), meta.get("model"),
                    meta.get("cadangan"), json.dumps(meta.get("gagal_sebelumnya") or []),
                    meta.get("durasi_detik"), meta.get("token_masuk"), meta.get("token_keluar"),
                    meta.get("tools") or [], meta.get("sql") or [],
                    [a["argumen"]["dataset_id"] for a in (actions or [])
                     if a.get("nama") == "dataset_tersedia" and (a.get("argumen") or {}).get("dataset_id")],
                    galat,
                    meta.get("catatan") or [], meta.get("direvisi"), meta.get("sql_galat") or [],
                    meta.get("tingkat_model"), meta.get("token_cache_baca"), meta.get("token_cache_tulis"),
                    meta.get("biaya_usd"), meta.get("pencarian_web"), meta.get("versi_prompt"),
                ),
            )
            return cur.fetchone()["id"]
    except Exception as e:
        print(f"  [chat] gagal mencatat chat_log: {e}")
        return None


@app.on_event("startup")
async def _bersihkan_chat_log_lama():
    """Retensi chat_log (disk staging terbatas). Diredam bila tabel belum ada."""
    try:
        with db_cursor() as cur:
            cur.execute("SELECT to_regclass('public.chat_log') AS t")
            ada = bool(cur.fetchone()["t"])
        if ada:
            # kolom baru (mis. biaya_usd utk cek kuota) sudah ada sebelum pertanyaan pertama. Transaksi
            # SENDIRI yg singkat: ALTER TABLE memegang kunci eksklusif chat_log sampai commit -- jangan
            # sampai ikut tertahan selama DELETE retensi di bawah (worker lain menunggu).
            with db_cursor() as cur:
                cur.execute(_CHAT_LOG_SCHEMA_PATH.read_text(encoding="utf-8"))
            with db_cursor() as cur:
                cur.execute("DELETE FROM chat_log WHERE waktu < now() - make_interval(days => %s)",
                            (_CHAT_LOG_RETENSI_HARI,))
    except Exception as e:
        print(f"  [chat] retensi chat_log dilewati: {e}")


def _periksa_kuota_chat(pengguna, peran):
    """Kuota harian (perkiraan USD) & pertanyaan per menit dari chat_log -- 429 bila
    terlampaui (chat_kuota). Tanpa login (dev lokal) tidak dibatasi; DB bermasalah
    -> chat tetap jalan (kuota bukan alasan mematikan asisten)."""
    if not pengguna:
        return
    try:
        with db_cursor() as cur:
            cur.execute("SELECT to_regclass('public.chat_log') AS t")
            if not cur.fetchone()["t"]:
                return
            pakai = chat_kuota.pemakaian(cur, pengguna)
    except Exception as e:
        print(f"  [chat] cek kuota dilewati: {e}")
        return
    chat_kuota.periksa(pakai, peran)


@app.get("/api/chat/kuota")
def chat_kuota_saya(request: Request):
    """Pemakaian asisten hari ini vs batas peran pengguna yg login (utk ditampilkan UI)."""
    ident = _resolve_identity(request) or {}
    peran = getattr(request.state, "role", None)
    pakai = {"biaya_hari_ini": 0.0, "per_menit": 0}
    if ident.get("username"):
        try:
            with db_cursor() as cur:
                pakai = chat_kuota.pemakaian(cur, ident["username"])
        except Exception as e:
            print(f"  [chat] baca kuota gagal: {e}")
    return {"peran": peran, "biaya_hari_ini_usd": round(pakai["biaya_hari_ini"], 4),
            "batas_harian_usd": chat_kuota.batas_harian_usd(peran) or None,
            "batas_per_menit": chat_kuota.batas_per_menit(peran) or None,
            "catatan": "perkiraan biaya dari daftar harga publik, bukan tagihan resmi"}


@app.get("/api/chat/biaya")
def chat_biaya(request: Request, hari: int = 30):
    """Rekap biaya perkiraan asisten per hari x pengguna x model (admin saja), dari chat_log."""
    _require_admin(request)
    hari = max(1, min(int(hari), 180))
    with db_cursor() as cur:
        cur.execute(
            "SELECT (waktu AT TIME ZONE 'Asia/Jakarta')::date AS tanggal, pengguna, peran, provider, model, "
            "tingkat_model, COUNT(*) AS pertanyaan, COALESCE(SUM(biaya_usd), 0) AS biaya_usd, "
            "COALESCE(SUM(token_masuk), 0) AS token_masuk, COALESCE(SUM(token_cache_baca), 0) AS token_cache_baca, "
            "COALESCE(SUM(token_keluar), 0) AS token_keluar, COALESCE(SUM(pencarian_web), 0) AS pencarian_web, "
            "COUNT(*) FILTER (WHERE galat IS NOT NULL) AS galat "
            "FROM chat_log WHERE waktu >= now() - make_interval(days => %s) "
            "GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY 1 DESC, biaya_usd DESC",
            (hari,),
        )
        baris = cur.fetchall()
    total = sum(float(r["biaya_usd"] or 0) for r in baris)
    masuk = sum(int(r["token_masuk"] or 0) for r in baris)
    cache = sum(int(r["token_cache_baca"] or 0) for r in baris)
    return {"hari": hari, "total_biaya_usd": round(total, 4),
            "porsi_token_dari_cache": round(cache / masuk, 3) if masuk else None,
            "catatan": "perkiraan dari daftar harga publik (chat_kuota.py), bukan tagihan resmi",
            "baris": jsonable_encoder(baris)}


def _siapkan_chat(payload: ChatRequest, request: Request) -> dict:
    """Bagian permintaan chat yg butuh `request` (identitas, peran, lampiran) -- dijalankan
    di thread permintaan, sebelum jawaban disusun (sinkron atau sbg tugas latar)."""
    if not payload.messages:
        raise HTTPException(400, "Tidak ada pesan")
    pilihan = (payload.provider or "").strip().lower()
    if pilihan in ("", "otomatis"):
        provider = None
    elif pilihan in chat_providers.PILIHAN_PROVIDER:
        provider = chat_providers.PILIHAN_PROVIDER[pilihan]
    else:
        raise HTTPException(400, f"Pilihan model tidak dikenal: {payload.provider}")
    ident = _resolve_identity(request) or {}
    # Lampiran (chat_unggahan.py): frontend hanya mengirim id; deskripsi & hak akses
    # disusun di server dari registri, hanya utk lampiran milik pengguna ini.
    context = dict(payload.context or {})
    ids_lampiran = context.pop("lampiran", None) or []
    tabel_boleh, pdf_boleh = set(), set()
    if ids_lampiran:
        try:
            desk, tabel_boleh, pdf_boleh = chat_unggahan.deskripsi(
                [str(i) for i in ids_lampiran if isinstance(i, (str, int))], ident.get("username"))
        except Exception as e:
            print(f"  [chat] gagal memuat lampiran: {e}")
            desk = []
        if desk:
            context["lampiran_pengguna"] = {"cara_pakai": chat_unggahan.CARA_PAKAI, "berkas": desk}
    return {"messages": payload.messages, "context": context or None, "pengguna": ident.get("username"),
            "peran": getattr(request.state, "role", None), "tabel_boleh": tabel_boleh, "pdf_boleh": pdf_boleh,
            "provider": provider,
            "pertanyaan": next((m.text for m in reversed(payload.messages) if m.role == "user"), "")}


def _jawab_chat(siap: dict) -> dict:
    """Susun jawaban + catat chat_log. Aman dipanggil dari thread lain (tidak menyentuh
    `request`); contextvar lampiran diatur di sini, di thread yg menjawab."""
    pengguna, peran, pertanyaan = siap["pengguna"], siap["peran"], siap["pertanyaan"]
    chat_providers.atur_lampiran(siap["tabel_boleh"], siap["pdf_boleh"])
    try:
        reply, actions, meta = chat_providers._call_chat(siap["messages"], siap["context"], pengguna, peran,
                                                        hanya_provider=siap.get("provider"))
    except HTTPException as e:
        # biaya percobaan yg gagal/dihentikan tetap dihitung kuota harian (chat_kuota.pemakaian)
        _catat_chat_log(pengguna, peran, pertanyaan, meta={"biaya_usd": chat_providers.biaya_pertanyaan_gagal()},
                        galat=str(e.detail)[:4000])
        raise
    log_id = _catat_chat_log(pengguna, peran, pertanyaan, meta, actions)
    # Ke frontend cukup yg perlu ditampilkan; daftar tool/SQL lengkap ada di chat_log.
    tampil = {k: meta.get(k) for k in ("provider", "model", "cadangan", "gagal_sebelumnya",
                                       "durasi_detik", "token_masuk", "token_keluar", "tingkat_model",
                                       "token_cache_baca", "token_cache_tulis")}
    tampil["direvisi"] = bool(meta.get("direvisi"))  # Tahap 3: jawaban diperiksa & diperbaiki otomatis
    tampil["chat_log_id"] = log_id
    # Memori langkah (tool/SQL/cuplikan hasil): disimpan frontend di pesan & dikirim
    # balik di riwayat supaya pertanyaan lanjutan bisa meneruskan, bukan menebak.
    return {"reply": reply, "actions": actions, "meta": tampil, "memori": meta.get("memori") or ""}


@app.post("/api/chat")
def chat(payload: ChatRequest, request: Request):
    """Versi sinkron (satu permintaan sampai jawaban jadi): dipakai scripts/uji_chat.py &
    klien skrip. UI memakai POST /api/chat/tugas (tugas latar + langkah langsung)."""
    siap = _siapkan_chat(payload, request)
    _periksa_kuota_chat(siap["pengguna"], siap["peran"])
    with chat_kuota.slot_serentak(siap["pengguna"] or "-"):
        return _jawab_chat(siap)


@app.post("/api/chat/tugas")
def chat_tugas_mulai(payload: ChatRequest, request: Request):
    """Mulai pertanyaan sbg tugas latar (chat_tugas.py): kembali seketika dgn tugas_id;
    status & langkah dibaca lewat GET /api/chat/tugas/{id}. Kuota & slot serentak
    diperiksa DI SINI supaya penolakan langsung terlihat."""
    siap = _siapkan_chat(payload, request)
    _periksa_kuota_chat(siap["pengguna"], siap["peran"])
    kunci_slot = siap["pengguna"] or "-"
    chat_kuota.ambil_slot(kunci_slot)
    try:
        tugas = chat_tugas.buat(siap["pengguna"], siap["pertanyaan"])
    except Exception:
        chat_kuota.lepas_slot(kunci_slot)
        raise

    def kerja(t):
        chat_providers._PROGRES.set(t.langkah)
        chat_providers._CEK_BATAL.set(t.dibatalkan)
        t.langkah("Memahami pertanyaan")
        try:
            return jsonable_encoder(_jawab_chat(siap))
        except chat_providers._Dibatalkan:  # mis. berhenti di luar loop provider
            raise HTTPException(499, "Dihentikan oleh pengguna.")

    chat_tugas.jalankan(tugas, kerja, saat_selesai=lambda: chat_kuota.lepas_slot(kunci_slot))
    return {"tugas_id": tugas.id}


@app.get("/api/chat/tugas/{tugas_id}")
def chat_tugas_status(tugas_id: str, request: Request, sejak: int = 0):
    """Status tugas (berjalan/selesai/galat/dibatalkan) + langkah baru sejak `sejak`;
    hasil berisi jawaban lengkap saat selesai. Hanya pemilik tugas."""
    status = chat_tugas.baca(tugas_id, (_resolve_identity(request) or {}).get("username"), sejak)
    if not status:
        raise HTTPException(404, "Tugas tidak ditemukan atau sudah kedaluwarsa")
    return status


@app.post("/api/chat/tugas/{tugas_id}/batal")
def chat_tugas_batal(tugas_id: str, request: Request):
    ok = chat_tugas.batalkan(tugas_id, (_resolve_identity(request) or {}).get("username"))
    return {"dibatalkan": ok}


@app.post("/api/chat/unggah")
async def chat_unggah(request: Request, files: List[UploadFile] = File(...)):
    """Lampiran chat: SHP (.zip atau .shp+.dbf+.shx+.prj sekaligus), GeoJSON/KML/KMZ/GPKG,
    Excel/CSV, PDF. Tabel & spasial dimuat ke skema unggahan_chat, PDF diekstrak teksnya;
    asisten membacanya bila id-nya dikirim di context.lampiran. Lihat chat_unggahan.py."""
    ident = _resolve_identity(request) or {}
    berkas = []
    total = 0
    for f in files[:30]:
        isi = await f.read()
        total += len(isi)
        if total > chat_unggahan.MAKS_BYTE_TOTAL:
            raise HTTPException(413, f"Total unggahan melebihi {chat_unggahan.MAKS_BYTE_TOTAL // (1024 * 1024)} MB")
        berkas.append((f.filename or "berkas", isi))
    if not berkas:
        raise HTTPException(400, "Tidak ada berkas")
    try:
        hasil = await run_in_threadpool(chat_unggahan.proses, berkas, ident.get("username"))
    except chat_unggahan.GalatUnggahan as e:
        raise HTTPException(400, str(e))
    return {"lampiran": hasil}


@app.delete("/api/chat/unggah/{file_id}")
def chat_unggah_hapus(file_id: str, request: Request):
    ident = _resolve_identity(request) or {}
    if not chat_unggahan.hapus(file_id, ident.get("username")):
        raise HTTPException(404, "Lampiran tidak ditemukan")
    return {"ok": True}


class ChatUmpanBalik(BaseModel):
    chat_log_id: int
    nilai: int  # 1 = 👍, -1 = 👎, 0 = batal
    komentar: Optional[str] = None
    jawaban: Optional[str] = None  # teks jawaban, hanya disimpan utk 👎


@app.post("/api/chat/umpan-balik")
def chat_umpan_balik(payload: ChatUmpanBalik, request: Request):
    """👍/👎 pada satu jawaban chat (Tahap 4b): bahan scripts/belajar_catatan_chat.py.
    Hanya pengguna yg bertanya yg bisa menilai baris chat_log-nya."""
    if payload.nilai not in (-1, 0, 1):
        raise HTTPException(400, "nilai harus -1, 0, atau 1")
    ident = _resolve_identity(request) or {}
    buruk = payload.nilai == -1
    with db_cursor() as cur:
        cur.execute(
            "UPDATE chat_log SET nilai = %s, komentar = %s, jawaban_dinilai = %s "
            "WHERE id = %s AND pengguna IS NOT DISTINCT FROM %s",
            (payload.nilai or None, (payload.komentar or "")[:2000] or None if buruk else None,
             (payload.jawaban or "")[:8000] or None if buruk else None,
             payload.chat_log_id, ident.get("username")),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Jawaban tidak ditemukan")
    return {"ok": True}


@app.get("/api/chat/provider-pilihan")
def chat_provider_pilihan():
    """Pilihan model utk panel chat (Otomatis/Claude/DeepSeek) + mana yg API key-nya
    diisi. Tanpa memanggil provider (gratis); status saldo ada di status-provider (admin)."""
    return {"pilihan": chat_providers.pilihan_provider()}


@app.get("/api/chat/status-provider")
def chat_status_provider(request: Request, paksa: bool = False):
    """Status tiap provider LLM yg key-nya diisi (ok / alasan gagal, mis.
    "saldo/kredit habis"), urut sesuai prioritas chat. Admin saja; di-cache
    5 menit kecuali paksa=1 (tiap uji = 1 permintaan kecil berbayar)."""
    _require_admin(request)
    return chat_providers.status_provider(paksa)


# Hasil analisis chat ("dataset", lihat chat_dataset.py): pratinjau tabel,
# data grafik, GeoJSON peta, dan unduhan -- dibaca langsung dari dataset
# lengkap di server, bukan dari pratinjau terbatas yang diterima model.
def _chat_dataset_atau_404(dataset_id: str):
    ds = chat_dataset.muat(dataset_id)
    if not ds:
        raise HTTPException(404, "Dataset tidak ditemukan atau sudah kedaluwarsa (disimpan 7 hari)")
    return ds


@app.get("/api/chat/dataset/{dataset_id}")
def chat_dataset_rows(dataset_id: str, limit: int = Query(100, ge=1, le=5000), offset: int = Query(0, ge=0)):
    ds = _chat_dataset_atau_404(dataset_id)
    geo = chat_dataset.deteksi_geometri(ds)
    keep = chat_dataset._kolom_tampil(ds)
    return {
        "id": ds["id"], "judul": ds["judul"], "sql": ds.get("sql", ""), "dibuat": ds.get("dibuat"),
        "total": len(ds["rows"]), "terpotong": ds.get("terpotong", False),
        "columns": [ds["columns"][i] for i in keep],
        "rows": [[r[i] for i in keep] for r in ds["rows"][offset:offset + limit]],
        "berlokasi": bool(geo["kolom_geometri"] or geo["kolom_lat"]),
    }


@app.get("/api/chat/dataset/{dataset_id}/geojson")
def chat_dataset_geojson(dataset_id: str, kolom_geometri: str = "", kolom_lat: str = "", kolom_lon: str = ""):
    ds = _chat_dataset_atau_404(dataset_id)
    return chat_dataset.ke_geojson(ds, kolom_geometri or None, kolom_lat or None, kolom_lon or None)


@app.get("/api/chat/dataset/{dataset_id}/export")
def chat_dataset_export(dataset_id: str, format: str = "xlsx"):
    ds = _chat_dataset_atau_404(dataset_id)
    if format == "shp":
        try:
            konten = chat_keluaran.buat_shp_zip(ds["judul"], [(ds, ds["judul"])])
        except ValueError as e:
            raise HTTPException(400, str(e))
        nama = chat_dataset._nama_berkas(ds["judul"], "zip")
        return Response(konten, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{nama}"'})
    fn = {"xlsx": chat_dataset.ekspor_xlsx, "csv": chat_dataset.ekspor_csv, "geojson": chat_dataset.ekspor_geojson}.get(format)
    if not fn:
        raise HTTPException(400, "format harus xlsx, csv, geojson, atau shp")
    konten, media, nama = fn(ds)
    return Response(konten, media_type=media, headers={"Content-Disposition": f'attachment; filename="{nama}"'})


@app.get("/api/chat/file/{file_id}")
def chat_file(file_id: str, inline: bool = False):
    """Berkas buatan asisten (laporan docx/pdf/md, gambar grafik png, Excel). inline=1 utk
    pratinjau gambar/PDF di browser; selain itu diunduh."""
    hasil = chat_dataset.muat_file(file_id)
    if not hasil:
        raise HTTPException(404, "Berkas tidak ditemukan atau sudah kedaluwarsa (disimpan 7 hari)")
    konten, nama, mime = hasil
    cara = "inline" if inline and mime.split(";")[0] in ("image/png", "application/pdf") else "attachment"
    return Response(konten, media_type=mime, headers={"Content-Disposition": f'{cara}; filename="{nama}"',
                                                      "X-Content-Type-Options": "nosniff"})


# --- Skor "Urgensitas Penanganan Pelabuhan" (Laut) -- DRAF Fase 1, dari
# "Kerangka berpikir lAUT (1).pptx" (docs/Requierment/). Lingkup: 5 dari 7
# parameter kerangka (Tingkat Utilitas #1 & Kondisi Kerusakan #2 BELUM ADA
# DATA, di luar cakupan ini -- lihat docs/kajian_implementasi_skor_urgensi_
# pelabuhan_laut.md). Data pendukung (jarak sehirarki, penduduk radius,
# klasifikasi 3TP, ruas IJD terdekat) di-PRECOMPUTE oleh
# scripts/spatial_join_pelabuhan_urgensi.py ke kolom pelabuhan_daerah --
# scorer di bawah ini HANYA baca kolom, TANPA query spasial live (pola sama
# alasan performa dgn koridor_radius_50m IJD).
#
# BOBOT ANTAR-PARAMETER DI BAWAH INI PLACEHOLDER SAMA RATA (20% x 5) --
# pptx sumber TIDAK menyebutkan bobot resmi. Belum dikonfirmasi pemilik
# kaidah (lihat docs/checklist_implementasi_skor_urgensi_pelabuhan.md
# §"Keputusan/konfirmasi tertunda") -- SKOR TOTAL di endpoint2 ini BUKAN
# angka resmi, cuma draf kerja. Ganti PELABUHAN_URGENSI_BOBOT begitu
# dikonfirmasi, tidak perlu ubah struktur kode lain.
PELABUHAN_URGENSI_PARAM = ["kedekatan", "tiga_tp", "kawasan_strategis", "penduduk", "akses"]
PELABUHAN_URGENSI_LABEL = {
    "kedekatan": "Kedekatan dengan Pelabuhan Lain",
    "tiga_tp": "Klasifikasi Wilayah 3TP (kategorikal)",
    "kawasan_strategis": "Dukungan Kawasan Strategis (RIPN saja)",
    "penduduk": "Jumlah Penduduk dalam Radius",
    "akses": "Kemudahan Akses (via ruas usulan IJD terdekat)",
}
PELABUHAN_URGENSI_BOBOT = {p: 1.0 / len(PELABUHAN_URGENSI_PARAM) for p in PELABUHAN_URGENSI_PARAM}

# Ambang "sudah terlayani -> skor 0" parameter Kedekatan (slide 3 pptx
# sumber) -- SENGAJA beda angka dari radius parameter Penduduk/Akses
# (PENDUDUK_RADIUS_KM di spatial_join_pelabuhan_urgensi.py, 93/60/40) --
# lihat catatan ambiguitas di kajian §1, belum dikonfirmasi mana yang benar.
PELABUHAN_AMBANG_KEDEKATAN_KM = {"PP": 93, "PR": 37, "PL": 10}
# Radius parameter #6 Jumlah Penduduk -- SAMA PERSIS dgn PENDUDUK_RADIUS_KM
# di scripts/spatial_join_pelabuhan_urgensi.py (dipakai saat precompute
# penduduk_radius_total/_wilayah_json); disalin ke sini HANYA utk label
# tampilan (kolom "Radius Penduduk (km)" di preview/export), tidak dipakai
# utk hitung ulang apa pun -- nilai sesungguhnya sudah di kolom DB.
PENDUDUK_RADIUS_KM = {"PP": 93, "PR": 60, "PL": 40}


def _pelabuhan_urgensi_bulk_ctx():
    """Batch min-max per hirarki_kode utk parameter yang relatif (bukan
    tier tetap): #3 jarak (hanya yg >= ambang), #6 penduduk, #7 % mantap &
    lebar jalan dari ruas terdekat. Satu query per bentuk, dipakai ulang
    di semua baris -- pola sama _ijd_score_bulk_rows (batch, bukan per
    baris)."""
    ctx = {"jarak": {}, "penduduk": {}, "lebar": {}, "pct_mantap": {}}
    with db_cursor() as cur:
        cur.execute(
            """
            SELECT hirarki_kode,
                   min(jarak_sehirarki_terdekat_km) FILTER (
                       WHERE jarak_sehirarki_terdekat_km >= (
                           CASE hirarki_kode WHEN 'PP' THEN 93 WHEN 'PR' THEN 37 WHEN 'PL' THEN 10 END)
                   ) AS jarak_min,
                   max(jarak_sehirarki_terdekat_km) AS jarak_max,
                   min(penduduk_radius_total) AS pend_min, max(penduduk_radius_total) AS pend_max,
                   min(ruas_ijd_lebar_jalan_m) AS lebar_min, max(ruas_ijd_lebar_jalan_m) AS lebar_max
            FROM pelabuhan_daerah WHERE hirarki_kode IS NOT NULL GROUP BY 1
            """
        )
        for r in cur.fetchall():
            hk = r["hirarki_kode"]
            ctx["jarak"][hk] = (r["jarak_min"], r["jarak_max"])
            ctx["penduduk"][hk] = (r["pend_min"], r["pend_max"])
            ctx["lebar"][hk] = (r["lebar_min"], r["lebar_max"])
        cur.execute(
            """
            SELECT hirarki_kode, min(pm) AS pm_min, max(pm) AS pm_max
            FROM (
                SELECT hirarki_kode,
                       (COALESCE(ruas_ijd_kondisi_baik_km, 0) + COALESCE(ruas_ijd_kondisi_sedang_km, 0))
                       / NULLIF(COALESCE(ruas_ijd_kondisi_baik_km, 0) + COALESCE(ruas_ijd_kondisi_sedang_km, 0)
                                + COALESCE(ruas_ijd_kondisi_ringan_km, 0) + COALESCE(ruas_ijd_kondisi_berat_km, 0), 0)
                       * 100 AS pm
                FROM pelabuhan_daerah
                WHERE hirarki_kode IS NOT NULL AND ruas_ijd_terdekat_id IS NOT NULL
            ) x
            WHERE pm IS NOT NULL GROUP BY 1
            """
        )
        for r in cur.fetchall():
            ctx["pct_mantap"][r["hirarki_kode"]] = (r["pm_min"], r["pm_max"])
    return ctx


def _skala_minmax(nilai, lo, hi, maks=10.0):
    if nilai is None or lo is None or hi is None:
        return None
    if hi <= lo:
        return maks  # semua pelabuhan pembanding sama nilainya -> beri skor maksimum, hindari div-by-zero
    return round((float(nilai) - float(lo)) / (float(hi) - float(lo)) * maks, 2)


def _pelabuhan_score_kedekatan(row, ctx):
    hk, jarak = row["hirarki_kode"], row["jarak_sehirarki_terdekat_km"]
    if hk is None or jarak is None:
        return {"tersedia": False, "skor_0_10": None, "nilai_mentah": {},
                 "keterangan": "Tanpa koordinat, atau tidak ada pelabuhan sehirarki lain untuk dibandingkan"}
    jarak = float(jarak)
    ambang = PELABUHAN_AMBANG_KEDEKATAN_KM.get(hk)
    # Rentang min-max per hirarki: min = jarak terkecil di antara pelabuhan yang >= ambang,
    # max = jarak terbesar -- skor = (jarak - min) / (max - min) x 10 (rentang dibagi 10),
    # makin jauh makin tinggi. Ikut dikirim di nilai_mentah supaya dasar skornya bisa diperiksa.
    lo, hi = ctx["jarak"].get(hk, (None, None))
    rentang = {"min_km": float(lo) if lo is not None else None, "max_km": float(hi) if hi is not None else None}
    if ambang is not None and jarak < ambang:
        return {"tersedia": True, "skor_0_10": 0.0,
                "nilai_mentah": {"jarak_km": jarak, "ambang_km": ambang,
                                  "pelabuhan_terdekat": row["pelabuhan_sehirarki_terdekat_nama"], **rentang},
                "keterangan": f"Di bawah ambang {ambang}km ({hk}) -> dianggap sudah terlayani pelabuhan sehirarki terdekat"}
    skor = _skala_minmax(jarak, lo, hi, 10.0)
    return {"tersedia": skor is not None, "skor_0_10": skor,
            "nilai_mentah": {"jarak_km": jarak, "pelabuhan_terdekat": row["pelabuhan_sehirarki_terdekat_nama"], **rentang},
            "keterangan": (f"Min-max thd pelabuhan {hk} lain yang di atas ambang {ambang}km"
                            if skor is not None else "Data pembanding hirarki tidak cukup")}


_PELABUHAN_3TP_SKOR = {"Bukan 3TP": 0.0, "Wilayah Perbatasan": 5.0, "Wilayah 3T": 8.0, "Wilayah 3TP": 10.0}


def _pelabuhan_score_3tp(row, ctx):
    kat = row["klasifikasi_3tp_kategori"]
    if kat is None:
        return {"tersedia": False, "skor_0_10": None, "nilai_mentah": {}, "keterangan": "Kabupaten pelabuhan tidak diketahui"}
    return {"tersedia": True, "skor_0_10": _PELABUHAN_3TP_SKOR[kat],
            "nilai_mentah": {"kategori": kat, "program": row["klasifikasi_3tp_program_json"]},
            "keterangan": "Versi kategorikal per-kabupaten -- BUKAN versi jarak ke wilayah 3T/perbatasan penuh (Fase 2)"}


def _pelabuhan_score_kawasan_strategis(row, ctx):
    ripn = row["ripn"]
    if ripn is None:
        return {"tersedia": False, "skor_0_10": None, "nilai_mentah": {}, "keterangan": "Data RIPN kosong"}
    skor = 5.0 if str(ripn).strip().lower() == "ya" else 0.0
    return {"tersedia": True, "skor_0_10": skor, "nilai_mentah": {"ripn": ripn, "psn": None},
            "keterangan": "RIPN saja (skala 0-5 dari 0-10 kerangka penuh) -- status PSN belum ada sumber datanya (tersedia_psn=false)"}


def _pelabuhan_score_penduduk(row, ctx):
    hk, total = row["hirarki_kode"], row["penduduk_radius_total"]
    if hk is None or total is None:
        return {"tersedia": False, "skor_0_10": None, "nilai_mentah": {},
                "keterangan": "Tanpa koordinat, atau tidak ada wilayah dalam radius"}
    lo, hi = ctx["penduduk"].get(hk, (None, None))
    skor = _skala_minmax(total, lo, hi, 10.0)
    return {"tersedia": skor is not None, "skor_0_10": skor,
            "nilai_mentah": {"penduduk_radius_total": total, "wilayah": row["penduduk_radius_wilayah_json"]},
            "keterangan": "Min-max thd pelabuhan lain di hirarki yang sama" if skor is not None else "Data pembanding hirarki tidak cukup"}


def _pelabuhan_score_akses(row, ctx):
    hk = row["hirarki_kode"]
    if row["ruas_ijd_terdekat_id"] is None:
        return {"tersedia": False, "skor_0_10": None, "nilai_mentah": {},
                "keterangan": ("Tidak ada ruas usulan IJD dalam radius -- cakupan Fase 1 terbatas ke ruas usulan "
                                "IJD, bukan seluruh jaringan jalan (versi cakupan-penuh ada di Fase 2)")}
    baik = float(row["ruas_ijd_kondisi_baik_km"] or 0)
    sedang = float(row["ruas_ijd_kondisi_sedang_km"] or 0)
    ringan = float(row["ruas_ijd_kondisi_ringan_km"] or 0)
    berat = float(row["ruas_ijd_kondisi_berat_km"] or 0)
    total_km = baik + sedang + ringan + berat
    pct_mantap = (baik + sedang) / total_km * 100 if total_km > 0 else None
    lo_pm, hi_pm = ctx["pct_mantap"].get(hk, (None, None))
    skor_kemantapan = _skala_minmax(pct_mantap, lo_pm, hi_pm, 5.0) if pct_mantap is not None else None
    lebar = row["ruas_ijd_lebar_jalan_m"]
    lo_l, hi_l = ctx["lebar"].get(hk, (None, None))
    skor_lebar = _skala_minmax(float(lebar), lo_l, hi_l, 5.0) if lebar is not None else None
    bagian = [s for s in (skor_kemantapan, skor_lebar) if s is not None]
    skor = round(sum(bagian), 2) if bagian else None
    return {"tersedia": skor is not None, "skor_0_10": skor,
            "nilai_mentah": {"ruas": row["ruas_ijd_terdekat_nama"], "jarak_ruas_km": row["ruas_ijd_terdekat_jarak_km"],
                              "pct_mantap": round(pct_mantap, 1) if pct_mantap is not None else None,
                              "lebar_jalan_m": lebar, "skor_kemantapan_0_5": skor_kemantapan, "skor_lebar_0_5": skor_lebar},
            "keterangan": "Kemantapan+lebar dari ruas IJD terdekat dalam radius (cakupan terbatas)"}


_PELABUHAN_URGENSI_SCORERS = {
    "kedekatan": _pelabuhan_score_kedekatan,
    "tiga_tp": _pelabuhan_score_3tp,
    "kawasan_strategis": _pelabuhan_score_kawasan_strategis,
    "penduduk": _pelabuhan_score_penduduk,
    "akses": _pelabuhan_score_akses,
}


def _compute_pelabuhan_urgensi_score(row, ctx):
    komponen = {}
    bobot_tersedia = 0.0
    tertimbang = 0.0
    for p in PELABUHAN_URGENSI_PARAM:
        hasil = _PELABUHAN_URGENSI_SCORERS[p](row, ctx)
        komponen[p] = {"label": PELABUHAN_URGENSI_LABEL[p], **hasil}
        if hasil["tersedia"]:
            bobot = PELABUHAN_URGENSI_BOBOT[p]
            bobot_tersedia += bobot
            tertimbang += (hasil["skor_0_10"] / 10.0) * bobot
    skor_100 = round(tertimbang / bobot_tersedia * 100, 2) if bobot_tersedia > 0 else None
    n_tersedia = sum(1 for p in PELABUHAN_URGENSI_PARAM if komponen[p]["tersedia"])
    return {
        "komponen": komponen,
        "skor_total_0_100": skor_100,
        "kelengkapan": f"{n_tersedia}/{len(PELABUHAN_URGENSI_PARAM)}",
        "catatan": ("DRAF -- bobot antar-parameter PLACEHOLDER sama rata (20% x 5), BELUM dikonfirmasi pemilik "
                    "kaidah. Skor Total dinormalisasi hanya dari komponen yang tersedia (bobot_tersedia), bukan "
                    "dipaksa 0 untuk yang kosong. Lingkup 5 dari 7 parameter kerangka (Utilitas & Kondisi "
                    "Kerusakan belum ada data)."),
    }


PELABUHAN_URGENSI_SELECT_COLS = """
    id, nama_pelabuhan, provinsi, kabupaten_kota, hirarki_pelabuhan, hirarki_kode,
    lat, lon, ripn, koordinat_sumber, koordinat_kembar_dengan,
    jarak_sehirarki_terdekat_km, pelabuhan_sehirarki_terdekat_nama,
    klasifikasi_3tp_kategori, klasifikasi_3tp_program_json,
    penduduk_radius_total, penduduk_radius_wilayah_json,
    ruas_ijd_terdekat_id, ruas_ijd_terdekat_nama, ruas_ijd_terdekat_jarak_km,
    ruas_ijd_kondisi_baik_km, ruas_ijd_kondisi_sedang_km, ruas_ijd_kondisi_ringan_km, ruas_ijd_kondisi_berat_km,
    ruas_ijd_lebar_jalan_m,
    jalan_terdekat_kode, jalan_terdekat_nama, jalan_terdekat_jaringan, jalan_terdekat_klasifikasi,
    jalan_terdekat_jarak_km
"""


@app.get("/api/pelabuhan/{pelabuhan_id}/urgensi-score")
def pelabuhan_urgensi_score(pelabuhan_id: int):
    with db_cursor() as cur:
        cur.execute(f"SELECT {PELABUHAN_URGENSI_SELECT_COLS} FROM pelabuhan_daerah WHERE id = %s", (pelabuhan_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Pelabuhan tidak ditemukan")
    if row["hirarki_kode"] is None:
        raise HTTPException(400, "Skor urgensi Fase 1 hanya berlaku utk pelabuhan laut hirarki PP/PR/PL")
    ctx = _pelabuhan_urgensi_bulk_ctx()
    hasil = _compute_pelabuhan_urgensi_score(row, ctx)
    return {"id": row["id"], "nama_pelabuhan": row["nama_pelabuhan"], "provinsi": row["provinsi"],
            "kabupaten_kota": row["kabupaten_kota"], "hirarki_pelabuhan": row["hirarki_pelabuhan"],
            "hirarki_kode": row["hirarki_kode"], "jalan_terdekat": _pelabuhan_jalan_terdekat(row), **hasil}


def _pelabuhan_urgensi_bulk_rows(provinsi: Optional[List[str]] = None):
    where = "WHERE hirarki_kode IS NOT NULL"
    params: list = []
    if provinsi:
        where += " AND provinsi = ANY(%s)"
        params.append(provinsi)
    with db_cursor() as cur:
        cur.execute(
            f"SELECT {PELABUHAN_URGENSI_SELECT_COLS} FROM pelabuhan_daerah {where} "
            "ORDER BY provinsi, kabupaten_kota, nama_pelabuhan",
            params,
        )
        rows = cur.fetchall()
    ctx = _pelabuhan_urgensi_bulk_ctx()
    return [{"row": row, "skor": _compute_pelabuhan_urgensi_score(row, ctx)} for row in rows]


def _pelabuhan_jalan_terdekat(r):
    """Ruas jalan terdekat DARI SEMUA JARINGAN (nasional/provinsi/tol/kab-kota; precompute
    scripts/spatial_join_pelabuhan_urgensi.py --hanya-jalan) + klasifikasi + nama jalan --
    untuk TAMPILAN. Skor Akses tetap memakai kondisi/lebar ruas usulan IJD (ruas_ijd_*)."""
    return {"kode_ruas": r["jalan_terdekat_kode"], "nama_jalan": r["jalan_terdekat_nama"],
            "jaringan": r["jalan_terdekat_jaringan"], "klasifikasi": r["jalan_terdekat_klasifikasi"],
            "jarak_km": r["jalan_terdekat_jarak_km"]}


def _pelabuhan_berkoordinat(r):
    return r["lat"] is not None and r["lon"] is not None


def _pelabuhan_ruas_jalan_label(r):
    """Label kolom "Ruas Jalan Terdekat": kode + nama bila ada. Sebagian besar ruas jalan kab/kota
    di sumber SHP tidak punya kode ruas (hanya nama), jadi kolom ini TIDAK boleh cuma kode --
    kalau cuma kode, ~170 pelabuhan yg ruas terdekatnya jalan kab/kota tampil kosong. Kosong
    karena tak ada koordinat / tak ada jalan dalam radius juga diberi alasan eksplisit."""
    if not _pelabuhan_berkoordinat(r):
        return "Koordinat pelabuhan tidak tersedia"
    if r["jalan_terdekat_jaringan"] is None:
        return "Tidak ada ruas jalan dalam radius ±55 km"
    kode, nama = r["jalan_terdekat_kode"], r["jalan_terdekat_nama"]
    if kode and nama:
        return f"{kode} – {nama}"
    if kode or nama:
        return kode or nama
    return f"Ruas jalan {r['jalan_terdekat_jaringan']} (tanpa kode/nama di sumber)"


def _pelabuhan_kedekatan_dasar(r, k):
    """Penjelasan singkat asal Skor Kedekatan (aturan: < ambang -> 0; >= ambang -> skala 0-10
    min-max per hirarki, makin jauh makin tinggi)."""
    kd = k["nilai_mentah"]
    if kd.get("jarak_km") is None:
        return ("Koordinat pelabuhan tidak tersedia" if not _pelabuhan_berkoordinat(r)
                else "Tidak ada pelabuhan sehirarki lain (berbeda lokasi) untuk dibandingkan")
    ambang = PELABUHAN_AMBANG_KEDEKATAN_KM.get(r["hirarki_kode"])
    if kd.get("ambang_km") is not None:
        return f"< ambang {ambang} km → 0"
    lo, hi = kd.get("min_km"), kd.get("max_km")
    if lo is None or hi is None:
        return "Data pembanding hirarki tidak cukup"
    fmt = lambda x: f"{x:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return (f"≥ ambang {ambang} km → ({fmt(kd['jarak_km'])} − {fmt(lo)}) / "
            f"({fmt(hi)} − {fmt(lo)}) × 10")


def _pelabuhan_urgensi_row_detail(r, s):
    """Baris ringkas + SELURUH nilai mentah per parameter (nama pelabuhan
    terdekat, ambang, program 3TP, wilayah tercakup penduduk, rincian
    kondisi jalan, dst) -- dipakai bareng oleh preview (tabel UI) dan
    export xlsx supaya kedua tempat selalu tampilkan detail yang sama,
    tidak ada yang "lebih ringkas" dari yang lain."""
    k = s["komponen"]
    kd = k["kedekatan"]["nilai_mentah"]
    tp = k["tiga_tp"]["nilai_mentah"]
    ks = k["kawasan_strategis"]["nilai_mentah"]
    pd = k["penduduk"]["nilai_mentah"]
    ak = k["akses"]["nilai_mentah"]
    wilayah = pd.get("wilayah") or []
    return {
        "id": r["id"], "nama_pelabuhan": r["nama_pelabuhan"], "provinsi": r["provinsi"],
        "kabupaten_kota": r["kabupaten_kota"], "hirarki_kode": r["hirarki_kode"],
        # koordinat hasil cocok nama ke layer peta (bukan dari xlsx sumber) ditandai, lihat
        # _isi_koordinat_dari_layer di scripts/spatial_join_pelabuhan_urgensi.py
        "koordinat_sumber": (r["koordinat_sumber"] if _pelabuhan_berkoordinat(r)
                             else "Tidak tersedia (sumber: \"Tidak input data\")"),
        # pelabuhan lain dgn lat/lon identik persis (duplikat/salin-tempel di xlsx sumber) --
        # sengaja TIDAK dihitung "terdekat" (spatial_join_pelabuhan_urgensi.py), perlu dicek di sumber
        "koordinat_kembar_dengan": r["koordinat_kembar_dengan"],
        "kedekatan_pelabuhan_terdekat": kd.get("pelabuhan_terdekat"),
        "kedekatan_jarak_km": kd.get("jarak_km"),
        "kedekatan_ambang_km": PELABUHAN_AMBANG_KEDEKATAN_KM.get(r["hirarki_kode"]),
        "kedekatan_min_km": kd.get("min_km"), "kedekatan_max_km": kd.get("max_km"),
        "kedekatan_dasar": _pelabuhan_kedekatan_dasar(r, k["kedekatan"]),
        "kedekatan_skor": k["kedekatan"]["skor_0_10"],
        "tiga_tp_kategori": tp.get("kategori"),
        "tiga_tp_program": "\n".join(tp.get("program") or []) if tp.get("program") else None,
        "tiga_tp_skor": k["tiga_tp"]["skor_0_10"],
        "ripn": ks.get("ripn"), "psn": ks.get("psn"),
        "kawasan_strategis_skor": k["kawasan_strategis"]["skor_0_10"],
        "penduduk_radius_km": PENDUDUK_RADIUS_KM.get(r["hirarki_kode"]),
        "penduduk_wilayah_tercakup": "\n".join(f"{w['nama']} : {w['penduduk']:,}".replace(",", ".") for w in wilayah) if wilayah else None,
        "penduduk_total": pd.get("penduduk_radius_total"),
        "penduduk_skor": k["penduduk"]["skor_0_10"],
        "jalan_ruas": _pelabuhan_ruas_jalan_label(r),
        "jalan_kode_ruas": r["jalan_terdekat_kode"], "jalan_nama": r["jalan_terdekat_nama"],
        "jalan_klasifikasi": r["jalan_terdekat_klasifikasi"], "jalan_jarak_km": r["jalan_terdekat_jarak_km"],
        "akses_kondisi_baik_km": r["ruas_ijd_kondisi_baik_km"], "akses_kondisi_sedang_km": r["ruas_ijd_kondisi_sedang_km"],
        "akses_kondisi_ringan_km": r["ruas_ijd_kondisi_ringan_km"], "akses_kondisi_berat_km": r["ruas_ijd_kondisi_berat_km"],
        "akses_pct_mantap": ak.get("pct_mantap"), "akses_lebar_jalan_m": ak.get("lebar_jalan_m"),
        "akses_skor_kemantapan": ak.get("skor_kemantapan_0_5"), "akses_skor_lebar": ak.get("skor_lebar_0_5"),
        "akses_skor": k["akses"]["skor_0_10"],
        "kelengkapan": s["kelengkapan"], "skor_total_0_100": s["skor_total_0_100"],
    }


@app.get("/api/pelabuhan/urgensi-score/preview")
def pelabuhan_urgensi_preview(provinsi: List[str] = Query(default=[])):
    hasil = _pelabuhan_urgensi_bulk_rows(provinsi or None)
    out = [_pelabuhan_urgensi_row_detail(h["row"], h["skor"]) for h in hasil]
    return {"rows": out,
            "catatan": ("Skor Urgensitas Penanganan Pelabuhan")}


PELABUHAN_URGENSI_EXPORT_KOLOM = [
    # (header, key di _pelabuhan_urgensi_row_detail)
    ("Nama Pelabuhan", "nama_pelabuhan"), ("Provinsi", "provinsi"), ("Kab/Kota", "kabupaten_kota"),
    ("Hirarki", "hirarki_kode"), ("Sumber Koordinat", "koordinat_sumber"),
    ("Koordinat Identik Dengan (cek duplikat di sumber)", "koordinat_kembar_dengan"),
    ("Pelabuhan Sehirarki Terdekat", "kedekatan_pelabuhan_terdekat"),
    ("Jarak ke Pelabuhan Terdekat (km)", "kedekatan_jarak_km"),
    ("Ambang \"Sudah Terlayani\" Hirarki Ini (km)", "kedekatan_ambang_km"),
    ("Jarak Min Hirarki (km, pelabuhan >= ambang)", "kedekatan_min_km"),
    ("Jarak Max Hirarki (km)", "kedekatan_max_km"),
    ("Dasar Skor Kedekatan", "kedekatan_dasar"),
    ("Skor Kedekatan (0-10)", "kedekatan_skor"),
    ("Klasifikasi 3TP (Kabupaten)", "tiga_tp_kategori"), ("Program/Status 3TP", "tiga_tp_program"),
    ("Skor 3TP (0-10)", "tiga_tp_skor"),
    ("RIPN", "ripn"), ("Status PSN (belum tersedia sumbernya)", "psn"),
    ("Skor Kawasan Strategis (0-5, RIPN saja)", "kawasan_strategis_skor"),
    ("Radius Penduduk (km)", "penduduk_radius_km"), ("Wilayah Tercakup (kab/kota atau kecamatan)", "penduduk_wilayah_tercakup"),
    ("Total Penduduk dalam Radius", "penduduk_total"), ("Skor Penduduk (0-10)", "penduduk_skor"),
    ("Ruas Jalan Terdekat", "jalan_ruas"), ("Kode Ruas", "jalan_kode_ruas"), ("Nama Jalan", "jalan_nama"),
    ("Klasifikasi Jalan", "jalan_klasifikasi"), ("Jarak ke Ruas Jalan (km)", "jalan_jarak_km"),
    # Skor Akses tetap dihitung dari kondisi & lebar RUAS USULAN IJD terdekat (satu-satunya sumber kondisi jalan)
    ("Kondisi Baik (km, ruas usulan IJD)", "akses_kondisi_baik_km"), ("Kondisi Sedang (km, ruas usulan IJD)", "akses_kondisi_sedang_km"),
    ("Kondisi Ringan (km, ruas usulan IJD)", "akses_kondisi_ringan_km"), ("Kondisi Berat (km, ruas usulan IJD)", "akses_kondisi_berat_km"),
    ("% Mantap (ruas usulan IJD)", "akses_pct_mantap"), ("Lebar Jalan (m, ruas usulan IJD)", "akses_lebar_jalan_m"),
    ("Skor Kemantapan (0-5)", "akses_skor_kemantapan"), ("Skor Lebar Jalan (0-5)", "akses_skor_lebar"),
    ("Skor Akses (0-10)", "akses_skor"),
    ("Kelengkapan Data (dari 5 parameter)", "kelengkapan"),
    ("Skor Total Urgensi (0-100, bobot PLACEHOLDER -- belum resmi)", "skor_total_0_100"),
]


@app.get("/api/pelabuhan/urgensi-score/export/xlsx")
def pelabuhan_urgensi_export_xlsx(provinsi: List[str] = Query(default=[])):
    from openpyxl.styles import Alignment, Font, PatternFill

    hasil = _pelabuhan_urgensi_bulk_rows(provinsi or None)
    baris = [_pelabuhan_urgensi_row_detail(h["row"], h["skor"]) for h in hasil]

    headers = ["No"] + [h for h, _ in PELABUHAN_URGENSI_EXPORT_KOLOM]

    # Kolom yang isinya daftar multi-baris ("Nama : Angka" per baris, lihat
    # _pelabuhan_urgensi_row_detail) -- perlu wrap_text + kolom lebih lebar
    # + tinggi baris menyesuaikan, supaya rinciannya kebaca utuh di Excel
    # (bukan satu baris panjang terpotong).
    KOLOM_MULTI_BARIS = {"tiga_tp_program", "penduduk_wilayah_tercakup"}
    kolom_index = {key: i for i, (_, key) in enumerate(PELABUHAN_URGENSI_EXPORT_KOLOM, start=2)}  # +1 utk "No"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Urgensi Pelabuhan"
    ws.append(headers)

    wrap = Alignment(horizontal="left", vertical="top", wrap_text=True)
    for i, d in enumerate(baris, start=1):
        nilai = dict(d)
        if nilai.get("akses_ruas") is None:
            nilai["akses_ruas"] = "Tidak ada dalam radius"
        row_idx = i + 1
        ws.append([i] + [nilai.get(key) for _, key in PELABUHAN_URGENSI_EXPORT_KOLOM])
        maks_baris = 1
        for key in KOLOM_MULTI_BARIS:
            v = nilai.get(key)
            if v:
                ws.cell(row=row_idx, column=kolom_index[key]).alignment = wrap
                maks_baris = max(maks_baris, min(v.count("\n") + 1, 12))
        if maks_baris > 1:
            ws.row_dimensions[row_idx].height = 14 * maks_baris

    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = Font(bold=True, size=10)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.fill = PatternFill("solid", fgColor="F2F2F2")
    ws.freeze_panes = "A2"
    ws.row_dimensions[1].height = 45
    for col in range(1, len(headers) + 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = 16
    for key in KOLOM_MULTI_BARIS:
        ws.column_dimensions[openpyxl.utils.get_column_letter(kolom_index[key])].width = 34

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f"urgensi_pelabuhan_draf_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


class NoCacheStaticFiles(StaticFiles):
    """StaticFiles tanpa Cache-Control membuat browser memakai caching
    heuristik: js/css lama bisa terus dipakai setelah file berubah (tanpa
    build step tidak ada cache-busting hash). no-cache = browser tetap
    menyimpan file tapi selalu revalidasi ETag (304 bila tidak berubah)."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/", NoCacheStaticFiles(directory=str(STATIC_DIR), html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", 8000)),
        reload=True,
    )
