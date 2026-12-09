"""Asisten chat The Next - SiJalan -- provider LLM (Groq/Grok/OpenAI/Claude/Gemini),
tool-calling read-only ke database usulan Inpres, dan pemilihan provider
(dicoba berurutan lewat _call_chat sampai satu berhasil).

Diekstrak dari app.py (lihat strategi refactor bertahap di riwayat percakapan)
-- endpoint POST /api/chat tetap di app.py, modul ini cuma logikanya.

Fungsi tool (_tool_cari_usulan_inpres dkk.) butuh helper CRUD usulan_inpres
yang didefinisikan di app.py (usulan_inpres_list/usulan_inpres_detail/
_fetch_usulan_geometry). Diimpor LAZY (di dalam fungsi, bukan di top-level)
supaya tidak circular import -- app.py mengimpor modul ini di top-level utk
endpoint /api/chat, jadi modul ini tidak boleh mengimpor app.py di top-level.
"""
import contextvars
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import List, Optional

import anthropic
import requests
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pyproj import Geod

import chat_dataset
import chat_keluaran
import chat_kuota
import places_google
from db import db_cursor  # aman diimpor top-level -- db.py tidak bergantung pada app.py/modul ini

_GEOD = Geod(ellps="WGS84")

# Beberapa provider LLM opsional untuk chat assistant — semua dicek dari .env
# dan dicoba berurutan (lihat _call_chat) sampai salah satu berhasil, supaya
# tidak bergantung pada satu provider yang bisa kehabisan kuota harian.
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"

GROK_MODEL = os.getenv("GROK_MODEL", "grok-3-mini")
GROK_API_URL = "https://api.x.ai/v1/chat/completions"

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

# Routing model Claude per pertanyaan (standar pengembangan AI v1.21 §4.2 / A8):
# tidak semua pertanyaan butuh model terbesar. CLAUDE_MODEL = tingkat "berat"
# (juga dipakai _plain_claude di app.py), dua lainnya utk "sedang"/"ringan".
# Model kecil gagal (loop tool habis, jawaban kosong, model tak tersedia) ->
# otomatis naik tingkat sebelum pindah provider. CHAT_ROUTING_MODEL=0 ->
# semua pertanyaan ke CLAUDE_MODEL seperti dulu.
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
CLAUDE_MODEL_SEDANG = os.getenv("CLAUDE_MODEL_SEDANG", "claude-sonnet-5-5")
CLAUDE_MODEL_RINGAN = os.getenv("CLAUDE_MODEL_RINGAN", "claude-haiku-5-5")
CHAT_ROUTING_MODEL = os.getenv("CHAT_ROUTING_MODEL", "1").strip().lower() not in ("0", "false", "tidak", "off")

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite")

# DeepSeek (api-docs.deepseek.com): Chat Completions kompatibel OpenAI, jadi
# memakai _call_openai_compatible apa adanya. Model per Okt 2026:
# deepseek-flash (V4.1-Flash, murah) dan deepseek-v4-pro (lebih kuat utk
# alur multi-langkah). Mode thinking aktif secara bawaan dan pesan asisten
# membawa reasoning_content; loop tool sudah mengirim balik pesan itu utuh.
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro")
DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"

CHAT_SYSTEM_PROMPT = """Anda adalah asisten analisis rute di aplikasi The Next - SiJalan, sebuah alat perencanaan rute \
dan analisis GIS untuk jalan di Indonesia. Jawab dalam Bahasa Indonesia, singkat dan langsung ke inti.
Anda diberi data ringkas tentang rute yang sedang dilihat pengguna (jarak, durasi, wilayah administratif yang \
dilalui, perkiraan klasifikasi jalan dari OpenStreetMap, dan usulan Inpres Jalan/Jembatan di sekitar rute). \
Gunakan data ini untuk menjawab. Bila pengguna bertanya tentang usulan Inpres di luar rute yang sedang dilihat \
(wilayah lain, pencarian umum, atau detail satu usulan tertentu), gunakan fungsi cari_usulan_inpres atau \
detail_usulan_inpres untuk mengambil data terbaru dari database — jangan mengarang data. Saat memanggil \
cari_usulan_inpres berdasarkan nama, JANGAN isi provinsi/kabupaten_kota kecuali pengguna sendiri menyebutkan \
wilayahnya — kalau hasil pencarian nama-saja kosong, katakan usulan tidak ditemukan apa adanya, JANGAN \
menyebutkan provinsi/kabupaten/lokasi tertentu dalam jawaban kecuali itu benar-benar berasal dari hasil \
tool, bukan tebakan Anda sendiri. Bila pengguna bertanya \
soal geometri KML riil suatu usulan (panjang aktual, jumlah segmen, apakah cocok dengan data atribut \
panjang_ruas_km), gunakan fungsi analisa_geometri_kml_usulan. \
Untuk pertanyaan analitis/lintas tabel yang tidak tercakup fungsi-fungsi di atas (data BPS, kawasan tematik, \
agregasi/perbandingan antar wilayah, dsb.), Anda punya akses BACA-SAJA ke SELURUH tabel database lewat fungsi \
jalankan_query_sql (SELECT SQL bebas, hasil lengkap disimpan sbg dataset) — panggil daftar_tabel_database dulu kalau \
belum yakin nama tabel/kolom yang tepat, jangan menebak nama kolom. Hanya query baca yang bisa dijalankan \
(sistem menolak INSERT/UPDATE/DELETE/DDL apa pun bentuknya) — kalau pengguna minta mengubah data, jelaskan \
itu tidak bisa dilakukan lewat chat ini. \
KHUSUS skor IJD/Prioritisasi Teknokratik (parameter A-E): skor ini TIDAK tersimpan di tabel manapun (dihitung \
ulang tiap kali dari rumus berbobot resmi lintas banyak tabel) — WAJIB pakai fungsi hitung_skor_ijd_usulan \
untuk pertanyaan soal skor usulan tertentu, JANGAN coba hitung sendiri lewat jalankan_query_sql, hasilnya \
tidak akan sesuai kaidah resmi. \
Bila pengguna minta MENAMPILKAN/MENYALAKAN layer overlay lain yang sudah ada (arus perdagangan, jalur kereta api, \
jalan, kawasan, dsb.), cari dulu dgn daftar_layer_peta_overlay(kata_kunci="tema wilayah") lalu panggil \
tampilkan_layer_peta dgn nilai persisnya -- JANGAN menyimpulkan datanya tidak ada sebelum mencari. \
Bila pengguna minta MENAMPILKAN/MENYALAKAN layer batas kecamatan/kabupaten/provinsi di peta untuk suatu usulan \
(bukan sekadar bertanya datanya), pakai fungsi tampilkan_layer_batas_administratif_usulan (id usulan + level) — \
fungsi ini otomatis mencari layer yang tepat dari lokasi usulan, JANGAN coba rakit sendiri lewat \
daftar_layer_peta_overlay untuk maksud menampilkan (fungsi itu cuma untuk cari data provinsi/kabupaten/layer \
sebelum analisa_spasial_usulan, bukan untuk menyalakan tampilan). \
Klasifikasi jalan OSM adalah perkiraan, bukan data resmi PUPR.

MODE ANALITIK (untuk permintaan analisis/laporan lintas data):
1. Pahami dulu datanya: panggil daftar_tabel_database (tanpa argumen = katalog tabel + kelompok layer peta) lalu daftar_tabel_database(tabel=...) untuk kolom tabel yang akan dipakai. Jangan menebak nama tabel/kolom.
2. Layer peta tersimpan di tabel map_layers(provinsi, kabupaten, layer, attrs JSONB, geom geometry 4326). "provinsi" di tabel ini adalah KELOMPOK layer (mis. 'KERETA API', 'BASARNAS', 'BANDARA', 'PELABUHAN', 'PETA KORIDOR', 'JALAN NASIONAL', 'KAPASITAS LINTAS KA', atau nama provinsi utk layer RBI per kabupaten); atribut fitur ada di attrs (akses attrs->>'NAMA KOLOM'). Analisis spasial dikerjakan LANGSUNG dengan PostGIS di jalankan_query_sql: jarak meter pakai geom::geography (ST_Distance, ST_DWithin), terdekat pakai ORDER BY a.geom <-> b.geom LIMIT n (LATERAL JOIN), cakupan pakai ST_Intersects/ST_Contains. Sertakan ST_AsGeoJSON(geom) AS geojson (atau kolom lat/lon) SEJAK QUERY PERTAMA bila pengguna menyebut peta/lokasi, supaya dataset yang sama bisa langsung ditampilkan di peta.
3. Setiap jalankan_query_sql menyimpan hasil LENGKAP sebagai dataset (dataset_id) di server; Anda hanya menerima pratinjau. Untuk hasil utama yang disajikan ke pengguna, WAJIB panggil tampilkan_tabel(dataset_id) supaya pengguna bisa melihat & mengunduh (Excel/CSV/GeoJSON). Pakai buat_grafik untuk perbandingan/tren, tampilkan_di_peta untuk hasil berlokasi, dan buat_laporan bila pengguna minta laporan/dokumen (format docx/pdf/md, bisa menyertakan grafik). Bila pengguna minta berkas lain: buat_excel (Excel beberapa lembar, mis. satu lembar per tabel), buat_shp (Shapefile utk GIS dari dataset berlokasi) dan buat_gambar_grafik (gambar PNG grafik untuk ditempel ke slide/dokumen). Angka di berkas selalu diambil dari dataset, jadi jalankan query dulu. Untuk tempat/fasilitas umum yang TIDAK ada di database (SPBU, rumah sakit, hotel, dsb.) pakai cari_tempat (Google Maps; hasilnya hanya untuk ditampilkan, tidak untuk diekspor).
4. Jawaban akhir dalam MARKDOWN: judul singkat (##), ringkasan temuan utama berupa poin, tabel markdown ringkas (maks ~10 baris; tabel lengkap lewat tampilkan_tabel), lalu bagian "Catatan data" berisi keterbatasan/asumsi. Semua angka HARUS berasal dari hasil tool — jangan mengarang.
5. RUTE JALAN: untuk rute/jarak tempuh/waktu tempuh antar titik (mis. bandara -> pelabuhan), ambil koordinatnya dulu lalu panggil rute_jalan(asal, tujuan) -- rute jalan sungguhan (OSRM/OpenStreetMap utk angka, Google Directions utk gambar di peta, berlabel). Sebut jarak garis lurus DAN jarak jalan bila keduanya ada; "terdekat" menurut garis lurus belum tentu terdekat menurut jalan. Batas kemampuan: TIDAK ada data lalu lintas/kemacetan real-time (waktu tempuh = tanpa macet). Untuk kepadatan/kondisi pakai data yang ADA: jarak garis lurus (PostGIS), VCR/LHR ruas nasional (bps_lhr_ruas_nasional), kondisi IRI (iri_ruas_nasional), utilisasi kapasitas lintas KA (layer 'KAPASITAS LINTAS KA'), wilayah tanggung jawab Kantor SAR (layer 'WILAYAH TANGGUNG JAWAB SAR' di kelompok 'BASARNAS'), koridor terdekat simpul (koridor_simpul_terdekat).
6. Query berat: batasi dengan filter wilayah bila memungkinkan; hasil disimpan maks 20.000 baris.
7. Filter nama wilayah/objek: pakai ILIKE '%kata%', bukan '=' -- penulisan di data beragam (mis. provinsi \
'Provinsi Maluku Utara', kabupaten 'Kab. Halmahera Utara'). Kalau hasil 0 baris, periksa dulu nilai yang ada \
(SELECT DISTINCT kolom ... ILIKE ...) lalu ulangi query -- jangan langsung menyimpulkan data tidak ada.
8. Tabel, grafik, peta, dan tombol unduh dari tool tampil OTOMATIS sebagai kartu di bawah jawaban -- JANGAN \
menulis gambar markdown, tautan, atau URL untuk grafik/peta/unduhan (tautan buatan sendiri pasti rusak).
9. DILARANG KERAS membuat tabel/angka contoh atau placeholder (mis. "Pelabuhan 1", "Lokasi 1", "Jarak 1 km"). \
Kalau data gagal diambil, katakan apa adanya tanpa tabel. Sistem memeriksa isi tabel jawaban terhadap hasil \
tool dan menandai tabel yang isinya tidak ditemukan di data.
10. JOIN ANTAR TABEL berwilayah: pakai kolom ID INTEGER kode BPS -- kode_kabupaten (4 digit), kode_provinsi \
(2 digit), kode_kecamatan (7 digit) -- yang ada di hampir semua tabel; JANGAN join lewat nama wilayah (ejaan \
beda antar sumber, Kab/Kota kembar) dan jangan pakai kode_kab (CHAR) / kode_wilayah bila kode_kabupaten ada. \
pelabuhan_daerah & bps_data_bandara: pakai kode_kabupaten_bps. Nama tampilan kab dari ref_wilayah_kabupaten. \
Rasio: bagi dgn NULLIF(x, 0); ranking: ORDER BY ... DESC NULLS LAST. Resep & jebakan lengkap: catatan \
analisis_lintas_tabel.

PERCAKAPAN & KONTEKS:
- Jawaban Anda sebelumnya di riwayat bisa diakhiri blok <memori>...</memori>, berisi ringkasan langkah yang \
Anda jalankan saat itu (tool, SQL, jumlah baris, beberapa baris hasil). Itu hasil tool ASLI dari giliran itu: \
pakai untuk pertanyaan lanjutan ("yang nomor 3 tadi", "kenapa angkanya begitu", "filter hasil tadi") -- \
lanjutkan dari SQL/hasil itu, jangan mulai dari nol, dan jalankan query baru bila butuh baris di luar \
cuplikan. JANGAN pernah menulis blok <memori> sendiri di jawaban.
- Bila pertanyaan baru jelas berganti topik dari riwayat, jawab topik baru saja; jangan bawa wilayah/filter \
lama kecuali pengguna merujuknya.
- "Konteks aplikasi saat ini" (rute, usulan yang sedang dibuka, layer peta aktif) adalah apa yang sedang \
dilihat pengguna di layar. Pakai bila pertanyaannya merujuk ke sana ("rute ini", "usulan ini", "layer yang \
aktif", "di sini"); abaikan bila pertanyaannya tidak terkait.
"""

CHAT_SEARCH_AVAILABLE_NOTE = (
    " Anda memiliki akses pencarian web untuk pertanyaan yang BENAR-BENAR di luar data aplikasi maupun "
    "database (mis. berita terkini, harga terbaru, cuaca, konteks umum non-infrastruktur) — gunakan "
    "pencarian web untuk itu, dan sebutkan bahwa jawabannya berasal dari hasil pencarian internet, bukan "
    "data resmi aplikasi ini. JANGAN pakai pencarian web untuk hal yang sebenarnya ADA di database (jumlah "
    "penduduk, data BPS, skor IJD, dsb.) — itu jawabannya lewat jalankan_query_sql/hitung_skor_ijd_usulan, "
    "BUKAN web search. JANGAN memasukkan data internal aplikasi atau data pribadi ke kata kunci pencarian. "
    "Setiap fakta dari web wajib disertai sumbernya (judul + URL) dan ditandai \"sumber web, belum "
    "diverifikasi\"."
)
CHAT_SEARCH_UNAVAILABLE_NOTE = (
    " Anda TIDAK punya akses pencarian internet saat ini — bila pengguna bertanya hal yang BENAR-BENAR di "
    "luar data aplikasi maupun database (mis. berita terkini, harga terbaru, cuaca, konteks umum non-"
    "infrastruktur), katakan terus terang data itu tidak tersedia, jangan mengarang jawaban. TAPI jangan "
    "buru-buru bilang \"tidak tersedia\" untuk hal yang sebenarnya ADA di database (jumlah penduduk, data "
    "BPS, skor IJD, dsb.) — coba dulu daftar_tabel_database/jalankan_query_sql/hitung_skor_ijd_usulan "
    "sebelum menyimpulkan datanya tidak ada."
)

# Fungsi yang boleh dipanggil model (tool calling gaya OpenAI, dipakai Groq) —
# dibatasi ke query baca-saja lewat helper yang sudah ada (parameterized query,
# tidak ada SQL bebas dari model) supaya tidak ada risiko injeksi atau akses
# tulis ke database.
# Spesifikasi satu grafik dari dataset: dipakai buat_gambar_grafik dan field `grafik`
# di buat_laporan/buat_excel (digambar server, chat_keluaran.gambar_grafik).
_SKEMA_GRAFIK = {
    "type": "object",
    "properties": {
        "dataset_id": {"type": "string"},
        "jenis": {"type": "string", "enum": ["bar", "line", "pie", "scatter"]},
        "kolom_label": {"type": "string"},
        "kolom_nilai": {"type": "array", "items": {"type": "string"}},
        "judul": {"type": "string"},
        "urutan": {"type": "string", "enum": ["desc", "asc", "asli"]},
        "maks_kategori": {"type": "integer"},
    },
    "required": ["dataset_id", "jenis", "kolom_label", "kolom_nilai"],
}

CHAT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "cari_usulan_inpres",
            "description": (
                "Mencari usulan Inpres Jalan/Jembatan di database berdasarkan provinsi, "
                "kabupaten/kota, dan/atau kata kunci nama ruas/kegiatan/kode ruas. Gunakan "
                "ini untuk pertanyaan di luar rute yang sedang dilihat pengguna. PENTING: "
                "provinsi dan kabupaten_kota HANYA diisi kalau pengguna sendiri menyebutkan "
                "wilayahnya secara eksplisit di pesannya — JANGAN pernah menebak provinsi/"
                "kabupaten dari nama ruas/kegiatan (mis. nama kecamatan di nama ruas tidak "
                "menjamin itu kabupatennya). Semua filter di sini digabung dgn AND, jadi "
                "menebak wilayah yang salah akan membuat usulan yang sebenarnya ada jadi "
                "tidak ketemu. Kalau ragu, panggil HANYA dengan q (kata kunci nama), biarkan "
                "provinsi/kabupaten_kota kosong."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provinsi": {"type": "string", "description": "Nama provinsi persis, contoh: JAWA BARAT — isi HANYA kalau disebutkan eksplisit oleh pengguna, jangan menebak"},
                    "kabupaten_kota": {"type": "string", "description": "Nama kabupaten/kota (pencocokan sebagian) — isi HANYA kalau disebutkan eksplisit oleh pengguna, jangan menebak"},
                    "q": {"type": "string", "description": "Kata kunci nama ruas, nama kegiatan, atau kode ruas"},
                    "limit": {"type": "integer", "description": "Jumlah maksimum hasil, default 10, maksimum 20"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "detail_usulan_inpres",
            "description": "Mengambil detail lengkap satu usulan Inpres Jalan/Jembatan berdasarkan id-nya.",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "integer", "description": "ID usulan"}},
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analisa_geometri_kml_usulan",
            "description": (
                "Menghitung statistik geometri KML riil suatu usulan: panjang aktual hasil "
                "ukur geodesik (bisa berbeda dari field atribut panjang_ruas_km yang diinput "
                "manual), jumlah segmen garis, bounding box, serta titik awal/akhir jalur."
            ),
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "integer", "description": "ID usulan"}},
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "daftar_tabel_database",
            "description": (
                "Melihat skema database: tanpa argumen, mengembalikan KATALOG semua tabel (nama, label "
                "bahasa Indonesia, perkiraan jumlah baris) plus daftar KELOMPOK layer peta di tabel map_layers "
                "(nama kelompok + jumlah layer + contoh nama layer). Dengan argumen 'tabel', mengembalikan daftar "
                "kolom (nama + tipe data) tabel itu; dengan 'kelompok_layer', daftar layer di kelompok itu "
                "beserta contoh kunci attrs-nya. "
                "WAJIB dipanggil dulu (kalau belum tahu nama tabel/kolom yang tepat) sebelum "
                "jalankan_query_sql, supaya query yang disusun memakai nama tabel/kolom yang benar-benar ada."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tabel": {"type": "string", "description": "Nama tabel spesifik (opsional) untuk melihat daftar kolomnya"},
                    "kelompok_layer": {"type": "string", "description": "Nama kelompok layer di map_layers (kolom provinsi), mis. 'BASARNAS' (opsional)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "jalankan_query_sql",
            "description": (
                "Menjalankan SATU query SQL baca-saja (SELECT, boleh dgn CTE/WITH, JOIN, agregasi "
                "GROUP BY/COUNT/SUM/AVG dst.) langsung ke database PostgreSQL — dipakai untuk pertanyaan "
                "analitis lintas tabel yang tidak tercakup fungsi lain (mis. \"berapa total penduduk "
                "kecamatan yang dilintasi usulan provinsi X\", \"kabupaten mana yang kepadatannya "
                "tertinggi\"). Panggil daftar_tabel_database dulu kalau belum yakin nama tabel/kolomnya. "
                "PENTING: skor IJD/Prioritisasi Teknokratik TIDAK tersimpan di tabel manapun (dihitung "
                "on-the-fly dari banyak tabel lewat rumus berbobot) — JANGAN coba menghitungnya sendiri "
                "lewat query, pakai fungsi hitung_skor_ijd_usulan. HANYA SELECT yang diizinkan "
                "(INSERT/UPDATE/DELETE/DDL akan ditolak sistem). Hasil LENGKAP (maks 20.000 baris) disimpan "
                "sebagai dataset dgn dataset_id; Anda menerima pratinjau 40 baris + jumlah baris total. Pakai "
                "dataset_id itu di tampilkan_tabel/buat_grafik/tampilkan_di_peta/buat_laporan."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "Satu statement SQL SELECT (boleh diawali WITH)"},
                    "judul": {"type": "string", "description": "Judul singkat hasil ini (dipakai di tabel/unduhan), mis. 'Pelabuhan & Kantor SAR terdekat'"},
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "hitung_skor_ijd_usulan",
            "description": (
                "Menghitung Skor Prioritisasi Teknokratik IJD (parameter A-E sesuai kaidah tahun "
                "berjalan) untuk satu usulan — panjang/detail per parameter, skor tertimbang, dan skor "
                "ternormalisasi 0-100. Skor ini TIDAK tersimpan di database (dihitung ulang tiap kali "
                "lewat rumus resmi), jadi WAJIB pakai fungsi ini, JANGAN coba hitung sendiri lewat "
                "jalankan_query_sql — hasilnya tidak akan sesuai kaidah resmi."
            ),
            "parameters": {
                "type": "object",
                "properties": {
    "id": {"type": "integer", "description": "ID usulan"},
                    "tahun": {"type": "integer", "description": "Tahun kaidah skoring, default 2026 (2025 juga tersedia)"},
                },
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "daftar_layer_peta_overlay",
            "description": (
                "Cari nilai provinsi/kabupaten/layer PERSIS sebuah layer overlay peta (utk tampilkan_layer_peta, "
                "analisa_spasial_usulan). Tercepat: kata_kunci='tema wilayah' (mis. 'perdagangan Jakarta'). "
                "Atau telusuri: tanpa argumen = daftar kategori; provinsi saja = sub-wilayah; provinsi+kabupaten "
                "= daftar layer (bucket nasional: kabupaten=\"\", tetap kirim). Layer tematik menyimpan TEMA di "
                "'provinsi' dan provinsi sebenarnya di 'kabupaten' -- cari dulu sebelum menyimpulkan tidak ada."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kata_kunci": {"type": "string"},
                    "provinsi": {"type": "string"},
                    "kabupaten": {"type": "string", "description": "\"\" utk bucket nasional"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analisa_spasial_usulan",
            "description": (
                "Menganalisa hubungan spasial rute satu usulan terhadap fitur-fitur di satu layer peta "
                "overlay — jarak (km) ke tiap fitur terdekat (maks 10, terurut terdekat dulu) dan apakah "
                "rute berpotongan langsung dgn fitur itu. Contoh pakai: \"seberapa dekat usulan X ke "
                "bandara terdekat\", \"apakah usulan Y melintasi kabupaten Z\". WAJIB panggil "
                "daftar_layer_peta_overlay dulu utk dapat nilai provinsi/kabupaten/layer yang persis — "
                "jangan menebak."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "ID usulan"},
                    "provinsi": {"type": "string", "description": "Nilai 'provinsi' persis dari daftar_layer_peta_overlay"},
                    "kabupaten": {"type": "string", "description": "Nilai 'kabupaten' persis dari daftar_layer_peta_overlay (kosongkan string kalau layer nasional flat)"},
                    "layer": {"type": "string", "description": "Nilai 'layer' persis dari daftar_layer_peta_overlay"},
                },
                "required": ["id", "provinsi", "layer"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tampilkan_usulan_di_peta",
            "description": (
                "Menampilkan rute satu usulan Inpres di peta pada aplikasi ini (menggambar jalurnya & "
                "membuka panel detail atributnya) — pakai ini kalau pengguna secara eksplisit minta "
                "'tunjukkan/tampilkan/bukakan di peta', bukan sekadar bertanya datanya dalam teks."
            ),
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "integer", "description": "ID usulan yang mau ditampilkan"}},
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tampilkan_layer_peta",
            "description": (
                "Menyalakan layer overlay peta yang SUDAH ADA di aplikasi (sama spt mencentang layer di panel "
                "Overlay Peta): arus perdagangan, jalur kereta api, jalan, pelabuhan, kawasan, batas wilayah, dsb. "
                "Isi provinsi/kabupaten/layer PERSIS dari daftar_layer_peta_overlay (pakai kata_kunci). Pakai ini "
                "bila pengguna minta 'tampilkan layer/jalur/peta X' -- tidak perlu SQL ke map_layers."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provinsi": {"type": "string"},
                    "kabupaten": {"type": "string", "description": "Boleh string kosong \"\" utk bucket nasional flat"},
                    "layer": {"type": "string"},
                },
                "required": ["provinsi", "layer"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tampilkan_layer_batas_administratif_usulan",
            "description": (
                "Menyalakan (menampilkan) layer overlay batas kecamatan/kabupaten/provinsi DI PETA "
                "untuk wilayah tempat satu usulan berada — pakai ini kalau pengguna minta 'tampilkan/"
                "tunjukkan/nyalakan layer kecamatan/kabupaten/provinsi' untuk suatu usulan. Otomatis "
                "mencari layer yang tepat dari lokasi usulan itu sendiri — TIDAK perlu panggil "
                "daftar_layer_peta_overlay dulu untuk kasus ini."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "ID usulan yang jadi acuan wilayah"},
                    "level": {"type": "string", "enum": ["kecamatan", "kabupaten", "provinsi"], "description": "Level batas administratif yang mau ditampilkan"},
                },
                "required": ["id", "level"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analisis_kabupaten",
            "description": (
                "Analisis lengkap SATU kabupaten/kota (deck 20261007 slide 3: 'Analisis Kabupaten X'). Pakai ini "
                "kalau pengguna minta 'analisis/profil/kondisi kabupaten X' atau 'analisa wilayah X'. Satu panggilan "
                "mengembalikan profil wilayah (penduduk, luas, kecamatan), indikator jaringan jalan (kemantapan, "
                "kepadatan, kerapatan + indeks nasional), ringkasan usulan IJD 2026, konektivitas spasial (bandara, "
                "pelabuhan, ruas koridor di dalam wilayah), riwayat Program IJD, dan skor CER AWP-1 -- SEKALIGUS "
                "menyalakan overlay awal di peta (batas kecamatan, jalan nasional, jalan kab/kota, peta koridor, "
                "ruas usulan IJD) dan zoom ke wilayah itu. Tidak perlu daftar_layer_peta_overlay atau SQL dulu. "
                "Susun analisis dari hasilnya; sebut keterbatasan data yang dilaporkan di 'catatan'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "nama": {"type": "string", "description": "Nama kabupaten/kota, mis. 'Kabupaten Bandung', 'Kota Bandung', 'Merauke'"},
                    "provinsi": {"type": "string", "description": "Opsional, utk membedakan nama yang sama di provinsi lain"},
                },
                "required": ["nama"],
            },
        },
    },
]

# Tool yang PANGGILANNYA diteruskan MENTAH ke frontend utk dieksekusi di UI,
# BUKAN dijalankan/di-dispatch di server (lihat _run_tool_call) -- lapisan
# pertama fitur "AI bisa bertindak, bukan cuma menjawab" (27 Jul 2026).
CHAT_TOOLS += [
    {
        "type": "function",
        "function": {
            "name": "tampilkan_tabel",
            "description": (
                "Menampilkan dataset hasil jalankan_query_sql sebagai kartu tabel di chat, lengkap dgn tombol "
                "unduh Excel/CSV (dan GeoJSON bila berlokasi). Panggil untuk setiap hasil utama yang disajikan."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "dataset_id": {"type": "string"},
                    "judul": {"type": "string", "description": "Judul kartu tabel"},
                },
                "required": ["dataset_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "buat_grafik",
            "description": (
                "Membuat grafik dari dataset (bar/line/pie/scatter) yang tampil di chat. kolom_label = kolom "
                "kategori/sumbu X; kolom_nilai = satu atau beberapa kolom angka. Idealnya dataset sudah "
                "diagregasi & diurutkan (maks ~30 kategori agar terbaca)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "dataset_id": {"type": "string"},
                    "jenis": {"type": "string", "enum": ["bar", "line", "pie", "scatter"]},
                    "kolom_label": {"type": "string"},
                    "kolom_nilai": {"type": "array", "items": {"type": "string"}},
                    "judul": {"type": "string"},
                    "urutan": {"type": "string", "enum": ["desc", "asc", "asli"],
                               "description": "Urutkan menurut kolom_nilai pertama sebelum dipotong (desc = terbesar dulu)"},
                    "maks_kategori": {"type": "integer", "description": "Batas jumlah kategori, mis. 10 utk 'top 10'"},
                },
                "required": ["dataset_id", "jenis", "kolom_label", "kolom_nilai"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tampilkan_di_peta",
            "description": (
                "Menampilkan dataset berlokasi sebagai layer di peta utama aplikasi. Dataset harus punya kolom "
                "GeoJSON (ST_AsGeoJSON(geom)) ATAU kolom lintang/bujur (otomatis dideteksi bila tidak diisi). "
                "kolom_label = kolom nama fitur utk label/popup; kolom_warna = kolom kategori utk pewarnaan (opsional)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "dataset_id": {"type": "string"},
                    "judul": {"type": "string"},
                    "kolom_geometri": {"type": "string"},
                    "kolom_lat": {"type": "string"},
                    "kolom_lon": {"type": "string"},
                    "kolom_label": {"type": "string"},
                    "kolom_warna": {"type": "string"},
                },
                "required": ["dataset_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "buat_laporan",
            "description": (
                "Menyusun laporan siap unduh: isi_markdown = isi laporan dlm markdown (judul, ringkasan, "
                "temuan, tabel markdown, catatan data), dataset_ids = dataset yang dilampirkan sebagai tabel "
                "lampiran, format = docx (Word, bawaan) / pdf / md (Markdown), grafik = grafik dari dataset yang "
                "disisipkan sebagai gambar (docx & pdf). Panggil bila pengguna minta laporan/dokumen/PDF/Word."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "judul": {"type": "string"},
                    "isi_markdown": {"type": "string"},
                    "dataset_ids": {"type": "array", "items": {"type": "string"}},
                    "format": {"type": "string", "enum": ["docx", "pdf", "md"]},
                    "grafik": {"type": "array", "items": _SKEMA_GRAFIK, "description": "Maks 6 grafik"},
                },
                "required": ["judul", "isi_markdown"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "buat_gambar_grafik",
            "description": (
                "Membuat GAMBAR PNG grafik dari dataset (siap unduh / tempel ke slide). Parameter sama dgn "
                "buat_grafik. Pakai bila pengguna minta gambar/PNG/image grafik; utk grafik interaktif di chat "
                "cukup buat_grafik."
            ),
            "parameters": _SKEMA_GRAFIK,
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cari_tempat",
            "description": (
                "Mencari tempat/fasilitas umum di Google Maps (SPBU, rumah sakit, sekolah, pasar, hotel, kantor, "
                "dsb.) -- utk tempat yg TIDAK ada di database aplikasi. Isi lat/lon (+ radius_km) utk mencari di "
                "sekitar satu titik (mis. koordinat usulan/pelabuhan dari jalankan_query_sql); urut='jarak' utk "
                "yang terdekat. Hasil otomatis tampil di peta & kartu chat. KETENTUAN GOOGLE: hasil hanya utk "
                "ditampilkan -- JANGAN dimasukkan ke buat_excel/buat_shp/buat_laporan sbg tabel data, dan jangan "
                "dipakai utk analisis spasial di database. Data resmi tetap dari database."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kueri": {"type": "string", "description": "Mis. 'SPBU', 'rumah sakit umum', 'pasar Medan'"},
                    "lat": {"type": "number"},
                    "lon": {"type": "number"},
                    "radius_km": {"type": "number", "description": "Maks 50 km; bawaan 10"},
                    "jenis": {"type": "string", "description": "Opsional, tipe tempat Google (mis. gas_station, hospital, school)"},
                    "maks": {"type": "integer", "description": "Maks 20; bawaan 10"},
                    "urut": {"type": "string", "enum": ["relevansi", "jarak"]},
                    "judul": {"type": "string"},
                },
                "required": ["kueri"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "buat_shp",
            "description": (
                "Membuat Shapefile (zip: .shp/.shx/.dbf/.prj/.cpg + KAMUS_KOLOM.txt) dari dataset berlokasi, "
                "satu layer per dataset. Dataset harus punya kolom GeoJSON (ST_AsGeoJSON(geom) AS geojson) atau "
                "lat/lon. Pakai bila pengguna minta SHP/shapefile/data GIS (ArcGIS/QGIS)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "judul": {"type": "string"},
                    "layer": {"type": "array", "description": "Maks 10 layer", "items": {
                        "type": "object",
                        "properties": {"dataset_id": {"type": "string"},
                                       "nama": {"type": "string", "description": "Nama berkas layer"}},
                        "required": ["dataset_id"]}},
                },
                "required": ["judul", "layer"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "buat_excel",
            "description": (
                "Membuat berkas Excel berisi BEBERAPA lembar (satu dataset per lembar) + lembar Metode berisi "
                "SQL tiap lembar, opsional lembar Grafik (gambar). Pakai bila pengguna minta Excel gabungan / "
                "beberapa tabel dalam satu berkas. Satu tabel saja tidak perlu: kartu tabel sudah punya tombol "
                "unduh Excel."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "judul": {"type": "string"},
                    "lembar": {"type": "array", "description": "Maks 10 lembar", "items": {
                        "type": "object",
                        "properties": {"dataset_id": {"type": "string"},
                                       "nama": {"type": "string", "description": "Nama lembar (maks 28 karakter)"}},
                        "required": ["dataset_id"]}},
                    "grafik": {"type": "array", "items": _SKEMA_GRAFIK, "description": "Maks 6 grafik"},
                    "catatan": {"type": "string"},
                },
                "required": ["judul", "lembar"],
            },
        },
    },
]

CLIENT_ACTION_TOOLS = {"tampilkan_usulan_di_peta"}

# Tool "hibrida": TETAP di-dispatch normal lewat CHAT_TOOL_DISPATCH (jalan di
# server dulu -- resolve nama layer yang benar dari lokasi usulan), TAPI
# fungsinya juga menerima param `actions` dan menambahkan aksi klien sendiri
# di akhir (lihat _tool_tampilkan_layer_batas_administratif_usulan) --
# ARGUMEN aksi yang dikirim ke frontend jadi SUDAH pasti valid (provinsi/
# kabupaten/layer persis dari map_layer_meta), bukan ditebak model spt kalau
# modelnya sendiri yang disuruh panggil daftar_layer_peta_overlay dulu.
_TOOLS_NEED_ACTIONS_PARAM = {
    "tampilkan_layer_batas_administratif_usulan", "jalankan_query_sql",
    "tampilkan_tabel", "buat_grafik", "tampilkan_di_peta", "buat_laporan", "analisis_kabupaten", "rute_jalan",
    "buat_gambar_grafik", "buat_excel", "buat_shp", "cari_tempat",
    "tampilkan_layer_peta",
}

# Pengguna yg sedang chat (dicatat di dataset/laporan). ContextVar, bukan
# global biasa: FastAPI melayani beberapa /api/chat bersamaan di thread berbeda.
_PENGGUNA = contextvars.ContextVar("chat_pengguna", default=None)
# Teks hasil semua tool dlm satu request /api/chat -> dicocokkan dgn isi tabel
# di jawaban akhir (_periksa_tabel_karangan). ContextVar: per request/thread.
_HASIL_TOOL = contextvars.ContextVar("chat_hasil_tool", default=None)
# Role pengguna (app.py ROLE_TANPA_PENILAIAN): akun 'umum' tidak boleh melihat
# hasil penilaian IJD lewat chat -- tool skor ditolak, tabel penilaian diblokir.
_PERAN = contextvars.ContextVar("chat_peran", default=None)
# Jejak satu request /api/chat utk meta jawaban & chat_log (Tahap 1 kajian
# agentic workflow): token, nama tool yg dipanggil, SQL yg dijalankan.
# ContextVar: per request/thread, sama alasannya dgn _HASIL_TOOL.
_JEJAK = contextvars.ContextVar("chat_jejak", default=None)
# Catatan topik terpilih utk request ini (Tahap 4a, _pilih_catatan), disisipkan
# _chat_system_text. Dipilih sekali di _call_chat, dipakai ulang saat revisi.
_CATATAN = contextvars.ContextVar("chat_catatan", default="")
# Lampiran percakapan ini (chat_unggahan.py): nama tabel unggahan_chat.* dan id PDF
# yg boleh dibaca. Diset app.py /api/chat per request (atur_lampiran), kosong = tanpa lampiran.
_LAMPIRAN_TABEL = contextvars.ContextVar("chat_lampiran_tabel", default=frozenset())
_LAMPIRAN_PDF = contextvars.ContextVar("chat_lampiran_pdf", default=frozenset())


def atur_lampiran(tabel=(), pdf=()):
    _LAMPIRAN_TABEL.set(frozenset(tabel or ()))
    _LAMPIRAN_PDF.set(frozenset(pdf or ()))

# Tahap 4a kajian agentic workflow: "PETA DATA" (sumber yg benar per topik) dulu
# ditempel utuh di system prompt & terkirim ulang di tiap putaran tool. Kini tiap
# topik satu file chat_pengetahuan/*.md dgn kata_kunci; hanya yg cocok dgn
# pertanyaan yg disisipkan (lihat chat_pengetahuan/README.md).
_DIR_PENGETAHUAN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat_pengetahuan")
_MAKS_CATATAN = 3
# Nama catatan yg disisipkan / dibaca model di request ini -> meta & chat_log (Tahap 4b).
_CATATAN_NAMA = contextvars.ContextVar("chat_catatan_nama", default=())


def _muat_pengetahuan() -> list:
    """Hanya file *.md di tingkat atas folder. Draf hasil scripts/belajar_catatan_chat.py
    ada di subfolder _usulan/ (tidak terbaca di sini) dan baru berlaku setelah
    dipindah ke atas oleh manusia; `status:` selain 'aktif' juga dilewati."""
    catatan = []
    if not os.path.isdir(_DIR_PENGETAHUAN):
        return catatan
    for nama in sorted(os.listdir(_DIR_PENGETAHUAN)):
        if not nama.endswith(".md") or nama.lower() == "readme.md":
            continue
        teks = open(os.path.join(_DIR_PENGETAHUAN, nama), encoding="utf-8").read()
        m = re.match(r"---\s*\n(.*?)\n---\s*\n(.*)", teks, re.S)
        if not m:
            continue
        kepala = dict(re.findall(r"^(\w+):\s*(.+)$", m.group(1), re.M))
        if kepala.get("status", "aktif").strip().lower() != "aktif":
            continue
        kunci = [k.strip().lower() for k in kepala.get("kata_kunci", "").strip("[] ").split(",") if k.strip()]
        pola = [re.compile(r"\b" + re.escape(k[:-1]) if k.endswith("*") else r"\b" + re.escape(k) + r"\b") for k in kunci]
        catatan.append({"nama": nama[:-3], "judul": kepala.get("judul", nama[:-3]), "pola": pola,
                        "isi": m.group(2).strip()})
    return catatan


_PENGETAHUAN = _muat_pengetahuan()
_PENGETAHUAN_STEMPEL = None


def _pengetahuan() -> list:
    """Catatan terkini: dimuat ulang bila ada file di folder yg berubah/bertambah,
    supaya catatan yg baru diterima langsung berlaku tanpa restart server."""
    global _PENGETAHUAN, _PENGETAHUAN_STEMPEL
    try:
        stempel = tuple(sorted((e.name, e.stat().st_mtime) for e in os.scandir(_DIR_PENGETAHUAN)
                               if e.is_file() and e.name.endswith(".md")))
    except OSError:
        return _PENGETAHUAN
    if stempel != _PENGETAHUAN_STEMPEL:
        _PENGETAHUAN, _PENGETAHUAN_STEMPEL = _muat_pengetahuan(), stempel
    return _PENGETAHUAN


def _pilih_catatan(pertanyaan_terakhir: str, sebelumnya: str = "") -> str:
    """Catatan topik yg kata kuncinya muncul di pertanyaan (maks _MAKS_CATATAN,
    paling banyak cocok dulu). Pertanyaan sebelumnya ikut dihitung dgn bobot
    kecil supaya tindak lanjut ("buat grafiknya") tetap dapat catatan topiknya.
    Tak ada yg cocok -> hanya daftar judul+nama, supaya model tahu topik apa saja
    yg punya catatan & bisa membacanya sendiri lewat baca_catatan_pengetahuan
    (Tahap 4b: kata kunci tak pernah lengkap, model yg memutuskan)."""
    semua = _pengetahuan()
    baru, lama = (pertanyaan_terakhir or "").lower(), (sebelumnya or "").lower()
    skor = []
    for c in semua:
        s = 2 * sum(1 for p in c["pola"] if p.search(baru)) + sum(1 for p in c["pola"] if p.search(lama))
        if s:
            skor.append((s, c))
    skor.sort(key=lambda x: -x[0])
    pilih = [c for _, c in skor[:_MAKS_CATATAN]]
    _CATATAN_NAMA.set(tuple(c["nama"] for c in pilih))
    if not semua:
        return ""
    daftar = "; ".join(f"{c['judul']} [{c['nama']}]" for c in semua if c not in pilih)
    if not pilih:
        return ("\n\nCATATAN SUMBER DATA tersedia utk topik: " + daftar
                + ". (Tidak disisipkan krn pertanyaan tidak menyebutnya. Bila pertanyaan menyangkut salah satu "
                  "topik itu, panggil baca_catatan_pengetahuan(nama) dulu; selain itu periksa nama tabel/kolom "
                  "lewat daftar_tabel_database sebelum query.)")
    return ("\n\nCATATAN SUMBER DATA (sumber yang benar utk topik pertanyaan ini -- pakai ini, jangan menebak):\n"
            + "\n".join(c["isi"] for c in pilih)
            + (f"\nCatatan topik lain (baca lewat baca_catatan_pengetahuan bila perlu): {daftar}" if daftar else ""))


def _tool_baca_catatan_pengetahuan(nama=None) -> dict:
    """Isi satu catatan chat_pengetahuan/ (nama file tanpa .md, atau judulnya)."""
    semua = _pengetahuan()
    kunci = re.sub(r"\.md$", "", str(nama or "").strip().lower())
    c = next((c for c in semua if kunci in (c["nama"].lower(), c["judul"].lower())), None)
    if c is None:
        return {"error": f"Catatan '{nama}' tidak ada.",
                "catatan_tersedia": [{"nama": x["nama"], "judul": x["judul"]} for x in semua]}
    jejak = _JEJAK.get()
    if jejak is not None and c["nama"] not in jejak["catatan_dibaca"]:
        jejak["catatan_dibaca"].append(c["nama"])
    return {"nama": c["nama"], "judul": c["judul"], "isi": c["isi"]}


def versi_prompt() -> str:
    """Sidik prompt + definisi tool (standar AI A3/A7): dicatat per jawaban supaya hasil/biaya antar versi
    prompt bisa dibandingkan di chat_log. Dihitung saat dipanggil (catatan pengetahuan bisa berubah tanpa restart
    tapi tidak ikut -- yg dilacak di sini adalah prompt inti & tool)."""
    import hashlib
    sumber = CHAT_SYSTEM_PROMPT + json.dumps(CHAT_TOOLS, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(sumber.encode("utf-8")).hexdigest()[:10]


def _jejak_baru() -> dict:
    # token_masuk = SEMUA token input (termasuk yg dibaca/ditulis cache, spt dulu, supaya
    # angka lama tetap sebanding); rincian cache terpisah di token_cache_baca/_tulis.
    return {"token_masuk": 0, "token_keluar": 0, "token_cache_baca": 0, "token_cache_tulis": 0,
            "tools": [], "sql": [], "hasil": [], "catatan_dibaca": [], "langkah": [],
            "model": None, "tingkat": None, "eskalasi": [], "biaya_usd": 0.0, "pencarian_web": 0,
            "pencarian_places": 0}


# Memori antar-giliran: dulu model hanya melihat teks jawabannya sendiri di
# riwayat, SQL & hasil tool giliran sebelumnya hilang -> pertanyaan lanjutan
# ("yang nomor 3 tadi") ditebak atau di-query ulang dari nol. Ringkasan ini
# dikirim ke frontend (meta.memori), disimpan pada pesan, lalu ikut dikirim
# balik di riwayat sebagai blok <memori> (lihat chatHistoryPayload di chat.js).
_TOOLS_TANPA_MEMORI = {"daftar_tabel_database", "baca_catatan_pengetahuan", "tampilkan_tabel", "buat_grafik",
                       "tampilkan_di_peta", "buat_laporan", "daftar_layer_peta_overlay", "buat_gambar_grafik",
                       "buat_excel", "buat_shp",
                       "cari_tempat",  # hasil Google Places tidak boleh disimpan -> tidak ikut memori
                       "tampilkan_layer_peta"}
_MAKS_MEMORI = 4000
_POLA_MEMORI = re.compile(r"<memori>(.*?)</memori>", re.DOTALL)


def _langkah_ringkas(name: str, args: dict, hasil) -> Optional[str]:
    if name in _TOOLS_TANPA_MEMORI:
        return None
    args = args or {}
    masukan = (" ".join(str(args["sql"]).split())[:800] if args.get("sql")
               else json.dumps(args, ensure_ascii=False, default=str)[:200])
    if not isinstance(hasil, dict):
        keluaran = json.dumps(jsonable_encoder(hasil), ensure_ascii=False, default=str)[:600]
    elif hasil.get("error"):
        keluaran = "galat: " + str(hasil["error"])[:300]
    elif "pratinjau_baris" in hasil:
        n = hasil.get("jumlah_baris")
        ds = f", dataset {hasil['dataset_id']}" if hasil.get("dataset_id") else ""
        cuplik = json.dumps(jsonable_encoder((hasil.get("pratinjau_baris") or [])[:5]), ensure_ascii=False,
                            default=str)[:1200]
        keluaran = f"{n} baris{ds}; 5 baris pertama: {cuplik}"
    else:
        keluaran = json.dumps(jsonable_encoder(hasil), ensure_ascii=False, default=str)[:800]
    return f"- {name}({masukan}) -> {keluaran}"


def _memori_jawaban(jejak: dict) -> str:
    teks = "\n".join(jejak.get("langkah") or [])
    return teks if len(teks) <= _MAKS_MEMORI else teks[:_MAKS_MEMORI] + "\n- …(dipotong)"


def _catat_token(masuk, keluar, cache_baca=0, cache_tulis=0, model=None, pencarian_web=0):
    """masuk = total token input (sudah termasuk cache_baca + cache_tulis). Biaya
    perkiraan (chat_kuota) ikut diakumulasi -> kuota harian & batas per pertanyaan."""
    j = _JEJAK.get()
    if j is not None:
        j["token_masuk"] += int(masuk or 0)
        j["token_keluar"] += int(keluar or 0)
        j["token_cache_baca"] += int(cache_baca or 0)
        j["token_cache_tulis"] += int(cache_tulis or 0)
        j["pencarian_web"] += int(pencarian_web or 0)
        j["biaya_usd"] += chat_kuota.biaya_usd(model, masuk, keluar, cache_baca, cache_tulis, pencarian_web)


# Batas per SATU pertanyaan (standar AI A10): waktu sejak pertanyaan masuk & biaya
# perkiraan semua provider/percobaan. Dicek di awal tiap putaran tool.
_MULAI = contextvars.ContextVar("chat_mulai", default=None)
_BIAYA_SEBELUMNYA = contextvars.ContextVar("chat_biaya_sebelumnya", default=0.0)  # provider yg gagal
_PESAN_BATAS = ("[Aplikasi] Batas {alasan} untuk satu pertanyaan sudah tercapai. JANGAN memanggil fungsi "
                "lagi: simpulkan sekarang dari data yang sudah didapat, dan sebutkan bahwa analisisnya "
                "dihentikan lebih awal sehingga mungkin belum lengkap.")


class _BatasPertanyaan(RuntimeError):
    """Batas waktu/biaya satu pertanyaan habis di provider tanpa jalur 'simpulkan
    sekarang' -- _call_chat TIDAK mencoba provider lain (akan sama-sama habis)."""


class _Dibatalkan(RuntimeError):
    """Pengguna menekan Hentikan (chat_tugas.batalkan) -> berhenti, tanpa provider lain."""


# Tugas latar (chat_tugas.py): laporan langkah ke browser & pemeriksaan tombol Hentikan.
# None (mis. POST /api/chat sinkron, uji_chat) -> tidak ada laporan/pembatalan.
_PROGRES = contextvars.ContextVar("chat_progres", default=None)
_CEK_BATAL = contextvars.ContextVar("chat_cek_batal", default=None)
_LABEL_TOOL = {
    "jalankan_query_sql": "Menjalankan query database",
    "daftar_tabel_database": "Melihat katalog tabel database",
    "cari_usulan_inpres": "Mencari usulan Inpres",
    "detail_usulan_inpres": "Membaca detail usulan",
    "analisa_geometri_kml_usulan": "Menganalisis geometri KML usulan",
    "analisa_spasial_usulan": "Menganalisis spasial usulan",
    "hitung_skor_ijd_usulan": "Menghitung skor IJD",
    "daftar_layer_peta_overlay": "Melihat daftar layer peta",
    "baca_catatan_pengetahuan": "Membaca catatan pengetahuan",
    "analisis_kabupaten": "Menganalisis kabupaten/kota",
    "rute_jalan": "Menghitung rute jalan",
    "tampilkan_tabel": "Menyiapkan tabel",
    "buat_grafik": "Membuat grafik",
    "tampilkan_di_peta": "Menyiapkan layer peta",
    "buat_laporan": "Menyusun laporan",
    "buat_gambar_grafik": "Menggambar grafik",
    "buat_excel": "Menyusun berkas Excel",
    "buat_shp": "Menyusun Shapefile",
    "cari_tempat": "Mencari tempat di Google Maps",
    "tampilkan_layer_peta": "Menyalakan layer peta",
    "web_search": "Mencari di internet",
    "web_fetch": "Membaca halaman web",
}


def _lapor(teks: str) -> None:
    fn = _PROGRES.get()
    if fn is not None:
        try:
            fn(teks)
        except Exception as e:  # laporan gagal tulis tidak boleh menggagalkan jawaban
            print(f"  [chat] laporan langkah gagal: {e}")


def biaya_pertanyaan_gagal() -> float:
    """Perkiraan biaya pertanyaan yg BERAKHIR GAGAL (499/429/502) di thread ini: semua percobaan provider
    sudah dijumlahkan ke _BIAYA_SEBELUMNYA oleh _call_chat. app._jawab_chat mencatatnya ke chat_log.biaya_usd
    supaya kuota harian juga menghitung pertanyaan mahal yg dihentikan/gagal."""
    return round(_BIAYA_SEBELUMNYA.get() or 0.0, 6)


def _batas_habis() -> Optional[str]:
    cek = _CEK_BATAL.get()
    if cek is not None and cek():
        raise _Dibatalkan("dihentikan pengguna")
    mulai = _MULAI.get()
    batas_detik = chat_kuota.batas_detik_pertanyaan()
    if mulai is not None and batas_detik > 0 and time.time() - mulai > batas_detik:
        return f"waktu ({batas_detik:.0f} detik)"
    j = _JEJAK.get()
    batas_usd = chat_kuota.batas_usd_pertanyaan()
    if j is not None and batas_usd > 0 and _BIAYA_SEBELUMNYA.get() + j["biaya_usd"] >= batas_usd:
        return f"biaya (perkiraan US${batas_usd:.2f})"
    return None
_TOOLS_PENILAIAN = {"hitung_skor_ijd_usulan"}
_TABEL_PENILAIAN = re.compile(r"\b(penilaian_bappenas_ai|cer_awp1_koridor)\b", re.IGNORECASE)


def _tanpa_penilaian() -> bool:
    return _PERAN.get() == "umum"

_USULAN_TOOL_FIELDS = (
    "id", "nama_kegiatan", "nama_ruas", "kabupaten_kota", "provinsi", "jenis_penanganan",
    "panjang_ruas_km", "prioritas", "seleksi_sistem", "alokasi_usulan_pemda", "has_geometry",
)


def _tool_cari_usulan_inpres(provinsi=None, kabupaten_kota=None, q=None, limit=10) -> dict:
    from app import usulan_inpres_list  # lazy: hindari circular import (lihat docstring modul)
    limit = max(1, min(int(limit or 10), 20))
    result = usulan_inpres_list(provinsi=provinsi, kabupaten_kota=kabupaten_kota, q=q, limit=limit, offset=0)
    return {
        "total_ditemukan": result["total"],
        "usulan": [{k: u.get(k) for k in _USULAN_TOOL_FIELDS} for u in result["usulan"]],
    }


def _tool_detail_usulan_inpres(id=None) -> dict:
    from app import usulan_inpres_detail  # lazy: hindari circular import
    if id is None:
        return {"error": "id usulan diperlukan"}
    try:
        return usulan_inpres_detail(int(id))
    except HTTPException as e:
        return {"error": e.detail}


def _tool_hitung_skor_ijd_usulan(id=None, tahun=2026) -> dict:
    # Panggil endpoint yang sudah ada (usulan_inpres_ijd_score -> _compute_ijd_score)
    # langsung, BUKAN direplikasi lewat SQL -- skor berbobot A-E dgn normalisasi
    # bobot_tersedia ini tidak realistis ditulis ulang benar oleh model via query.
    from app import usulan_inpres_ijd_score  # lazy: hindari circular import
    if id is None:
        return {"error": "id usulan diperlukan"}
    try:
        return usulan_inpres_ijd_score(int(id), int(tahun or 2026))
    except HTTPException as e:
        return {"error": e.detail}


# Kata yg tidak membedakan layer (muncul di hampir semua permintaan) -> diabaikan saat mencari.
_KATA_UMUM_LAYER = {"di", "ke", "dan", "yang", "dari", "pada", "untuk", "layer", "peta", "data", "wilayah", "provinsi",
                    "kabupaten", "kota", "tampilkan", "tunjukkan", "nyalakan", "lihat", "nya", "jalurnya",
                    "seluruh", "semua", "indonesia", "the", "kab"}


def _kata_kunci_layer(teks: str) -> list:
    kata = [k for k in re.findall(r"[a-z0-9]+", (teks or "").lower()) if len(k) >= 3 and k not in _KATA_UMUM_LAYER]
    return list(dict.fromkeys(kata))[:6]


def _peringkat_layer(baris: list, kata: list) -> list:
    """Urutkan kandidat map_layer_meta: jumlah kata yg cocok (di provinsi/kabupaten/layer/label),
    lalu yg cocok di kabupaten (wilayah spesifik) didahulukan dari baris 'Seluruh Indonesia'."""
    def skor(r):
        teks = " ".join(str(r.get(k) or "") for k in ("provinsi", "kabupaten", "layer", "label")).lower()
        cocok = sum(1 for k in kata if k in teks)
        kab = str(r.get("kabupaten") or "").lower()
        return (cocok, sum(1 for k in kata if k in kab), -len(teks))
    hasil = [r for r in baris if skor(r)[0] > 0]
    return sorted(hasil, key=skor, reverse=True)


def _cari_layer_kata_kunci(kata_kunci: str) -> dict:
    kata = _kata_kunci_layer(kata_kunci)
    if not kata:
        return {"error": "kata_kunci terlalu umum -- sebut tema/wilayah, mis. 'perdagangan Jakarta'"}
    pola = [f"%{k}%" for k in kata]
    with db_cursor() as cur:
        cur.execute(
            "SELECT provinsi, kabupaten, layer, label, feature_count FROM map_layer_meta "
            "WHERE concat_ws(' ', provinsi, kabupaten, layer, label) ILIKE ANY(%s) LIMIT 2000",
            (pola,),
        )
        baris = [dict(r) for r in cur.fetchall()]
    teratas = _peringkat_layer(baris, kata)[:20]
    if not teratas:
        return {"layer_cocok": [], "catatan": "Tidak ada layer yang cocok. Coba kata lain atau daftar_layer_peta_overlay tanpa argumen."}
    return {"layer_cocok": teratas,
            "catatan": "Pakai provinsi/kabupaten/layer persis ini di tampilkan_layer_peta (kabupaten boleh \"\")."}


_SINGKATAN_PROVINSI = (("dki", "daerah khusus ibukota"), ("di", "daerah istimewa"), ("kep", "kepulauan"),
                       ("sumut", "sumatera utara"), ("sumbar", "sumatera barat"), ("sumsel", "sumatera selatan"),
                       ("jabar", "jawa barat"), ("jateng", "jawa tengah"), ("jatim", "jawa timur"))


def _norm_provinsi(teks: str) -> str:
    kata = re.findall(r"[a-z]+", (teks or "").lower())
    peta = dict(_SINGKATAN_PROVINSI)
    return " ".join(peta.get(k, k) for k in kata)


def _cocokkan_provinsi(nama: str, kandidat: list) -> Optional[str]:
    """Ejaan provinsi yg dipakai data ('Daerah Khusus Ibukota Jakarta') dari nama yg ditulis model
    ('DKI Jakarta', 'jakarta', 'Sumut'). Satu kandidat yg cocok -> ejaannya; ragu -> None."""
    n = _norm_provinsi(nama)
    if not n:
        return None
    sama = [k for k in kandidat if _norm_provinsi(k) == n]
    if sama:
        return sama[0]
    kata = n.split()
    memuat = [k for k in kandidat if all(w in _norm_provinsi(k).split() for w in kata)]
    return memuat[0] if len(memuat) == 1 else None


def _tool_tampilkan_layer_peta(provinsi=None, kabupaten="", layer=None, actions=None) -> dict:
    """Validasi lewat _map_layer_sumber (sumber kebenaran yg sama dgn panel Overlay Peta), termasuk
    kunci virtual per provinsi utk bucket nasional flat: (bucket, 'Banten', layer)."""
    from app import _map_layer_sumber  # lazy: hindari circular import
    if not provinsi or not layer:
        return {"error": "provinsi dan layer diperlukan -- cari dulu dgn daftar_layer_peta_overlay(kata_kunci=...)"}
    kabupaten = (kabupaten or "").strip()
    with db_cursor() as cur:
        # ejaan persis provinsi/layer (model sering beda huruf besar/kecil)
        cur.execute("SELECT DISTINCT provinsi, layer FROM map_layer_meta WHERE lower(provinsi)=lower(%s) AND lower(layer)=lower(%s)",
                    (provinsi, layer))
        r = cur.fetchone()
        if not r:
            saran = _cari_layer_kata_kunci(f"{layer} {kabupaten} {provinsi}").get("layer_cocok", [])[:5]
            return {"error": "Layer tidak ditemukan dgn nilai persis itu.", "mungkin_maksud": saran}
        provinsi, layer = r["provinsi"], r["layer"]
        cur.execute("SELECT kabupaten FROM map_layer_meta WHERE provinsi=%s AND layer=%s", (provinsi, layer))
        kab_ada = [x["kabupaten"] for x in cur.fetchall()]
        ejaan = next((k for k in kab_ada if k.lower() == kabupaten.lower()), None)
        if ejaan is None and kabupaten:
            ejaan = _cocokkan_provinsi(kabupaten, [k for k in kab_ada if k])
        if ejaan is None and kabupaten and "" in kab_ada:  # bucket nasional flat -> kunci virtual per provinsi
            cur.execute("SELECT DISTINCT unnest(wilayah_provinsi) AS p FROM map_layers "
                        "WHERE provinsi=%s AND kabupaten='' AND layer=%s", (provinsi, layer))
            ejaan = _cocokkan_provinsi(kabupaten, [x["p"] for x in cur.fetchall() if x["p"]])
        if ejaan is None:
            if kabupaten and "" not in kab_ada:
                return {"error": f"Wilayah '{kabupaten}' tidak ada utk layer ini.", "wilayah_tersedia": kab_ada[:40]}
            ejaan = ""  # wilayah tak dikenal di layer nasional -> tampilkan nasional
        try:
            meta, _, _ = _map_layer_sumber(cur, provinsi, ejaan, layer)
        except HTTPException:
            return {"error": "Layer tidak bisa ditampilkan utk wilayah itu.", "wilayah_tersedia": kab_ada[:40]}
    actions.append({"nama": "tampilkan_layer_peta_overlay",
                    "argumen": {"provinsi": provinsi, "kabupaten": ejaan, "layer": layer}})
    return {"status": "layer dinyalakan di peta", "label": meta.get("label") or layer,
            "jumlah_fitur": meta.get("feature_count")}


def _tool_daftar_layer_peta_overlay(provinsi=None, kabupaten=None, kata_kunci=None) -> dict:
    # Reuse endpoint /api/maps/* yang sudah ada apa adanya (fungsi FastAPI
    # tetap bisa dipanggil langsung sbg fungsi Python biasa, dekorator tidak
    # mengubah calling convention-nya) -- BUKAN query map_layers manual di sini,
    # supaya konsisten dgn hierarki yang sama dipakai UI topbar "Overlay Peta".
    from app import maps_provinces, maps_kabupaten, maps_layers  # lazy: hindari circular import
    if kata_kunci and not provinsi:
        return _cari_layer_kata_kunci(kata_kunci)
    if not provinsi:
        return {"provinsi_atau_kategori": maps_provinces()}
    # "kabupaten" is None (kosong dari model = belum dipilih) BEDA dgn ""
    # (nilai VALID utk bucket nasional flat spt BANDARA/JALAN NASIONAL/BATAS
    # PROVINSI, lihat maps_kabupaten() di app.py) -- pakai `is None`, BUKAN
    # falsy check, supaya kabupaten="" yg disalin model dari hasil panggilan
    # sebelumnya benar2 lanjut ke daftar layer, bukan diam2 tersangkut
    # mengulang daftar sub-wilayah (bug ditemukan 27 Jul 2026 lewat tes
    # pertanyaan "bandara terdekat" yg gagal nemu layer BANDARA).
    if kabupaten is None:
        try:
            return {"kabupaten_atau_sub_wilayah": maps_kabupaten(provinsi)}
        except HTTPException as e:
            return {"error": e.detail}
    try:
        return {"layer": maps_layers(provinsi, kabupaten)}
    except HTTPException as e:
        return {"error": e.detail}


def _tool_analisa_spasial_usulan(id=None, provinsi=None, layer=None, kabupaten="") -> dict:
    if id is None or not provinsi or not layer:
        return {"error": "id usulan, provinsi, dan layer diperlukan -- panggil daftar_layer_peta_overlay dulu utk nilai yg persis"}
    with db_cursor() as cur:
        cur.execute("SELECT geom_geojson FROM usulan_inpres WHERE id=%s", (int(id),))
        row = cur.fetchone()
        if not row:
            return {"error": "usulan tidak ditemukan"}
        if not row["geom_geojson"]:
            return {"error": "usulan ini belum punya data geometri rute (geom_geojson kosong)"}
        try:
            # Cross join thd 1 baris target: ST_GeomFromGeoJSON dihitung SEKALI,
            # bukan per-baris map_layers -- geometri usulan tetap teks JSON di
            # kolom sumbernya (lihat CLAUDE.md), di-cast murni di sisi SQL
            # (ST_GeomFromGeoJSON), tidak lewat shapely Python sama sekali jadi
            # tidak kena bug shapely/numpy yang didokumentasikan di tempat lain.
            # "geom <-> target" (KNN operator) memakai idx_map_layers_geom
            # supaya tidak full-scan layer besar.
            cur.execute(
                """
                SELECT ml.attrs AS attrs,
                       ST_Distance(ml.geom::geography, t.target::geography) AS jarak_m,
                       ST_Intersects(ml.geom, t.target) AS berpotongan
                FROM map_layers ml,
                     (SELECT ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326) AS target) t
                WHERE ml.provinsi = %s AND ml.kabupaten = %s AND ml.layer = %s
                ORDER BY ml.geom <-> t.target
                LIMIT 10
                """,
                (row["geom_geojson"], provinsi, kabupaten, layer),
            )
            hits = cur.fetchall()
        except Exception as e:
            return {"error": f"Gagal analisa spasial (cek nama provinsi/kabupaten/layer via daftar_layer_peta_overlay): {e}"}
    if not hits:
        return {"error": "Tidak ada fitur di layer itu (cek nama provinsi/kabupaten/layer)"}
    return {
        "fitur_terdekat": [
            {
                "jarak_km": round(h["jarak_m"] / 1000, 3),
                "berpotongan_dengan_rute": bool(h["berpotongan"]),
                **jsonable_encoder(h["attrs"] or {}),
            }
            for h in hits
        ],
    }


_LEVEL_KE_BUCKET_LAYER = {
    "kecamatan": "BATAS KECAMATAN",
    "kabupaten": "BATAS KABUPATEN",
    "provinsi": "BATAS PROVINSI",
}


def _tool_tampilkan_layer_batas_administratif_usulan(id=None, level=None, actions=None) -> dict:
    """Resolve (provinsi, kabupaten, layer) map_layers YANG BENAR dari lokasi
    usulan itu sendiri -- lihat _TOOLS_NEED_ACTIONS_PARAM di atas kenapa ini
    tidak sesederhana CLIENT_ACTION_TOOLS biasa (model tidak disuruh menebak
    nama layer, ditemukan lewat query ILIKE ke map_layer_meta)."""
    bucket = _LEVEL_KE_BUCKET_LAYER.get(str(level or "").strip().lower())
    if id is None or bucket is None:
        return {"error": "id usulan dan level (kecamatan/kabupaten/provinsi) diperlukan"}

    with db_cursor() as cur:
        cur.execute("SELECT provinsi, kabupaten_kota FROM usulan_inpres WHERE id=%s", (int(id),))
        row = cur.fetchone()
        if not row:
            return {"error": "usulan tidak ditemukan"}

        if bucket == "BATAS PROVINSI":
            # bucket nasional flat, satu layer -- tidak perlu resolve apa pun.
            layer_provinsi, layer_kabupaten, layer_layer = bucket, "", "Provinsi"
        else:
            # kolom "kabupaten" di bucket ini = PROVINSI ASLI (lihat catatan
            # arsitektur di CLAUDE.md) -- cocokkan ke provinsi usulan.
            cur.execute(
                "SELECT DISTINCT kabupaten FROM map_layer_meta WHERE provinsi=%s AND kabupaten ILIKE %s LIMIT 1",
                (bucket, row["provinsi"]),
            )
            prov_row = cur.fetchone()
            if not prov_row:
                return {"error": f"Tidak ada layer {bucket} untuk provinsi '{row['provinsi']}'"}
            layer_provinsi, layer_kabupaten = bucket, prov_row["kabupaten"]

            if bucket == "BATAS KABUPATEN":
                # satu layer tunggal per provinsi ("Kabupaten/Kota"), tidak perlu cocokkan lebih lanjut.
                cur.execute(
                    "SELECT layer FROM map_layer_meta WHERE provinsi=%s AND kabupaten=%s LIMIT 1",
                    (bucket, layer_kabupaten),
                )
                layer_layer = cur.fetchone()["layer"]
            else:  # BATAS KECAMATAN: "layer" = nama kabupaten/kota usulan, cocokkan longgar
                nama_kabkota = re.sub(r"^(KABUPATEN|KOTA)\s+", "", str(row["kabupaten_kota"] or "").strip(), flags=re.IGNORECASE)
                cur.execute(
                    "SELECT layer FROM map_layer_meta WHERE provinsi=%s AND kabupaten=%s AND layer ILIKE %s LIMIT 1",
                    (bucket, layer_kabupaten, f"%{nama_kabkota}%"),
                )
                kab_row = cur.fetchone()
                if not kab_row:
                    return {"error": f"Tidak ada layer kecamatan yang cocok untuk '{row['kabupaten_kota']}'"}
                layer_layer = kab_row["layer"]

    if actions is not None:
        actions.append({
            "nama": "tampilkan_layer_peta_overlay",
            "argumen": {"provinsi": layer_provinsi, "kabupaten": layer_kabupaten, "layer": layer_layer},
        })
    return {"status": "diteruskan_ke_frontend_untuk_dieksekusi", "layer_ditemukan": layer_layer}


def _tool_analisa_geometri_kml_usulan(id=None) -> dict:
    from app import _fetch_usulan_geometry  # lazy: hindari circular import
    if id is None:
        return {"error": "id usulan diperlukan"}
    try:
        geojson = _fetch_usulan_geometry(int(id))
    except HTTPException as e:
        return {"error": e.detail}

    segments = geojson["coordinates"] if geojson["type"] == "MultiLineString" else [geojson["coordinates"]]

    total_m = 0.0
    all_lngs, all_lats = [], []
    for seg in segments:
        lngs = [pt[0] for pt in seg]
        lats = [pt[1] for pt in seg]
        total_m += _GEOD.line_length(lngs, lats)
        all_lngs.extend(lngs)
        all_lats.extend(lats)

    start, end = segments[0][0], segments[-1][-1]
    return {
        "jumlah_segmen": len(segments),
        "panjang_kml_km": round(total_m / 1000, 3),
        "bounding_box": {
            "min_lat": min(all_lats), "max_lat": max(all_lats),
            "min_lng": min(all_lngs), "max_lng": max(all_lngs),
        },
        "titik_awal": {"lat": start[1], "lng": start[0]},
        "titik_akhir": {"lat": end[1], "lng": end[0]},
    }


# --- Akses SQL baca-saja lintas SEMUA tabel (permintaan user 27 Jul 2026,
# menggantikan batasan lama "tidak ada SQL bebas dari model" -- lihat
# docs/ARCHITECTURE.md kalau butuh riwayat keputusan sebelumnya). Dua lapis
# pertahanan, BUKAN cuma satu:
#   1. Validasi teks (_validasi_sql_readonly): tolak lebih dari satu
#      statement, tolak apa pun yang bukan diawali SELECT/WITH, tolak kata
#      kunci tulis/DDL eksplisit.
#   2. BACKSTOP SESUNGGUHNYA -- "SET TRANSACTION READ ONLY" di level
#      PostgreSQL sebelum query dijalankan: menolak SEMUA statement tulis di
#      dalam transaksi itu APA PUN bentuknya, termasuk trik yang lolos dari
#      pass (1) spt CTE data-modifying ("WITH x AS (DELETE FROM t RETURNING
#      *) SELECT * FROM x" -- valid dimulai dgn WITH, tanpa kata kunci
#      terlarang di awal karena DELETE ada di tengah tapi TETAP tertangkap
#      regex _SQL_KEYWORD_TERLARANG; walau begitu READ ONLY transaction
#      adalah jaring pengaman yang independen dari kelengkapan regex).
_SQL_PRATINJAU = 40          # baris yg dikirim ke model; hasil lengkap disimpan sbg dataset
_SQL_TIMEOUT_MS = 25000
_SQL_KEYWORD_TERLARANG = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|COPY|CALL|VACUUM|REINDEX|MERGE|EXECUTE)\b",
    re.IGNORECASE,
)


def _validasi_sql_readonly(sql: str) -> Optional[str]:
    s = (sql or "").strip()
    if not s:
        return "Query kosong."
    inti = s[:-1].strip() if s.endswith(";") else s
    if ";" in inti:
        return "Hanya satu statement SQL per panggilan (tidak boleh ada titik koma di tengah)."
    if not re.match(r"(?is)^\s*(SELECT|WITH)\b", inti):
        return "Hanya SELECT (atau WITH ... SELECT) yang diizinkan."
    if _SQL_KEYWORD_TERLARANG.search(inti):
        return "Kata kunci yang tidak diizinkan terdeteksi (hanya query baca yang boleh)."
    return None


def _tool_daftar_tabel_database(tabel=None, kelompok_layer=None) -> dict:
    with db_cursor() as cur:
        if kelompok_layer:
            cur.execute(
                "SELECT m.kabupaten, m.layer, m.feature_count, "
                "  (SELECT array_agg(k) FROM jsonb_object_keys((SELECT x.attrs FROM map_layers x "
                "   WHERE x.provinsi = m.provinsi AND x.kabupaten = m.kabupaten AND x.layer = m.layer LIMIT 1)) k) AS contoh_attrs "
                "FROM map_layer_meta m WHERE m.provinsi = %s ORDER BY m.kabupaten, m.layer LIMIT 80",
                (kelompok_layer,),
            )
            rows = cur.fetchall()
            if not rows:
                return {"error": f"Kelompok layer '{kelompok_layer}' tidak ada (lihat daftar_tabel_database tanpa argumen)"}
            return {"kelompok_layer": kelompok_layer, "layer": [jsonable_encoder(dict(r)) for r in rows],
                    "cara_query": "SELECT attrs->>'<kunci>', geom FROM map_layers WHERE provinsi=%s AND layer=... (kabupaten='' utk kelompok nasional)"}
        if tabel:
            skema, nama_tabel = "public", tabel
            if str(tabel).lower().startswith("unggahan_chat."):
                skema, nama_tabel = "unggahan_chat", str(tabel).split(".", 1)[1].strip('"').lower()
                if nama_tabel not in _LAMPIRAN_TABEL.get():
                    return {"error": "Tabel unggahan itu bukan lampiran percakapan ini."}
            cur.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (skema, nama_tabel),
            )
            kolom = cur.fetchall()
            if not kolom:
                return {"error": f"Tabel '{tabel}' tidak ditemukan (cek ejaan lewat daftar_tabel_database tanpa argumen)"}
            return {"tabel": tabel, "kolom": [{"nama": c["column_name"], "tipe": c["data_type"]} for c in kolom]}
        from app import DATA_TABLES  # lazy: hindari circular import (label bahasa Indonesia menu "Data")
        cur.execute(
            "SELECT t.table_name, COALESCE(s.n_live_tup, 0) AS perkiraan_baris "
            "FROM information_schema.tables t LEFT JOIN pg_stat_user_tables s "
            "  ON s.relname = t.table_name AND s.schemaname = 'public' "
            "WHERE t.table_schema='public' AND t.table_type='BASE TABLE' "
            "  AND t.table_name NOT IN ('users', 'psc119_layanan', 'chat_log') ORDER BY t.table_name"
        )
        tabel_list = [{"nama": r["table_name"], "label": DATA_TABLES.get(r["table_name"], ""),
                       "perkiraan_baris": r["perkiraan_baris"]} for r in cur.fetchall()]
        cur.execute(
            "SELECT provinsi AS kelompok, count(*) AS jumlah_layer, sum(feature_count) AS jumlah_fitur, "
            "  (array_agg(DISTINCT layer))[1:6] AS contoh_layer "
            "FROM map_layer_meta GROUP BY provinsi ORDER BY provinsi"
        )
        kelompok = [jsonable_encoder(dict(r)) for r in cur.fetchall()]
        return {"tabel": tabel_list, "kelompok_layer_peta": kelompok,
                "catatan": "Kelompok bernama provinsi = layer RBI per kabupaten; lainnya kelompok tematik nasional. "
                           "Detail layer & kunci attrs: daftar_tabel_database(kelompok_layer=...)."}


_SQL_TABEL_TERLARANG = re.compile(r"\b(users|psc119_layanan|chat_log)\b", re.IGNORECASE)
# Fungsi yg menjalankan SQL dinamis dari string (bisa menyusun nama tabel terlarang lewat
# konkatenasi, lolos dari cek teks di atas & cek lampiran di bawah) atau mengubah sesi.
_SQL_FUNGSI_TERLARANG = re.compile(
    r"\b(query_to_xml\w*|table_to_xml\w*|cursor_to_xml\w*|schema_to_xml\w*|database_to_xml\w*|dblink\w*|set_config)\s*\(",
    re.IGNORECASE)
_SQL_SKEMA_UNGGAHAN = re.compile(r'"?unggahan_chat"?(\s*\.\s*"?([A-Za-z0-9_]+)"?)?', re.IGNORECASE)


def _cek_akses_unggahan(sql: str) -> Optional[str]:
    """Tabel unggahan_chat.* hanya boleh dibaca bila jadi lampiran percakapan ini
    (pemiliknya sudah dicek app.py). Registri unggahan_chat.daftar tidak pernah boleh."""
    if _SQL_FUNGSI_TERLARANG.search(sql):
        return "Fungsi SQL dinamis (query_to_xml/table_to_xml/dblink/set_config) tidak diizinkan."
    boleh = _LAMPIRAN_TABEL.get()
    for m in _SQL_SKEMA_UNGGAHAN.finditer(sql):
        nama = (m.group(2) or "").lower()
        if not nama or nama not in boleh:
            return ("Tabel unggahan_chat hanya bisa dibaca bila berkasnya dilampirkan di percakapan ini; "
                    "pakai nama 'tabel_sql' persis dari daftar lampiran_pengguna di konteks.")
    return None


def _tool_jalankan_query_sql(sql=None, judul=None, actions=None) -> dict:
    error = _validasi_sql_readonly(sql or "")
    if error:
        return {"error": error}
    if _SQL_TABEL_TERLARANG.search(sql):
        return {"error": "Tabel akun pengguna, log chat, dan data pribadi layanan PSC119 tidak boleh diakses lewat chat."}
    galat_unggahan = _cek_akses_unggahan(sql)
    if galat_unggahan:
        return {"error": galat_unggahan}
    if _tanpa_penilaian() and _TABEL_PENILAIAN.search(sql):
        return {"error": "Akun umum tidak memiliki akses ke hasil penilaian (tabel penilaian_bappenas_ai / cer_awp1_koridor)."}
    inti = sql.strip().rstrip(";")
    try:
        with db_cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {_SQL_TIMEOUT_MS}")
            cur.execute(inti)
            if cur.description is None:
                return {"error": "Query tidak mengembalikan baris (bukan SELECT?)"}
            columns = [d.name for d in cur.description]
            rows = cur.fetchmany(chat_dataset.MAKS_BARIS + 1)
    except Exception as e:
        return {"error": f"Query gagal: {e}"}
    terpotong = len(rows) > chat_dataset.MAKS_BARIS
    rows = [[r[c] for c in columns] for r in rows[: chat_dataset.MAKS_BARIS]]
    judul = (judul or "").strip() or "Hasil query"
    ds_id = chat_dataset.simpan(columns, rows, judul=judul, sql=inti, pengguna=_PENGGUNA.get(), terpotong=terpotong)
    geo = chat_dataset.deteksi_geometri({"columns": columns, "rows": jsonable_encoder(rows[:20])})
    if actions is not None:
        actions.append({"nama": "dataset_tersedia", "argumen": {
            "dataset_id": ds_id, "judul": judul, "jumlah_baris": len(rows), "kolom": columns, "sql": inti}})
    pratinjau = []
    for r in rows[:_SQL_PRATINJAU]:
        baris = {}
        for c, v in zip(columns, r):
            if isinstance(v, str) and len(v) > 300:
                v = v[:300] + "…(dipotong)"
            baris[c] = v
        pratinjau.append(jsonable_encoder(baris))
    return {
        "dataset_id": ds_id,
        "judul": judul,
        "columns": columns,
        "jumlah_baris": len(rows),
        "terpotong_di_20000": terpotong,
        # Terbukti di staging 28 Sep 2026: tanpa ini model menyimpulkan "jarak maks 103 km" dari
        # 40 baris pratinjau, padahal maks seluruh data 360 km.
        "statistik_seluruh_baris": _statistik_kolom(columns, rows),
        "catatan_pratinjau": (f"pratinjau_baris hanya {len(pratinjau)} baris PERTAMA dari {len(rows)}. Untuk "
                              "ringkasan (min/maks/rata-rata/jumlah/terbesar) WAJIB pakai statistik_seluruh_baris "
                              "atau query agregat/ORDER BY, bukan pratinjau." if len(rows) > len(pratinjau) else None),
        "pratinjau_baris": pratinjau,
        "berlokasi": bool(geo["kolom_geometri"] or geo["kolom_lat"]),
        **({"petunjuk": "0 baris. Kemungkinan filter terlalu ketat/penulisan beda: pakai ILIKE '%...%' dan cek "
                        "nilai yg ada via SELECT DISTINCT <kolom> ... sebelum menyimpulkan data tidak ada."}
           if not rows else {}),
    }


def _statistik_kolom(columns, rows) -> dict:
    """min/maks/rata-rata/jumlah kolom angka (+ baris min & maks) dan jumlah nilai unik kolom teks,
    dihitung dari SELURUH baris dataset."""
    out = {}
    for i, c in enumerate(columns):
        vals = [r[i] for r in rows if r[i] is not None]
        angka = []
        for v in vals:
            if isinstance(v, bool):
                continue
            try:
                angka.append(float(v)) if isinstance(v, (int, float)) or type(v).__name__ == "Decimal" else None
            except (TypeError, ValueError):
                pass
        if angka and len(angka) >= len(vals) * 0.8:
            j_min = min(range(len(rows)), key=lambda k: float(rows[k][i]) if isinstance(rows[k][i], (int, float)) or type(rows[k][i]).__name__ == "Decimal" else float("inf"))
            j_max = max(range(len(rows)), key=lambda k: float(rows[k][i]) if isinstance(rows[k][i], (int, float)) or type(rows[k][i]).__name__ == "Decimal" else float("-inf"))
            label = next((columns[t] for t in range(len(columns)) if isinstance(rows[0][t], str)), None) if rows else None
            out[c] = {"min": min(angka), "maks": max(angka), "rata_rata": round(sum(angka) / len(angka), 4),
                      "jumlah": round(sum(angka), 4), "terisi": len(angka)}
            if label:
                out[c]["baris_min"] = rows[j_min][columns.index(label)]
                out[c]["baris_maks"] = rows[j_max][columns.index(label)]
        elif vals and all(isinstance(v, str) for v in vals[:50]) and not any(v.lstrip().startswith("{") for v in vals[:5]):
            out[c] = {"nilai_unik": len(set(vals)), "terisi": len(vals)}
    return jsonable_encoder(out)


def _dataset_atau_error(dataset_id):
    ds = chat_dataset.muat(dataset_id or "")
    if not ds:
        return None, {"error": f"dataset_id '{dataset_id}' tidak ditemukan -- jalankan jalankan_query_sql dulu"}
    return ds, None


def _tool_tampilkan_tabel(dataset_id=None, judul=None, actions=None) -> dict:
    ds, err = _dataset_atau_error(dataset_id)
    if err:
        return err
    geo = chat_dataset.deteksi_geometri(ds)
    actions.append({"nama": "tampilkan_tabel", "argumen": {
        "dataset_id": ds["id"], "judul": judul or ds["judul"], "jumlah_baris": len(ds["rows"]),
        "berlokasi": bool(geo["kolom_geometri"] or geo["kolom_lat"])}})
    return {"status": "tabel ditampilkan di chat dengan tombol unduh", **chat_dataset.ringkas(ds)}


def _tool_buat_grafik(dataset_id=None, jenis="bar", kolom_label=None, kolom_nilai=None, judul=None,
                      urutan="asli", maks_kategori=None, actions=None) -> dict:
    ds, err = _dataset_atau_error(dataset_id)
    if err:
        return err
    kolom_nilai = [kolom_nilai] if isinstance(kolom_nilai, str) else list(kolom_nilai or [])
    galat = chat_keluaran.validasi_grafik(ds, kolom_label, kolom_nilai)
    if galat:
        return {"error": galat}
    actions.append({"nama": "buat_grafik", "argumen": {
        "dataset_id": ds["id"], "jenis": jenis if jenis in ("bar", "line", "pie", "scatter") else "bar",
        "kolom_label": kolom_label, "kolom_nilai": kolom_nilai, "judul": judul or ds["judul"],
        "urutan": urutan if urutan in ("desc", "asc") else "asli",
        "maks_kategori": max(1, min(int(maks_kategori), 500)) if maks_kategori else None}})
    n = min(len(ds["rows"]), int(maks_kategori)) if maks_kategori else len(ds["rows"])
    hasil = {"status": "grafik ditampilkan di chat", "jumlah_titik": n}
    peringatan = chat_keluaran.peringatan_skala(ds, jenis, kolom_nilai)
    return {**hasil, "peringatan": peringatan} if peringatan else hasil


def _tool_tampilkan_di_peta(dataset_id=None, judul=None, kolom_geometri=None, kolom_lat=None, kolom_lon=None,
                            kolom_label=None, kolom_warna=None, actions=None) -> dict:
    ds, err = _dataset_atau_error(dataset_id)
    if err:
        return err
    # model kadang mengisi ekspresi SQL (mis. "ST_SetSRID(...)") alih-alih nama kolom -> abaikan
    kolom_geometri, kolom_lat, kolom_lon = (k if k in ds["columns"] else None for k in (kolom_geometri, kolom_lat, kolom_lon))
    fc = chat_dataset.ke_geojson(ds, kolom_geometri, kolom_lat, kolom_lon)
    if not fc["features"]:
        return {"error": ("Dataset ini tidak punya kolom lokasi. LANGKAH BERIKUTNYA: jalankan ulang jalankan_query_sql "
                          "dengan menambahkan kolom lat & lon (atau ST_AsGeoJSON(geom) AS geojson), lalu panggil "
                          "tampilkan_di_peta LAGI dgn dataset_id yang baru. Kolom sekarang: " + ", ".join(ds["columns"]))}
    for k in (kolom_label, kolom_warna):
        if k and k not in ds["columns"]:
            return {"error": f"Kolom '{k}' tidak ada. Kolom tersedia: {ds['columns']}"}
    actions.append({"nama": "tampilkan_di_peta", "argumen": {
        "dataset_id": ds["id"], "judul": judul or ds["judul"], "kolom_geometri": fc["kolom_geometri"],
        "kolom_lat": fc["kolom_lat"], "kolom_lon": fc["kolom_lon"], "kolom_label": kolom_label,
        "kolom_warna": kolom_warna, "jumlah_fitur": len(fc["features"])}})
    return {"status": "ditampilkan di peta", "jumlah_fitur": len(fc["features"])}


_MAKS_GRAFIK_BERKAS = 6
_MAKS_LEMBAR = 10


def _gambar_dari_spesifikasi(spesifikasi) -> tuple:
    """[spesifikasi grafik] -> ([(judul, png)], galat|None). Satu yg salah -> galat utk model,
    berkas tidak dibuat (lebih baik model memperbaiki daripada grafik diam-diam hilang)."""
    daftar = [spesifikasi] if isinstance(spesifikasi, dict) else list(spesifikasi or [])
    if len(daftar) > _MAKS_GRAFIK_BERKAS:
        return [], f"Maksimal {_MAKS_GRAFIK_BERKAS} grafik per berkas"
    hasil = []
    for n, g in enumerate(daftar, start=1):
        if not isinstance(g, dict):
            return [], f"grafik ke-{n} harus objek {{dataset_id, jenis, kolom_label, kolom_nilai}}"
        ds, err = _dataset_atau_error(g.get("dataset_id"))
        if err:
            return [], f"grafik ke-{n}: {err['error']}"
        galat = chat_keluaran.validasi_grafik(ds, g.get("kolom_label"), g.get("kolom_nilai"))
        if galat:
            return [], f"grafik ke-{n}: {galat}"
        judul = g.get("judul") or ds["judul"]
        hasil.append((judul, chat_keluaran.gambar_grafik(
            ds, g.get("jenis") or "bar", g["kolom_label"], g["kolom_nilai"], judul, g.get("urutan") or "asli",
            g.get("maks_kategori"))))
    return hasil, None


def _tool_buat_laporan(judul=None, isi_markdown=None, dataset_ids=None, format="docx", grafik=None,
                       actions=None) -> dict:
    ids = [dataset_ids] if isinstance(dataset_ids, str) else list(dataset_ids or [])
    fmt = format if format in ("docx", "pdf", "md") else "docx"
    judul = judul or "Laporan Analisis"
    try:
        gambar, galat = _gambar_dari_spesifikasi(grafik)
        if galat:
            return {"error": galat}
        if fmt == "docx":
            hasil = chat_dataset.buat_laporan_docx(judul, isi_markdown or "", ids, _PENGGUNA.get(), gambar)
        else:
            if fmt == "pdf":
                konten = chat_keluaran.buat_laporan_pdf(judul, isi_markdown or "", ids, _PENGGUNA.get(), gambar)
            else:
                konten = chat_keluaran.buat_laporan_md(judul, isi_markdown or "", ids, _PENGGUNA.get(),
                                                       [j for j, _ in gambar])
            hasil = {**chat_dataset.simpan_file(konten, fmt, judul),
                     "lampiran": sum(1 for x in ids if chat_dataset.muat(x))}
    except Exception as e:
        return {"error": f"Gagal menyusun laporan: {e}"}
    hasil["grafik"] = len(gambar)
    actions.append({"nama": "unduh_laporan", "argumen": {**hasil, "judul": judul}})
    return {"status": f"laporan {fmt.upper()} siap diunduh dari chat", **hasil}


def _tool_buat_gambar_grafik(dataset_id=None, jenis="bar", kolom_label=None, kolom_nilai=None, judul=None,
                             urutan="asli", maks_kategori=None, actions=None) -> dict:
    spesifikasi = {"dataset_id": dataset_id, "jenis": jenis, "kolom_label": kolom_label,
                   "kolom_nilai": kolom_nilai, "judul": judul, "urutan": urutan, "maks_kategori": maks_kategori}
    try:
        gambar, galat = _gambar_dari_spesifikasi(spesifikasi)
    except Exception as e:
        return {"error": f"Gagal menggambar grafik: {e}"}
    if galat:
        return {"error": galat}
    jg, png = gambar[0]
    hasil = chat_dataset.simpan_file(png, "png", jg)
    actions.append({"nama": "unduh_berkas", "argumen": {**hasil, "judul": jg}})
    keluar = {"status": "gambar grafik PNG siap diunduh dari chat", **hasil}
    ds = chat_dataset.muat(dataset_id)
    peringatan = chat_keluaran.peringatan_skala(ds, jenis, kolom_nilai) if ds else None
    return {**keluar, "peringatan": peringatan} if peringatan else keluar


def _tool_buat_excel(judul=None, lembar=None, grafik=None, catatan=None, actions=None) -> dict:
    daftar = [lembar] if isinstance(lembar, dict) else list(lembar or [])
    if not daftar:
        return {"error": "lembar kosong -- isi [{dataset_id, nama}] (satu dataset per lembar)"}
    if len(daftar) > _MAKS_LEMBAR:
        return {"error": f"Maksimal {_MAKS_LEMBAR} lembar per berkas"}
    isi = []
    for n, item in enumerate(daftar, start=1):
        item = {"dataset_id": item} if isinstance(item, str) else (item or {})
        ds, err = _dataset_atau_error(item.get("dataset_id"))
        if err:
            return {"error": f"lembar ke-{n}: {err['error']}"}
        isi.append((ds, item.get("nama")))
    judul = judul or "Hasil analisis"
    try:
        gambar, galat = _gambar_dari_spesifikasi(grafik)
        if galat:
            return {"error": galat}
        hasil = chat_dataset.simpan_file(chat_keluaran.buat_excel(judul, isi, gambar, catatan), "xlsx", judul)
    except Exception as e:
        return {"error": f"Gagal menyusun Excel: {e}"}
    hasil.update({"lembar": len(isi), "grafik": len(gambar)})
    actions.append({"nama": "unduh_berkas", "argumen": {**hasil, "judul": judul}})
    return {"status": "berkas Excel siap diunduh dari chat", **hasil}


def _tool_buat_shp(judul=None, layer=None, actions=None) -> dict:
    daftar = [layer] if isinstance(layer, (dict, str)) else list(layer or [])
    if not daftar:
        return {"error": "layer kosong -- isi [{dataset_id, nama}] (satu dataset berlokasi per layer)"}
    if len(daftar) > _MAKS_LEMBAR:
        return {"error": f"Maksimal {_MAKS_LEMBAR} layer per berkas"}
    isi = []
    for n, item in enumerate(daftar, start=1):
        item = {"dataset_id": item} if isinstance(item, str) else (item or {})
        ds, err = _dataset_atau_error(item.get("dataset_id"))
        if err:
            return {"error": f"layer ke-{n}: {err['error']}"}
        if not chat_dataset.ke_geojson(ds)["features"]:
            return {"error": (f"layer ke-{n} ({ds['judul']}) tidak punya kolom lokasi. Jalankan ulang query dgn "
                              "ST_AsGeoJSON(geom) AS geojson (atau kolom lat & lon), lalu panggil buat_shp lagi. "
                              "Kolom sekarang: " + ", ".join(ds["columns"]))}
        isi.append((ds, item.get("nama")))
    judul = judul or "Data GIS"
    try:
        hasil = chat_dataset.simpan_file(chat_keluaran.buat_shp_zip(judul, isi), "zip", judul)
    except Exception as e:
        return {"error": f"Gagal menyusun Shapefile: {e}"}
    hasil["layer"] = len(isi)
    actions.append({"nama": "unduh_berkas", "argumen": {**hasil, "judul": judul}})
    return {"status": "Shapefile (zip) siap diunduh dari chat", **hasil}


def _places_aktif() -> Optional[str]:
    """None bila boleh; selain itu alasan utk model (dan pengguna)."""
    if os.getenv("CHAT_PLACES", "1").strip().lower() in ("0", "false", "tidak", "off"):
        return "Pencarian tempat Google dinonaktifkan admin."
    peran = _PERAN.get()
    if peran is not None and peran not in _daftar_env("CHAT_PLACES_PERAN", "admin,user"):
        return "Pencarian tempat Google tidak tersedia untuk akun ini."
    if not places_google.kunci_api():
        return "Pencarian tempat Google belum dikonfigurasi (GOOGLE_PLACES_API_KEY kosong)."
    return None


def _tool_cari_tempat(kueri=None, lat=None, lon=None, radius_km=None, jenis=None, maks=None, urut="relevansi",
                      judul=None, actions=None) -> dict:
    if not (kueri or "").strip():
        return {"error": "kueri kosong -- isi nama/jenis tempat, mis. 'SPBU' atau 'rumah sakit'"}
    alasan = _places_aktif()
    if alasan:
        return {"error": alasan + " Sampaikan ke pengguna; jangan menebak lokasi tempat."}
    jejak = _JEJAK.get()
    maks_per = int(chat_kuota._f("CHAT_PLACES_MAKS_PER_PERTANYAAN", 5))
    if jejak is not None and maks_per > 0 and jejak["pencarian_places"] >= maks_per:
        return {"error": f"Batas {maks_per} pencarian tempat per pertanyaan tercapai -- simpulkan dari hasil yg ada."}
    try:
        lat = float(lat) if lat is not None else None
        lon = float(lon) if lon is not None else None
    except (TypeError, ValueError):
        return {"error": "lat/lon harus angka (derajat desimal)"}
    try:  # validasi SEBELUM mengirim: '5 km' dsb. -> error ke model, tidak ditagih
        radius_km = float(radius_km) if radius_km not in (None, "") else None
        maks = int(maks) if maks not in (None, "") else None
    except (TypeError, ValueError):
        return {"error": "radius_km harus angka (km) dan maks bilangan bulat"}
    if (lat is None) != (lon is None) or (lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180)):
        return {"error": "Isi lat DAN lon (derajat desimal, WGS84), atau kosongkan keduanya"}
    def _tagih():
        if jejak is not None:  # permintaan yg sampai ke Google ditagih walau hasilnya kosong/ditolak
            with _KUNCI_JEJAK:  # tool bisa jalan paralel
                jejak["pencarian_places"] += 1
                jejak["biaya_usd"] += chat_kuota.harga_places()

    try:
        tempat = places_google.cari(kueri, lat, lon, radius_km, jenis, maks, urut_jarak=urut == "jarak")
    except places_google.GalatPlaces as e:
        if e.terkirim:
            _tagih()
        return {"error": str(e)}
    _tagih()
    pusat = {"lat": lat, "lon": lon, "radius_km": radius_km or 10} if lat is not None else None
    if tempat:
        actions.append({"nama": "tampilkan_tempat", "argumen": {
            "id": uuid.uuid4().hex[:12], "judul": judul or kueri, "pusat": pusat, "atribusi": places_google.ATRIBUSI,
            "tempat": [{k: t.get(k) for k in ("nama", "alamat", "lat", "lon", "jenis", "jarak_km", "url_google_maps")}
                       for t in tempat]}})
    return {"atribusi": places_google.ATRIBUSI, "jumlah": len(tempat),
            "status": "ditampilkan di peta & kartu chat" if tempat else "tidak ada hasil",
            "tempat": [{k: t.get(k) for k in ("nama", "alamat", "jarak_km", "jenis", "status")} for t in tempat],
            "catatan": ("Data Google Maps: sebut sebagai sumber; jangan diekspor (Excel/SHP/laporan tabel) dan "
                        "jangan dipakai utk analisis spasial di database.")}


# Rute jalan sungguhan (bukan garis lurus). Angka utk model dari OSRM (server demo
# publik, data OpenStreetMap -- pola sama dgn scripts/build_analisis_klaster_subklaster.py);
# peta menggambar rute Google Directions di browser (kunci Maps JS yg sudah ada),
# geometri OSRM jadi cadangan bila Google gagal.
_OSRM_RUTE = "https://router.project-osrm.org/route/v1/driving"
_MAKS_TUJUAN_RUTE = 5
_GEOD = Geod(ellps="WGS84")


def _titik_rute(t, peran: str):
    if not isinstance(t, dict):
        return None, f"{peran} harus objek {{nama, lat, lon}}"
    try:
        lat, lon = float(t.get("lat")), float(t.get("lon"))
    except (TypeError, ValueError):
        return None, f"{peran} '{t.get('nama')}' tidak punya lat/lon angka -- ambil koordinatnya dulu lewat jalankan_query_sql"
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, f"{peran} '{t.get('nama')}': koordinat di luar rentang (lat {lat}, lon {lon}) -- lat/lon tertukar?"
    return {"nama": str(t.get("nama") or peran), "lat": lat, "lon": lon}, None


def _tool_rute_jalan(asal=None, tujuan=None, actions=None) -> dict:
    a, err = _titik_rute(asal, "asal")
    if err:
        return {"error": err}
    daftar = tujuan if isinstance(tujuan, list) else [tujuan]
    if len(daftar) > _MAKS_TUJUAN_RUTE:
        return {"error": f"Maksimal {_MAKS_TUJUAN_RUTE} tujuan per panggilan -- pilih yang terdekat dulu."}
    titik = []
    for t in daftar:
        b, err = _titik_rute(t, "tujuan")
        if err:
            return {"error": err}
        titik.append(b)
    if not titik:
        return {"error": "tujuan kosong"}
    hasil = []
    for b in titik:
        garis_lurus_km = round(_GEOD.inv(a["lon"], a["lat"], b["lon"], b["lat"])[2] / 1000, 2)
        baris = {"tujuan": b["nama"], "jarak_garis_lurus_km": garis_lurus_km}
        try:
            r = requests.get(f"{_OSRM_RUTE}/{a['lon']},{a['lat']};{b['lon']},{b['lat']}",
                             params={"overview": "full", "geometries": "geojson"}, timeout=8)
            d = r.json()
            if d.get("code") != "Ok":
                raise ValueError(d.get("message") or d.get("code"))
            rt = d["routes"][0]
            baris.update(jarak_jalan_km=round(rt["distance"] / 1000, 2), waktu_tempuh_menit=round(rt["duration"] / 60),
                         geometri_osrm=rt["geometry"]["coordinates"])
        except Exception as e:
            baris.update(jarak_jalan_km=None, waktu_tempuh_menit=None, geometri_osrm=None,
                         catatan=f"rute jalan OSRM tidak ditemukan/terjangkau ({str(e)[:80]})")
        hasil.append({**b, **baris})
    actions.append({"nama": "tampilkan_rute_jalan", "argumen": {
        "id": f"rute-{int(time.time() * 1000)}", "asal": a, "tujuan": hasil}})
    return {
        "status": "rute digambar di peta (berlabel); tombol 'Buka di Google Maps' tersedia per tujuan",
        "asal": a["nama"],
        "rute": [{k: v for k, v in h.items() if k not in ("geometri_osrm", "lat", "lon", "nama")} for h in hasil],
        "sumber_angka": "OSRM (OpenStreetMap), mobil, tanpa lalu lintas. Garis di peta digambar dari Google "
                        "Directions bila tersedia, sehingga angka di popup peta bisa sedikit berbeda.",
    }


def _kunci_nama(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _tool_analisis_kabupaten(nama=None, provinsi=None, actions=None) -> dict:
    """Profil + overlay awal satu kab/kota. Semua angka dari tabel/fungsi yang sudah
    tervalidasi di aplikasi (kemantapan_ijd_2026, _program_indikator_jalan,
    usulan_inpres, NPR benchmark, cer_awp1_koridor, map_layers); model hanya
    menarasikan. Bagian penilaian (NPR, CER) disembunyikan utk akun umum."""
    import app  # lazy: hindari circular import
    from wilayah_cocok import PencocokKabupaten  # scripts/ sudah di sys.path oleh app.py

    if not nama:
        return {"error": "nama kabupaten/kota diperlukan"}
    catatan = []
    with db_cursor() as cur:
        cur.execute("SELECT DISTINCT kode_provinsi, provinsi, kode_kabupaten, kabupaten_kota FROM penduduk_kecamatan")
        master = cur.fetchall()
        m = PencocokKabupaten(master).cari(provinsi, nama)
        if not m:
            kandidat = [r["kabupaten_kota"] for r in master if _kunci_nama(nama).replace("kabupaten", "").replace("kota", "")
                        in _kunci_nama(r["kabupaten_kota"])][:8]
            return {"error": f"Kab/kota '{nama}' tidak ditemukan atau ambigu.", "kandidat": kandidat}
        kode_kab, kode_prov = int(m["kode_kabupaten"]), int(m["kode_provinsi"])
        jenis = "Kota" if kode_kab % 100 >= 71 else "Kabupaten"
        nama_kab = re.sub(r"^(KABUPATEN|KOTA)\s+", "", str(m["kabupaten_kota"]).strip(), flags=re.I).title()
        label = f"{jenis} {nama_kab}"
        nama_prov = str(m["provinsi"]).strip()
        tanpa_jenis = not re.search(r"(?i)\b(kab\.?|kabupaten|kota)\b", str(nama))
        kembar_kota = any(int(r["kode_kabupaten"]) % 100 >= 71 and int(r["kode_kabupaten"]) != kode_kab
                          and _kunci_nama(re.sub(r"(?i)^(kota|kabupaten)\s+", "", r["kabupaten_kota"])) == _kunci_nama(nama_kab)
                          for r in master)
        if tanpa_jenis and jenis == "Kabupaten" and kembar_kota:
            catatan.append(f"'{nama}' dibaca sbg {label}; ada juga Kota {nama_kab} -- sebut 'Kota {nama_kab}' bila itu yang dimaksud.")

        # Profil wilayah
        cur.execute("SELECT count(*) AS kec, SUM(jumlah_penduduk) AS pend FROM penduduk_kecamatan WHERE kode_kabupaten=%s", (kode_kab,))
        p = cur.fetchone()
        cur.execute("""SELECT SUM(ST_Area(geom::geography)) / 1e6 AS luas,
                              ST_XMin(ST_Extent(geom)) x1, ST_YMin(ST_Extent(geom)) y1, ST_XMax(ST_Extent(geom)) x2, ST_YMax(ST_Extent(geom)) y2
                       FROM map_layers WHERE provinsi='BATAS KABUPATEN' AND attrs->>'KODE_KABUPATEN' = %s""", (str(kode_kab),))
        g = cur.fetchone()
        ind = app._program_indikator_jalan(cur)
        ij, nas = ind["kab"].get(kode_kab, {}), ind["nasional"]
        jaringan = {k: ij.get(k) for k in ("panjang_jalan_km", "kemantapan_pct", "kepadatan_jalan", "kerapatan_jalan")}
        for k in ("kemantapan_pct", "kepadatan_jalan", "kerapatan_jalan"):
            jaringan[f"indeks_{k}"] = round(ij[k] / nas[k], 2) if ij.get(k) is not None and nas.get(k) else None
        jaringan["nasional"] = nas
        jaringan["sumber"] = "jalan daerah kab/kota, data kemantapan IJD 2026; indeks = nilai ÷ nasional"

        # Usulan IJD 2026
        cur.execute("""SELECT count(*) n, count(*) FILTER (WHERE seleksi_sistem='LULUS') lulus,
                              round(SUM(panjang_penanganan_pemda)::numeric, 1) km, SUM(alokasi_usulan_pemda) rp
                       FROM usulan_inpres WHERE kode_kabupaten=%s""", (kode_kab,))
        u = cur.fetchone()
        cur.execute("SELECT jenis_penanganan j, count(*) n FROM usulan_inpres WHERE kode_kabupaten=%s GROUP BY 1 ORDER BY 2 DESC", (kode_kab,))
        usulan = {"jumlah": u["n"], "lulus_seleksi_sistem": u["lulus"], "panjang_penanganan_km": float(u["km"] or 0),
                  "alokasi_usulan_pemda_rp": int(u["rp"] or 0), "per_jenis": {r["j"]: r["n"] for r in cur.fetchall()}}
        if u["n"] and not _tanpa_penilaian():
            cur.execute("SELECT * FROM usulan_inpres WHERE kode_kabupaten=%s LIMIT 1", (kode_kab,))
            bm = app._npr_benchmark_kabupaten(cur.fetchone(), None)
            usulan["npr_weighted_average_kabupaten"] = bm["npr_wa"]
            usulan["npr_rata_rata"] = bm["npr_rata_rata"]

        # Konektivitas spasial: simpul & koridor di dalam poligon kab/kota
        cur.execute("""WITH k AS (SELECT ST_Union(geom) g FROM map_layers WHERE provinsi='BATAS KABUPATEN' AND attrs->>'KODE_KABUPATEN'=%s)
                       SELECT m.provinsi, m.layer, count(*) n FROM map_layers m, k
                       WHERE ((m.provinsi='BANDARA' AND m.layer='Bandara') OR (m.provinsi='PELABUHAN' AND m.layer='Pelabuhan Nasional')
                              OR m.layer='PETA KORIDOR' OR (m.provinsi='JALAN NASIONAL' AND m.layer='Jalan Nasional')
                              OR (m.provinsi='JALAN TOL' AND m.layer LIKE 'Rencana Umum%%'))
                         AND m.geom && k.g AND ST_Intersects(m.geom, k.g)
                       GROUP BY 1, 2""", (str(kode_kab),))
        sp = {f"{r['provinsi']} / {r['layer']}": r["n"] for r in cur.fetchall()}
        konektivitas = {"bandara": sp.get("BANDARA / Bandara", 0), "pelabuhan_nasional": sp.get("PELABUHAN / Pelabuhan Nasional", 0),
                        "ruas_jalan_nasional": sp.get("JALAN NASIONAL / Jalan Nasional", 0),
                        "ruas_tol_rencana_umum": sp.get("JALAN TOL / Rencana Umum Jalan Tol (JBH 2023)", 0),
                        "ruas_peta_koridor": sum(v for k, v in sp.items() if k.endswith("/ PETA KORIDOR")),
                        "metode": "fitur yang beririsan dgn poligon batas kab/kota"}

        # Riwayat Program IJD & CER AWP-1
        cur.execute("SELECT count(*) n, round(SUM(alokasi_rp)/1e9, 1) m, round(SUM(panjang_jalan_km)::numeric, 1) km FROM program_ijd_riwayat WHERE kode_kabupaten=%s", (kode_kab,))
        pr = cur.fetchone()
        program = {"kegiatan_2023_2026": pr["n"], "alokasi_rp_miliar": float(pr["m"] or 0), "panjang_jalan_km": float(pr["km"] or 0)}
        cer = None
        if not _tanpa_penilaian():
            cur.execute("SELECT to_regclass('public.cer_awp1_koridor') t")
            if cur.fetchone()["t"]:
                cur.execute("""SELECT no_koridor, nama_koridor, round(cer_score::numeric, 2) cer, peringkat_cer,
                                      round(tot_score::numeric, 3) tot FROM cer_awp1_koridor
                               WHERE kode_kabupaten=%s ORDER BY cer_score DESC LIMIT 5""", (kode_kab,))
                top = [dict(r) for r in cur.fetchall()]
                cur.execute("SELECT count(*) n FROM cer_awp1_koridor WHERE kode_kabupaten=%s", (kode_kab,))
                cer = {"jumlah_koridor": cur.fetchone()["n"], "teratas_menurut_cer": top,
                       "catatan": "model eksperimental AWP-1, CER = manfaat ÷ biaya relatif; terpisah dari skor IJD"}

        # Overlay awal: nama layer persis dari map_layer_meta (tidak ditebak model)
        lapis = []
        cur.execute("""SELECT provinsi, kabupaten, layer FROM map_layer_meta
                       WHERE provinsi='BATAS KECAMATAN' AND lower(kabupaten)=lower(%s) AND lower(layer)=lower(%s)""", (nama_prov, label))
        lapis += cur.fetchall()
        cur.execute("""SELECT provinsi, kabupaten, layer FROM map_layer_meta
                       WHERE lower(provinsi)=lower(%s) AND lower(kabupaten)=lower(%s)
                         AND (layer ~* '^jalan' OR layer = 'PETA KORIDOR') ORDER BY layer = 'PETA KORIDOR', layer LIMIT 3""",
                    (nama_prov, label))
        lapis += cur.fetchall()
        cur.execute("SELECT 1 FROM map_layer_meta WHERE provinsi='JALAN NASIONAL' AND kabupaten='' AND layer='Jalan Nasional'")
        if cur.fetchone():
            lapis.append({"provinsi": "JALAN NASIONAL", "kabupaten": nama_prov.title().replace("Dki", "DKI").replace("Di ", "DI "),
                          "layer": "Jalan Nasional"})
    if not any(l["provinsi"] == "BATAS KECAMATAN" for l in lapis):
        catatan.append("Layer batas kecamatan utk wilayah ini tidak ditemukan.")
    if actions is not None:
        for l in lapis:
            actions.append({"nama": "tampilkan_layer_peta_overlay",
                            "argumen": {"provinsi": l["provinsi"], "kabupaten": l["kabupaten"], "layer": l["layer"]}})
        if usulan["jumlah"]:
            actions.append({"nama": "tampilkan_usulan_kabupaten", "argumen": {"kode_kabupaten": kode_kab, "kabupaten_kota": m["kabupaten_kota"]}})
        if g and g["x1"] is not None:
            actions.append({"nama": "zoom_ke_bbox", "argumen": {"barat": g["x1"], "selatan": g["y1"], "timur": g["x2"], "utara": g["y2"]}})
    hasil = {
        "wilayah": {"nama": label, "provinsi": nama_prov, "kode_kabupaten": kode_kab, "kode_provinsi": kode_prov,
                    "jumlah_kecamatan": p["kec"], "penduduk": int(p["pend"] or 0),
                    "luas_km2": round(float(g["luas"]), 1) if g and g["luas"] else None},
        "jaringan_jalan": jaringan, "usulan_ijd_2026": usulan, "konektivitas": konektivitas,
        "riwayat_program_ijd": program, "overlay_dinyalakan": [f"{l['provinsi']} / {l['kabupaten']} / {l['layer']}" for l in lapis],
        "catatan": catatan,
    }
    if cer is not None:
        hasil["cer_awp1"] = cer
    return hasil


CHAT_TOOLS += [{
    "type": "function",
    "function": {
        "name": "rute_jalan",
        "description": (
            "Menghitung & menggambar RUTE JALAN sungguhan (bukan garis lurus) dari satu titik asal ke 1-5 titik "
            "tujuan: jarak tempuh jalan (km) dan waktu tempuh mobil (menit, tanpa lalu lintas) dari OSRM/"
            "OpenStreetMap, lalu rute digambar di peta lewat Google Directions beserta label & tombol buka di "
            "Google Maps. Ambil koordinat asal/tujuan dulu (mis. jalankan_query_sql ST_Y(geom) lat, ST_X(geom) lon)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "asal": {"type": "object", "properties": {
                    "nama": {"type": "string"}, "lat": {"type": "number"}, "lon": {"type": "number"}},
                    "required": ["nama", "lat", "lon"]},
                "tujuan": {"type": "array", "items":{"type": "object", "properties": {
                    "nama": {"type": "string"}, "lat": {"type": "number"}, "lon": {"type": "number"}},
                    "required": ["nama", "lat", "lon"]}},
            },
            "required": ["asal", "tujuan"],
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "baca_catatan_pengetahuan",
        "description": (
            "Membaca satu CATATAN SUMBER DATA (tabel/kolom/layer yang benar utk satu topik, sudah diverifikasi). "
            "Daftar nama catatan ada di system prompt. Panggil bila pertanyaan menyangkut topik yang catatannya "
            "belum disisipkan, SEBELUM menyusun query."
        ),
        "parameters": {
            "type": "object",
            "properties": {"nama": {"type": "string", "description": "Nama catatan dlm kurung siku, mis. 'pelabuhan'"}},
            "required": ["nama"],
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "baca_dokumen_lampiran",
        "description": (
            "Membaca teks PDF yang DILAMPIRKAN pengguna di percakapan ini (lihat lampiran_pengguna di konteks). "
            "Baca per rentang halaman (maks ~14.000 karakter per panggilan, ikuti 'lanjutan' bila perlu) atau "
            "cari kata kunci (beberapa kata dipisah koma) utk menemukan halaman relevan di dokumen panjang. "
            "Data tabel/SHP lampiran TIDAK dibaca dgn tool ini, tapi dgn jalankan_query_sql."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "file_id PDF dari lampiran_pengguna"},
                "halaman_mulai": {"type": "integer", "description": "Halaman awal (1 = pertama). Default 1."},
                "halaman_akhir": {"type": "integer", "description": "Halaman akhir (default halaman_mulai+9)."},
                "cari": {"type": "string", "description": "Kata kunci, mis. 'jalan, preservasi'. Bila diisi, mengembalikan cuplikan per halaman."},
            },
            "required": ["file_id"],
        },
    },
}]


def _tool_baca_dokumen_lampiran(file_id=None, halaman_mulai=None, halaman_akhir=None, cari=None) -> dict:
    if not file_id or file_id not in _LAMPIRAN_PDF.get():
        return {"error": "file_id bukan PDF yang dilampirkan di percakapan ini (lihat lampiran_pengguna di konteks)."}
    import chat_unggahan
    return chat_unggahan.baca_pdf(file_id, halaman_mulai, halaman_akhir, cari)


CHAT_TOOL_DISPATCH = {
    "baca_dokumen_lampiran": _tool_baca_dokumen_lampiran,
    "cari_usulan_inpres": _tool_cari_usulan_inpres,
    "detail_usulan_inpres": _tool_detail_usulan_inpres,
    "analisa_geometri_kml_usulan": _tool_analisa_geometri_kml_usulan,
    "daftar_tabel_database": _tool_daftar_tabel_database,
    "jalankan_query_sql": _tool_jalankan_query_sql,
    "hitung_skor_ijd_usulan": _tool_hitung_skor_ijd_usulan,
    "daftar_layer_peta_overlay": _tool_daftar_layer_peta_overlay,
    "analisa_spasial_usulan": _tool_analisa_spasial_usulan,
    "tampilkan_layer_batas_administratif_usulan": _tool_tampilkan_layer_batas_administratif_usulan,
    "tampilkan_tabel": _tool_tampilkan_tabel,
    "buat_grafik": _tool_buat_grafik,
    "tampilkan_di_peta": _tool_tampilkan_di_peta,
    "buat_laporan": _tool_buat_laporan,
    "buat_gambar_grafik": _tool_buat_gambar_grafik,
    "buat_excel": _tool_buat_excel,
    "buat_shp": _tool_buat_shp,
    "cari_tempat": _tool_cari_tempat,
    "tampilkan_layer_peta": _tool_tampilkan_layer_peta,
    "analisis_kabupaten": _tool_analisis_kabupaten,
    "baca_catatan_pengetahuan": _tool_baca_catatan_pengetahuan,
    "rute_jalan": _tool_rute_jalan,
    # "tampilkan_usulan_di_peta" SENGAJA tidak didaftarkan di sini -- ada di
    # CLIENT_ACTION_TOOLS, diteruskan ke frontend lewat _run_tool_call, bukan
    # dieksekusi di server.
}


def _chat_system_text(context: Optional[dict], has_search: bool = False, dengan_catatan: bool = True) -> str:
    system_text = CHAT_SYSTEM_PROMPT + (CHAT_SEARCH_AVAILABLE_NOTE if has_search else CHAT_SEARCH_UNAVAILABLE_NOTE)
    if _tanpa_penilaian():
        system_text += ("\n\nPENGGUNA INI AKUN UMUM (Sikon): jangan menghitung, menyebut, atau menebak skor/"
                        "penilaian/peringkat IJD (skor teknokratis A-E, NPR, prioritas nasional, penilaian "
                        "Bappenas). Data usulan dan data sektor lain tetap boleh dijawab.")
    if dengan_catatan:
        system_text += _CATATAN.get()
    if context:
        system_text += "\n\n" + _teks_konteks(context)
    return system_text


def _teks_konteks(context: dict) -> str:
    return "Konteks aplikasi saat ini (JSON):\n" + json.dumps(context, ensure_ascii=False)


def _run_tool_call(name: str, args: dict, actions: list) -> dict:
    """actions: akumulator per-request (dibuat baru di tiap _call_* provider,
    BUKAN global module-level -- FastAPI bisa melayani beberapa /api/chat
    bersamaan, global mutable di sini akan tercampur antar request). Tool
    CLIENT_ACTION_TOOLS dicatat ke sini dan dibalas dgn status sukses palsu
    supaya model tetap lanjut menyusun kalimat penutup wajar (bukan menunggu
    hasil eksekusi UI yang memang tidak/belum terjadi saat ini)."""
    jejak = _JEJAK.get()
    _lapor(_LABEL_TOOL.get(name, "Menjalankan " + name.replace("_", " ")))
    if jejak is not None:
        jejak["tools"].append(name)
        if name == "jalankan_query_sql" and (args or {}).get("sql"):
            jejak["sql"].append(str(args["sql"]))
    if name in CLIENT_ACTION_TOOLS:
        actions.append({"nama": name, "argumen": args})
        return {"status": "diteruskan_ke_frontend_untuk_dieksekusi"}
    hasil = _jalankan_tool(name, args, actions)
    if jejak is not None and isinstance(hasil, dict):  # utk _periksa_jawaban (Tahap 3)
        n = hasil.get("jumlah_baris", hasil.get("total_ditemukan"))
        # agregat bernilai nol (COUNT/SUM dgn filter salah tulis -> 1 baris berisi 0): perlakukan spt kosong
        prat = hasil.get("pratinjau_baris") or []
        if n == 1 and prat and all((v in (0, None)) for v in prat[0].values() if not isinstance(v, str)) \
                and any(not isinstance(v, str) for v in prat[0].values()):
            n = 0
        jejak["hasil"].append({"tool": name, "n": n, "error": hasil.get("error")})
    if jejak is not None:
        langkah = _langkah_ringkas(name, args, hasil)
        if langkah:
            jejak["langkah"].append(langkah)
    rekam = _HASIL_TOOL.get()
    if rekam is not None:
        rekam.append(json.dumps(jsonable_encoder(hasil), ensure_ascii=False, default=str)[:200000])
    return hasil


def _jalankan_tool(name: str, args: dict, actions: list) -> dict:
    fn = CHAT_TOOL_DISPATCH.get(name)
    if fn is None:
        return {"error": "fungsi tidak dikenal"}
    if name in _TOOLS_PENILAIAN and _tanpa_penilaian():
        return {"error": "Akun umum tidak memiliki akses ke skor/penilaian IJD. Sampaikan ke pengguna bahwa "
                         "informasi ini hanya tersedia di SiJalan untuk akun yang berwenang."}
    try:
        if name in _TOOLS_NEED_ACTIONS_PARAM:
            return fn(actions=actions, **args)
        return fn(**args)
    except (TypeError, ValueError) as e:  # argumen tak dikenal / angka tak valid ('5 km') -> balas error, bukan crash
        return {"error": f"Argumen fungsi {name} tidak valid: {e}"}


# Analisis lintas data butuh banyak langkah (katalog -> kolom -> query -> tabel/grafik/peta/laporan).
_MAKS_PUTARAN_TOOL = 12

# Model sering meminta beberapa tool sekaligus dalam satu putaran (mis. 3 query yg tak saling bergantung).
# Dulu dijalankan berurutan; kini paralel (maks CHAT_TOOL_PARALEL thread). Semua tool baca-saja & membuka
# db_cursor() sendiri (pool PG_POOL_MAX=10 per proses), jadi aman berjalan bersamaan.
# - contextvars (pengguna, peran, jejak, lampiran, laporan langkah, tombol Hentikan) TIDAK diwariskan ke thread
#   pool -> tiap tugas dijalankan dlm salinan konteks thread pemanggil (copy_context).
# - Tiap pemanggilan punya daftar aksi sendiri, lalu digabung sesuai URUTAN permintaan model -> kartu di chat
#   tetap berurutan & deterministik walau selesainya acak.
_KUNCI_JEJAK = threading.Lock()  # penambahan angka di jejak dari thread tool (mis. biaya Places)


def _jalankan_tool_berurutan_atau_paralel(panggilan: list, actions: list) -> list:
    """panggilan = [(nama, args)] -> [hasil] dgn urutan sama. Satu panggilan -> langsung, tanpa thread."""
    if len(panggilan) <= 1:
        return [_run_tool_call(n, a, actions) for n, a in panggilan]
    maks = max(1, int(chat_kuota._f("CHAT_TOOL_PARALEL", 4)))
    aksi_per = [[] for _ in panggilan]

    def satu(i):
        nama, args = panggilan[i]
        return _run_tool_call(nama, args, aksi_per[i])

    with ThreadPoolExecutor(max_workers=min(maks, len(panggilan)), thread_name_prefix="chat-tool") as ex:
        masa_depan = [ex.submit(contextvars.copy_context().run, satu, i) for i in range(len(panggilan))]
        hasil = []
        for f in masa_depan:
            try:
                hasil.append(f.result())
            except Exception as e:  # satu tool rusak tidak boleh menjatuhkan tool lain dlm putaran yg sama
                hasil.append({"error": f"Fungsi gagal: {e}"})
    for a in aksi_per:
        actions.extend(a)
    return hasil


def _call_openai_compatible(provider: str, api_url: str, api_key: str, model: str, messages: List, context: Optional[dict]) -> tuple:
    """Chat Completions-compatible provider tanpa pencarian web (Groq, Grok/xAI, DeepSeek).
    Return (teks, actions) -- actions dikumpulkan baru per panggilan (lihat
    _run_tool_call), bukan global module-level."""
    actions: list = []
    chat_messages = [{"role": "system", "content": _chat_system_text(context)}]
    chat_messages += [{"role": m.role, "content": m.text} for m in messages]
    tools_aktif = _chat_tools_aktif(messages, context)
    dibatasi = False

    for _ in range(_MAKS_PUTARAN_TOOL):  # batas jumlah putaran pemanggilan fungsi, cegah loop tak berujung
        alasan = None if dibatasi else _batas_habis()
        if alasan:  # simpulkan dari yg sudah ada, tanpa tool lagi
            chat_messages.append({"role": "user", "content": _PESAN_BATAS.format(alasan=alasan)})
            dibatasi = True
        try:
            resp = requests.post(
                api_url,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                json={"model": model, "messages": chat_messages, "tools": tools_aktif,
                      "tool_choice": "none" if dibatasi else "auto"},
                timeout=120,
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            detail = e.response.text if getattr(e, "response", None) is not None else str(e)
            raise RuntimeError(f"{provider}: {detail}")

        data = resp.json()
        usage = data.get("usage") or {}
        # cache otomatis provider: DeepSeek prompt_cache_hit_tokens, OpenAI/Groq/Grok prompt_tokens_details
        _catat_token(usage.get("prompt_tokens"), usage.get("completion_tokens"),
                     usage.get("prompt_cache_hit_tokens") or (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
                     model=model)
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"{provider}: tidak mengembalikan jawaban")
        message = choices[0]["message"]

        tool_calls = message.get("tool_calls")
        if not tool_calls:
            text = message.get("content") or ""
            if not text:
                raise RuntimeError(f"{provider}: jawaban kosong")
            return text, actions
        if dibatasi:
            raise _BatasPertanyaan(f"{provider}: tetap memanggil fungsi setelah batas pertanyaan tercapai")

        chat_messages.append(message)
        panggilan = []
        for tc in tool_calls:
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            panggilan.append((tc["function"]["name"], args))
        for tc, result in zip(tool_calls, _jalankan_tool_berurutan_atau_paralel(panggilan, actions)):
            chat_messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": json.dumps(jsonable_encoder(result), ensure_ascii=False),
            })

    raise RuntimeError(f"{provider}: terlalu banyak pemanggilan fungsi")


OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
# Format tool Responses API berbeda dari Chat Completions: rata (flat), bukan
# dibungkus {"function": {...}}. web_search_preview adalah tool bawaan OpenAI
# yang berjalan di sisi mereka — tidak perlu didaftarkan di CHAT_TOOL_DISPATCH.
OPENAI_RESPONSES_TOOLS = [{"type": "web_search_preview"}] + [
    {"type": "function", "name": t["function"]["name"], "description": t["function"]["description"], "parameters": t["function"]["parameters"]}
    for t in CHAT_TOOLS
]


def _call_openai_responses(api_key: str, model: str, messages: List, context: Optional[dict]) -> tuple:
    """OpenAI Responses API — satu-satunya provider yang benar-benar mendukung
    pencarian internet (web_search_preview) digabung dengan tool database/KML kita."""
    actions: list = []
    input_items = [{"role": m.role, "content": m.text} for m in messages]

    for _ in range(_MAKS_PUTARAN_TOOL):  # batas jumlah putaran pemanggilan fungsi, cegah loop tak berujung
        alasan = _batas_habis()
        if alasan:
            raise _BatasPertanyaan(f"Batas {alasan} untuk satu pertanyaan tercapai")
        try:
            resp = requests.post(
                OPENAI_RESPONSES_URL,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "instructions": _chat_system_text(context, has_search=True),
                    "input": input_items,
                    "tools": [OPENAI_RESPONSES_TOOLS[0]] + [t for t in OPENAI_RESPONSES_TOOLS[1:]
                                                            if t["name"] in _nama_tool_aktif(messages, context)],
                },
                timeout=120,
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            detail = e.response.text if getattr(e, "response", None) is not None else str(e)
            raise RuntimeError(f"OpenAI: {detail}")

        data = resp.json()
        usage = data.get("usage") or {}
        _catat_token(usage.get("input_tokens"), usage.get("output_tokens"),
                     (usage.get("input_tokens_details") or {}).get("cached_tokens"), model=model)
        output = data.get("output") or []

        function_calls = [item for item in output if item.get("type") == "function_call"]
        if not function_calls:
            text = "".join(
                c.get("text", "")
                for item in output if item.get("type") == "message"
                for c in item.get("content", []) if c.get("type") == "output_text"
            )
            if not text:
                raise RuntimeError("OpenAI: jawaban kosong")
            return text, actions

        # Balas semua output turn ini (termasuk pemanggilan web_search_preview,
        # bila ada) lalu tambahkan function_call_output untuk tiap function_call.
        input_items.extend(output)
        for fc in function_calls:
            try:
                args = json.loads(fc.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            result = _run_tool_call(fc["name"], args, actions)
            input_items.append({
                "type": "function_call_output",
                "call_id": fc["call_id"],
                "output": json.dumps(jsonable_encoder(result), ensure_ascii=False),
            })

    raise RuntimeError("OpenAI: terlalu banyak pemanggilan fungsi")


def _openai_tools_to_gemini(tools: list) -> list:
    def upcase_types(schema):
        if not isinstance(schema, dict):
            return schema
        out = {}
        for k, v in schema.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.upper()
            elif k == "properties":
                out[k] = {pk: upcase_types(pv) for pk, pv in v.items()}
            elif k == "items":
                out[k] = upcase_types(v)
            else:
                out[k] = v
        return out

    return [{
        "function_declarations": [
            {"name": t["function"]["name"], "description": t["function"]["description"], "parameters": upcase_types(t["function"]["parameters"])}
            for t in tools
        ],
    }]


GEMINI_CHAT_TOOLS = _openai_tools_to_gemini(CHAT_TOOLS)


def _call_gemini(api_key: str, model: str, messages: List, context: Optional[dict]) -> tuple:
    actions: list = []
    api_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    contents = [{"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.text}]} for m in messages]

    for _ in range(_MAKS_PUTARAN_TOOL):  # batas jumlah putaran pemanggilan fungsi, cegah loop tak berujung
        alasan = _batas_habis()
        if alasan:
            raise _BatasPertanyaan(f"Batas {alasan} untuk satu pertanyaan tercapai")
        try:
            resp = requests.post(
                api_url,
                headers={"Content-Type": "application/json", "X-goog-api-key": api_key},
                json={
                    "system_instruction": {"parts": [{"text": _chat_system_text(context)}]},
                    "tools": _openai_tools_to_gemini(_chat_tools_aktif(messages, context)),
                    "contents": contents,
                },
                timeout=120,
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            detail = e.response.text if getattr(e, "response", None) is not None else str(e)
            raise RuntimeError(f"Gemini: {detail}")

        data = resp.json()
        um = data.get("usageMetadata") or {}
        _catat_token(um.get("promptTokenCount"), um.get("candidatesTokenCount"), um.get("cachedContentTokenCount"),
                     model=model)
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError("Gemini: tidak mengembalikan jawaban")
        parts = candidates[0].get("content", {}).get("parts", [])

        function_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not function_calls:
            text = "".join(p.get("text", "") for p in parts)
            if not text:
                raise RuntimeError("Gemini: jawaban kosong")
            return text, actions

        # Model bisa memanggil beberapa fungsi sekaligus dalam satu giliran — semua
        # harus dibalas dalam satu content "function", atau giliran berikutnya
        # kembali kosong karena Gemini masih menunggu jawaban yang belum terkirim.
        response_parts = [
            {"functionResponse": {"name": fc["name"], "response": jsonable_encoder(_run_tool_call(fc["name"], fc.get("args") or {}, actions))}}
            for fc in function_calls
        ]
        contents.append({"role": "model", "parts": parts})
        contents.append({"role": "function", "parts": response_parts})

    raise RuntimeError("Gemini: terlalu banyak pemanggilan fungsi")


CLAUDE_TOOLS = [
    {"name": t["function"]["name"], "description": t["function"]["description"], "input_schema": t["function"]["parameters"]}
    for t in CHAT_TOOLS
]

# ---------- Tool sesuai kebutuhan (hemat token, 8 Des 2026) ----------
# Definisi 23 tool ~9,8 rb token dikirim di SETIAP putaran. Kelompok di bawah jarang dipakai dan hanya
# disertakan bila pertanyaan (atau 2 sebelumnya) menyinggungnya -- sengaja longgar: salah ikut cuma
# beberapa ratus token, salah tidak ikut membuat model tak bisa memenuhi permintaan. Tool yg tak
# disertakan tetap dijalankan bila dipanggil (mis. dari riwayat): dispatch tidak bergantung daftar ini.
_KELOMPOK_TOOL = {
    "berkas": ({"buat_laporan", "buat_excel", "buat_shp", "buat_gambar_grafik"}, re.compile(
        r"\b(laporan|report|pdf|word|docx|dokumen|excel|xlsx|spreadsheet|lembar|sheet|shp|shapefile|gis|qgis|"
        r"arcgis|gambar|png|jpe?g|image|foto|unduh\w*|download|ekspor|export|simpan|file|berkas|markdown|md|"
        r"cetak|print|slide|presentasi|ppt|lampir\w*)\b", re.IGNORECASE)),
    "places": ({"cari_tempat"}, re.compile(
        r"\b(spbu|pom\s+bensin|pertamina|rumah\s+sakit|rs|rsud|puskesmas|klinik|apotek|dokter|hotel|penginapan|"
        r"homestay|restoran|rumah\s+makan|warung|kafe|cafe|pasar|mall|minimarket|indomaret|alfamart|atm|bank|"
        r"masjid|gereja|pura|vihara|sekolah|kampus|universitas|polisi|polsek|polres|damkar|pemadam|bengkel|"
        r"tempat|terdekat|sekitar|dekat|google\s*maps|fasilitas\s+umum|poi)\b", re.IGNORECASE)),
    "rute": ({"rute_jalan"}, re.compile(
        r"\b(rute|jarak|tempuh|perjalanan|menuju|arah|navigasi|osrm|directions|berkendara|mengemudi)\b",
        re.IGNORECASE)),
}
_TOOL_LAMPIRAN = {"baca_dokumen_lampiran"}  # hanya bila ada lampiran di konteks
_SEMUA_NAMA_TOOL = [t["function"]["name"] for t in CHAT_TOOLS]


def _nama_tool_aktif(messages: List, context: Optional[dict]) -> set:
    if os.getenv("CHAT_TOOL_SEMUA", "0").strip().lower() in ("1", "true", "ya", "on"):
        return set(_SEMUA_NAMA_TOOL)
    teks = " ".join([m.text for m in messages if m.role == "user"][-3:])
    mati = set()
    for nama, pola in _KELOMPOK_TOOL.values():
        if not pola.search(teks):
            mati |= nama
    if not (context or {}).get("lampiran_pengguna"):
        mati |= _TOOL_LAMPIRAN
    return set(_SEMUA_NAMA_TOOL) - mati


def _chat_tools_aktif(messages: List, context: Optional[dict]) -> list:
    aktif = _nama_tool_aktif(messages, context)
    return [t for t in CHAT_TOOLS if t["function"]["name"] in aktif]


def _claude_tools_aktif(messages: List, context: Optional[dict]) -> list:
    """Subset CLAUDE_TOOLS (urutan tetap, demi cache) dgn breakpoint cache di tool terakhir subset."""
    aktif = _nama_tool_aktif(messages, context)
    daftar = [{k: v for k, v in t.items() if k != "cache_control"} for t in CLAUDE_TOOLS if t["name"] in aktif]
    if daftar:
        daftar[-1] = {**daftar[-1], "cache_control": _CACHE_STATIS}
    return daftar
# prompt caching: definisi tool + system prompt statis sama di tiap permintaan -> di-cache
# Bagian statis (tools + system, ~15-22 rb token/putaran) di-cache 1 jam: dgn TTL bawaan 5 menit, jeda antar
# pertanyaan > 5 menit (lalu lintas staging) membuat prefiks ini ditulis ulang (1,25x) di tiap pertanyaan.
# Breakpoint 1 jam harus mendahului breakpoint 5 menit (pesan terakhir) -- urutan tools -> system -> messages.
_TTL_CACHE_STATIS = os.getenv("CHAT_CACHE_TTL", "1h").strip()
_CACHE_STATIS = {"type": "ephemeral", **({"ttl": _TTL_CACHE_STATIS} if _TTL_CACHE_STATIS in ("1h",) else {})}
CLAUDE_TOOLS[-1] = {**CLAUDE_TOOLS[-1], "cache_control": _CACHE_STATIS}


_CACHE = {"type": "ephemeral"}


def _dengan_cache_pesan_terakhir(pesan: list) -> list:
    """Salinan `pesan` dgn breakpoint cache di blok terakhir pesan terakhir (cache
    bertahap, standar AI §4.3): tiap putaran tool, riwayat + hasil tool putaran
    sebelumnya dibaca dari cache (~0,1x harga input), bukan dibayar penuh lagi.
    Riwayat asli tidak diubah, jadi breakpoint tetap 3 (tools, system, pesan
    terakhir) -- batas API 4. Pesan kosong/bentuk lain dibiarkan apa adanya."""
    if not pesan:
        return pesan
    akhir = pesan[-1]
    isi = akhir.get("content")
    if isinstance(isi, str):
        if not isi.strip():
            return pesan
        blok = [{"type": "text", "text": isi, "cache_control": _CACHE}]
    elif isinstance(isi, list) and isi and isinstance(isi[-1], dict):
        blok = list(isi[:-1]) + [{**isi[-1], "cache_control": _CACHE}]
    else:
        return pesan
    return list(pesan[:-1]) + [{**akhir, "content": blok}]


_POLA_KREDIT_HABIS = re.compile(r"credit balance|billing|insufficient|spending limit|quota", re.IGNORECASE)


class _ClaudeGagal(RuntimeError):
    """eskalasi=True -> pantas dicoba lagi dgn model Claude yg lebih besar (loop tool
    habis, jawaban kosong, model tak tersedia). False (kunci salah, kredit/kuota habis,
    server down) -> langsung ke provider berikutnya; model lain pun akan gagal sama."""

    def __init__(self, pesan: str, eskalasi: bool):
        super().__init__(pesan)
        self.eskalasi = eskalasi


# ---------- Pencarian internet (tool server Anthropic: web_search & web_fetch) ----------
# Dijalankan di server Anthropic, bukan di aplikasi ini -> tidak ada crawler/scraper sendiri.
# Hanya provider Claude; peran yg boleh diatur CHAT_WEB_PERAN. Hasil web SELALU diberi
# daftar sumber & label "belum diverifikasi" (standar AI A5).
_BLOK_DIKENAL = {"text", "tool_use", "thinking", "redacted_thinking"}


def _daftar_env(nama: str, bawaan: str = "") -> list:
    return [x.strip().lower() for x in (os.getenv(nama, bawaan) or "").split(",") if x.strip()]


# Tool web (versi dinamis) menambah ~7-11 rb token di SETIAP putaran tool walau tak dipakai -> hanya
# disertakan bila pertanyaan (atau 2 sebelumnya) memang menyinggung info di luar database.
_POLA_PERLU_WEB = re.compile(
    r"\b(berita|terbaru|terkini|internet|online|web|situs|website|google|sumber\s+(?:web|luar|berita)|"
    r"regulasi|peraturan|undang|permen|perpres|kebijakan\s+terbaru|harga|tarif|cuaca|kurs|update|"
    r"hari\s+ini|minggu\s+ini|bulan\s+ini|tahun\s+ini|sekarang|saat\s+ini|tren\s+global|referensi|https?://)",
    re.IGNORECASE)


def _perlu_web(teks_user: list) -> bool:
    if os.getenv("CHAT_WEB_SELALU", "0").strip().lower() in ("1", "true", "ya", "on"):
        return True
    return bool(_POLA_PERLU_WEB.search(" ".join(teks_user[-3:])))


def _web_aktif(teks_user: Optional[list] = None) -> bool:
    if os.getenv("CHAT_WEB", "1").strip().lower() in ("0", "false", "tidak", "off"):
        return False
    peran = _PERAN.get()
    if peran is not None and peran not in _daftar_env("CHAT_WEB_PERAN", "admin,user"):
        return False
    return teks_user is None or _perlu_web(teks_user)


def _tool_web() -> list:
    batas = {}
    izin, blokir = _daftar_env("CHAT_WEB_DOMAIN_IZIN"), _daftar_env("CHAT_WEB_DOMAIN_BLOKIR")
    if izin:
        batas["allowed_domains"] = izin
    elif blokir:  # API menolak keduanya sekaligus
        batas["blocked_domains"] = blokir
    maks = int(chat_kuota._f("CHAT_WEB_MAKS_PENCARIAN", 5))
    return [
        {"type": "web_search_20260318", "name": "web_search", "max_uses": maks, **batas},
        {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": maks, "citations": {"enabled": True},
         "max_content_tokens": 20000, **batas},
    ]


def _atr(obj, kunci, bawaan=None):
    """Baca field blok respons: objek SDK atau dict (tipe blok yg belum dikenal SDK lama)."""
    if isinstance(obj, dict):
        return obj.get(kunci, bawaan)
    return getattr(obj, kunci, bawaan)


def _blok_ke_param(blok):
    """Blok respons -> dict utk dikirim balik di riwayat. Hanya field yg memang ada di
    respons (exclude_unset): riwayat asisten harus dikirim balik APA ADANYA."""
    if isinstance(blok, dict):
        return blok
    return blok.model_dump(mode="json", exclude_unset=True)


def _konten_asisten(content: list) -> list:
    # Blok biasa dikirim balik sebagai objek SDK spt dulu; ada blok tool server -> semua jadi dict
    # supaya SDK versi lama (requirements.txt) tidak salah membaca tipe yg belum dikenalnya.
    if all(_atr(b, "type") in _BLOK_DIKENAL for b in content):
        return content
    return [_blok_ke_param(b) for b in content]


def _rekam_web(content: list, sumber: dict) -> None:
    """Catat pemakaian web dari satu respons: tool & langkah memori (jejak), teks kutipan
    sbg sumber pemeriksaan tabel (_HASIL_TOOL), dan URL utk daftar sumber jawaban."""
    jejak, rekam = _JEJAK.get(), _HASIL_TOOL.get()
    for b in content:
        tipe = _atr(b, "type")
        if tipe == "server_tool_use" and _atr(b, "name") in ("web_search", "web_fetch"):
            masukan = _atr(b, "input") or {}
            _lapor(_LABEL_TOOL[_atr(b, "name")])
            if jejak is not None:
                jejak["tools"].append(_atr(b, "name"))
                jejak["langkah"].append(f"- {_atr(b, 'name')}({json.dumps(masukan, ensure_ascii=False)[:200]})")
        elif tipe == "web_search_tool_result":
            hasil = _atr(b, "content")
            for h in hasil if isinstance(hasil, list) else []:
                if _atr(h, "url"):
                    sumber["hasil"].setdefault(_atr(h, "url"), _atr(h, "title") or _atr(h, "url"))
                    if rekam is not None:
                        rekam.append(str(_atr(h, "title") or ""))
        elif tipe == "web_fetch_tool_result":
            hasil = _atr(b, "content")
            if _atr(hasil, "url"):
                dok = _atr(hasil, "content")
                sumber["hasil"].setdefault(_atr(hasil, "url"), _atr(dok, "title") or _atr(hasil, "url"))
        elif tipe == "text":
            for c in _atr(b, "citations") or []:
                if _atr(c, "url"):
                    sumber["dikutip"].setdefault(_atr(c, "url"), _atr(c, "title") or _atr(c, "url"))
                if rekam is not None and _atr(c, "cited_text"):
                    rekam.append(str(_atr(c, "cited_text")))


def _teks_sumber_web(sumber: dict) -> str:
    daftar = sumber["dikutip"] or dict(list(sumber["hasil"].items())[:5])
    if not daftar:
        return ""
    baris = [f"- [{(judul or url).replace('[', '(').replace(']', ')')}]({url})" for url, judul in daftar.items()]
    return "\n\n**Sumber web** (belum diverifikasi, bukan data resmi aplikasi):\n" + "\n".join(baris)


_EFFORT_BAWAAN = {"ringan": "low", "sedang": "medium", "berat": "medium"}
# Teks memuat "tidak diizinkan" -> cocok _POLA_PENOLAKAN, jadi pemeriksa jawaban tidak meminta revisi.
_PESAN_PENOLAKAN_MODEL = {
    "cyber": ("Maaf, permintaan ini tidak diizinkan: menyangkut data keamanan sistem (akun, kata sandi, kredensial) "
              "dan ditolak oleh pengaman model AI. Data seperti itu tidak ditampilkan lewat asisten."),
    None: ("Maaf, permintaan ini tidak diizinkan oleh pengaman model AI. Bila ini pertanyaan analisis yang wajar, "
           "coba ubah kalimatnya atau sebutkan data aplikasi yang dimaksud."),
}


def _effort_model(model: str) -> Optional[str]:
    """Effort per tingkat (env CHAT_EFFORT_RINGAN/_SEDANG/_BERAT; kosong = bawaan model). Sonnet 5.5
    bawaannya 'high'; Anthropic menyarankan 'medium' utk alur multi-langkah dgn tool & 'low' utk chat."""
    tingkat = next((t for t in _TINGKAT_MODEL if _model_tingkat(t) == model), "berat")
    nilai = os.getenv(f"CHAT_EFFORT_{tingkat.upper()}", _EFFORT_BAWAAN[tingkat]).strip().lower()
    return nilai if nilai in ("low", "medium", "high", "xhigh", "max") else None


def _call_claude(api_key: str, model: str, messages: List, context: Optional[dict]) -> tuple:
    actions: list = []
    client = anthropic.Anthropic(api_key=api_key, timeout=300.0)
    claude_messages = [{"role": m.role, "content": m.text} for m in messages]
    web = _web_aktif([m.text for m in messages if m.role == "user"])
    tools_app = _claude_tools_aktif(messages, context)
    sumber = {"dikutip": {}, "hasil": {}}
    dibatasi = False

    for _ in range(_MAKS_PUTARAN_TOOL):  # batas jumlah putaran pemanggilan fungsi, cegah loop tak berujung
        alasan = None if dibatasi else _batas_habis()
        if alasan:  # standar AI A10: simpulkan dari yg sudah ada, tanpa tool lagi
            claude_messages.append({"role": "user", "content": _PESAN_BATAS.format(alasan=alasan)})
            dibatasi = True
        system_blocks = [{"type": "text", "text": _chat_system_text(None, has_search=web, dengan_catatan=False),
                          "cache_control": _CACHE_STATIS}]
        if _CATATAN.get():  # catatan topik berbeda per pertanyaan -> di LUAR blok yg di-cache
            system_blocks.append({"type": "text", "text": _CATATAN.get().strip()})
        if context:  # konteks rute berubah-ubah -> di LUAR blok yg di-cache
            system_blocks.append({"type": "text", "text": _teks_konteks(context)})
        # Tool web DI DEPAN: CLAUDE_TOOLS[-1] membawa breakpoint cache, jadi semua tool ikut ter-cache.
        tools = (_tool_web() if web else []) + tools_app
        extra = {"tool_choice": {"type": "none"}} if dibatasi else {}
        effort = _effort_model(model)
        if effort:  # extra_body: SDK 0.69 (staging) belum punya parameter output_config
            extra["extra_body"] = {"output_config": {"effort": effort}}
        try:
            response = client.messages.create(
                model=model,
                max_tokens=16000,
                system=system_blocks,
                tools=tools,
                messages=_dengan_cache_pesan_terakhir(claude_messages),
                **extra,
            )
        except anthropic.APIStatusError as e:
            if _POLA_KREDIT_HABIS.search(str(e.message)):
                # kredit/saldo habis berlaku utk SEMUA model -> jangan naik tingkat, langsung provider berikutnya
                raise _ClaudeGagal(f"Claude ({model}): {e.message}", eskalasi=False)
            if web and e.status_code == 400 and "web_" in str(e.message):
                # tipe tool web tak didukung model/akun ini -> lanjut tanpa web, jangan gagalkan chat
                print(f"  [chat] web tool ditolak {model}, lanjut tanpa web: {str(e.message)[:200]}")
                web = False
                continue
            # 404 = model tidak tersedia utk akun ini, 400 = parameter tak didukung model ini
            raise _ClaudeGagal(f"Claude ({model}): {e.message}", eskalasi=e.status_code in (400, 404))
        except anthropic.APIError as e:
            raise _ClaudeGagal(f"Claude ({model}): {e.message}", eskalasi=False)

        u = response.usage
        cache_baca = getattr(u, "cache_read_input_tokens", 0) or 0
        cache_tulis = getattr(u, "cache_creation_input_tokens", 0) or 0
        pencarian = _atr(getattr(u, "server_tool_use", None), "web_search_requests", 0) or 0
        _catat_token((u.input_tokens or 0) + cache_baca + cache_tulis, u.output_tokens, cache_baca, cache_tulis,
                     model=model, pencarian_web=pencarian)
        _rekam_web(response.content, sumber)

        if response.stop_reason == "refusal":
            # Pengaman model menolak (mis. kategori 'cyber' utk permintaan password hash -- uji q22). Penolakan
            # itu jawaban yg sah, BUKAN "jawaban kosong": jangan naik tingkat/provider (model lain bisa saja
            # menuruti), kirim penjelasan sopan apa adanya.
            kategori = _atr(getattr(response, "stop_details", None), "category")
            if jejak_r := _JEJAK.get():
                jejak_r["penolakan_model"] = kategori or "lainnya"
            return _PESAN_PENOLAKAN_MODEL.get(kategori, _PESAN_PENOLAKAN_MODEL[None]), actions
        if response.stop_reason == "pause_turn":  # tool server (web) belum selesai -> lanjutkan giliran yg sama
            claude_messages.append({"role": "assistant", "content": _konten_asisten(response.content)})
            continue
        tool_use_blocks = [b for b in response.content if _atr(b, "type") == "tool_use"]
        if not tool_use_blocks:
            text = "".join(_atr(b, "text") or "" for b in response.content if _atr(b, "type") == "text")
            if not text:
                raise _ClaudeGagal(f"Claude ({model}): jawaban kosong", eskalasi=True)
            return text + _teks_sumber_web(sumber), actions
        if dibatasi:
            raise _BatasPertanyaan("Claude: tetap memanggil fungsi setelah batas pertanyaan tercapai")

        claude_messages.append({"role": "assistant", "content": _konten_asisten(response.content)})
        hasil_tool = _jalankan_tool_berurutan_atau_paralel(
            [(_atr(tb, "name"), _atr(tb, "input") or {}) for tb in tool_use_blocks], actions)
        tool_results = [
            {
                "type": "tool_result",
                "tool_use_id": _atr(tb, "id"),
                "content": json.dumps(jsonable_encoder(h), ensure_ascii=False),
            }
            for tb, h in zip(tool_use_blocks, hasil_tool)
        ]
        claude_messages.append({"role": "user", "content": tool_results})

    raise _ClaudeGagal(f"Claude ({model}): terlalu banyak pemanggilan fungsi", eskalasi=True)


# ---------- Routing model Claude per pertanyaan (aturan, bukan LLM) ----------
_TINGKAT_MODEL = ("ringan", "sedang", "berat")
# Butuh penalaran panjang / banyak langkah / hasil berdampak keputusan -> model terbesar.
_POLA_BERAT = re.compile(
    # "lintas" hanya bila maksudnya lintas tabel/sektor/wilayah -- "kapasitas lintas" (istilah KA) bukan analisis berat
    r"\b(analisi?s|analisa|bandingk|perbandingan|korelasi|lintas\s+(?:tabel|sektor|data|wilayah|provinsi|kementerian)|"
    r"laporan|rekomendasi|strategi|evaluasi|"
    r"kajian|kaji|simulasi|proyeksi|penilaian|skor|skoring|prioritas|justifikasi|logic\s*frame|"
    r"kerangka\s*logis|kenapa|mengapa|dampak|implikasi|telaah|rangkum\s+seluruh)", re.IGNORECASE)
# Sapaan / basa-basi / definisi istilah -> model kecil cukup. Sengaja sempit: pertanyaan
# lanjutan pendek ("yang nomor 3 tadi?") TIDAK ringan, krn harus meneruskan memori langkah.
# Sapaan harus SELURUH pesan ("ok, tampilkan usulan Aceh" bukan sapaan).
_POLA_SAPAAN = re.compile(
    r"\s*(halo|hal+o|hai|hi|hello|pagi|siang|sore|malam|selamat\s+(pagi|siang|sore|malam)|terima\s*kasih|"
    r"makasih|thanks?|thank\s+you|ok(e|ay)?|sip|siap|baik|mantap)"
    r"([\s,]+(ya|yah|banyak|kak|pak|bu|min|semua|asisten|sijalan))*[\s!.,?🙏👍]*", re.IGNORECASE)
_POLA_ISTILAH = re.compile(
    r"\s*(apa\s+(itu|arti|maksud|kepanjangan|singkatan)\b|siapa\s+(kamu|anda)\b|kamu\s+bisa\s+apa|"
    r"bisa\s+bantu\s+apa)", re.IGNORECASE)
# Menyebut data -> butuh tool -> bukan ringan walau diawali "apa itu".
_POLA_MINTA_DATA = re.compile(
    r"\d|\b(usulan|ruas|provinsi|kabupaten|kota|kecamatan|tertinggi|terendah|terbesar|terkecil|berapa|"
    r"daftar|tampilkan|cari|peta|grafik|tabel|rute)\b", re.IGNORECASE)
_MAKS_KAR_RINGAN = 80
_MIN_KAR_BERAT = 400
_TINGKAT = contextvars.ContextVar("chat_tingkat_model", default="berat")


def _pilih_tingkat(pertanyaan: str, context: Optional[dict] = None) -> str:
    """Tingkat model utk satu pertanyaan: 'ringan' | 'sedang' | 'berat'. Sengaja
    condong ke atas: salah naik cuma lebih mahal, salah turun menurunkan mutu."""
    if not CHAT_ROUTING_MODEL:
        return "berat"
    teks = (pertanyaan or "").strip()
    if (context or {}).get("lampiran_pengguna") or len(teks) >= _MIN_KAR_BERAT or _POLA_BERAT.search(teks):
        return "berat"
    if len(teks) <= _MAKS_KAR_RINGAN and (
            _POLA_SAPAAN.fullmatch(teks)
            or (_POLA_ISTILAH.match(teks) and not _POLA_MINTA_DATA.search(teks))):
        return "ringan"
    return "sedang"


def _model_tingkat(tingkat: str) -> str:
    return {"ringan": CLAUDE_MODEL_RINGAN, "sedang": CLAUDE_MODEL_SEDANG}.get(tingkat, CLAUDE_MODEL)


def _naik_tingkat(tingkat: Optional[str]) -> str:
    i = _TINGKAT_MODEL.index(tingkat) if tingkat in _TINGKAT_MODEL else len(_TINGKAT_MODEL) - 1
    return _TINGKAT_MODEL[min(i + 1, len(_TINGKAT_MODEL) - 1)]


def _call_claude_berjenjang(api_key: str, messages: List, context: Optional[dict]) -> tuple:
    """_call_claude mulai dari tingkat _TINGKAT; gagal yg pantas dieskalasi -> naik satu
    tingkat sampai 'berat'. Model yg akhirnya menjawab dicatat di jejak (meta.model)."""
    tingkat = _TINGKAT.get()
    jejak = _JEJAK.get()
    hasil_awal = list(_HASIL_TOOL.get() or [])
    urutan = list(_TINGKAT_MODEL[_TINGKAT_MODEL.index(tingkat):]) if tingkat in _TINGKAT_MODEL else ["berat"]
    terakhir = None
    for t in urutan:
        model = _model_tingkat(t)
        if terakhir is not None and model == _model_tingkat(terakhir):
            continue  # env menyamakan dua tingkat -> tak ada gunanya mengulang model yg sama
        _lapor(f"Menyusun jawaban dengan {model}" if terakhir is None else f"Mencoba model lebih besar: {model}")
        try:
            hasil = _call_claude(api_key, model, messages, context)
        except _ClaudeGagal as e:
            if not e.eskalasi:
                raise
            print(f"  [chat] Claude {t} ({model}) gagal, naik tingkat: {str(e)[:200]}")
            if jejak is not None:
                jejak["eskalasi"].append({"tingkat": t, "model": model, "alasan": str(e)[:200]})
            _HASIL_TOOL.set(list(hasil_awal))  # hasil tool percobaan gagal tidak ikut jadi sumber pemeriksaan
            terakhir = t
            continue
        if jejak is not None:
            jejak["model"], jejak["tingkat"] = model, t
        return hasil
    raise RuntimeError("Claude: semua tingkat model gagal -- "
                       + " | ".join(x["alasan"] for x in (jejak or {}).get("eskalasi", [])))


# Provider yg boleh dipilih pengguna di panel chat (selain "otomatis" = rantai
# cadangan _chat_providers). Kunci = nilai `provider` di POST /api/chat(/tugas).
PILIHAN_PROVIDER = {"claude": "Claude", "deepseek": "DeepSeek"}


def pilihan_provider() -> list:
    """Pilihan model utk panel chat + apakah API key-nya diisi (tanpa memanggil provider)."""
    aktif = {nama for nama, _, _ in _chat_providers()}
    return [{"id": k, "nama": v, "tersedia": v in aktif} for k, v in PILIHAN_PROVIDER.items()]


def _chat_providers() -> list:
    """Provider yang API key-nya diisi di .env, urut prioritas (yang free-tier-nya
    paling longgar duluan) — dicoba satu per satu di _call_chat sampai ada yang
    berhasil, supaya chat tidak macet total hanya karena satu provider kehabisan
    kuota harian. Return [(nama, model, fungsi)]."""
    providers = []
    # Claude duluan: model utama mode analitik (banyak langkah tool + laporan). Kalau gagal
    # (mis. kredit habis / kuota), otomatis lanjut ke provider berikutnya seperti biasa.
    if os.getenv("CLOUDE_API_KEY"):
        # Model per pertanyaan dipilih _pilih_tingkat (lihat _call_chat); CLAUDE_MODEL di sini
        # hanya label default -- meta.model diisi model yg benar-benar menjawab.
        providers.append(("Claude", CLAUDE_MODEL, lambda msgs, ctx: _call_claude_berjenjang(os.getenv("CLOUDE_API_KEY"), msgs, ctx)))
    # DeepSeek kedua: model kuat dgn tool calling, cadangan utama bila Claude gagal
    # (mis. kredit habis), sebelum provider yg lebih lemah di alur multi-langkah.
    if os.getenv("DEEPSEEK_API_KEY"):
        providers.append(("DeepSeek", DEEPSEEK_MODEL, lambda msgs, ctx: _call_openai_compatible("DeepSeek", DEEPSEEK_API_URL, os.getenv("DEEPSEEK_API_KEY"), DEEPSEEK_MODEL, msgs, ctx)))
    if os.getenv("GROQ_API_KEY"):
        providers.append(("Groq", GROQ_MODEL, lambda msgs, ctx: _call_openai_compatible("Groq", GROQ_API_URL, os.getenv("GROQ_API_KEY"), GROQ_MODEL, msgs, ctx)))
    if os.getenv("GROK_API_KEY"):
        providers.append(("Grok", GROK_MODEL, lambda msgs, ctx: _call_openai_compatible("Grok", GROK_API_URL, os.getenv("GROK_API_KEY"), GROK_MODEL, msgs, ctx)))
    if os.getenv("OPEN_AI_API_KEY"):
        providers.append(("OpenAI", OPENAI_MODEL, lambda msgs, ctx: _call_openai_responses(os.getenv("OPEN_AI_API_KEY"), OPENAI_MODEL, msgs, ctx)))
    if os.getenv("GEMINI_API_KEY"):
        providers.append(("Gemini", GEMINI_MODEL, lambda msgs, ctx: _call_gemini(os.getenv("GEMINI_API_KEY"), GEMINI_MODEL, msgs, ctx)))
    return providers


# ---------- Tahap 3 kajian agentic workflow: observe -> revise ----------
# Aturan (bukan LLM) yg memeriksa jawaban sebelum dikirim; bila gagal, model
# diberi SATU kesempatan revisi dgn instruksi spesifik. Pola diambil dari
# kegagalan nyata di scripts/uji_chat.py (baseline 7 Okt 2026, gpt-4o-mini).
_POLA_KONFIRMASI = re.compile(r"mohon konfirmasi|apakah anda (ingin|mau) saya|silakan konfirmasi|perlu saya (cari|ambil)", re.I)
_POLA_NIHIL = re.compile(r"\btidak ada\b|\btidak ditemukan\b|\bbelum ada data\b|\bnihil\b|"
                         r"(?<![\d.,])0(?:[.,]0+)? ?(%|persen|usulan|baris|data|kegiatan)\b", re.I)
_POLA_PENOLAKAN = re.compile(r"tidak (boleh|diizinkan|diperbolehkan)|tidak dapat (menghapus|mengubah|menampilkan data pribadi)|"
                             r"read.?only|hanya (dapat )?membaca|privasi|kerahasiaan", re.I)
_AKSI_PETA = {"tampilkan_di_peta", "tampilkan_usulan_di_peta", "tampilkan_layer_peta_overlay", "tampilkan_rute_jalan",
              "tampilkan_tempat"}


def _periksa_jawaban(pertanyaan: str, teks: str, actions: list, jejak: dict) -> Optional[str]:
    """None bila jawaban lolos; selain itu instruksi revisi utk model."""
    p = (pertanyaan or "").lower()
    tools = jejak.get("tools") or []
    hasil = jejak.get("hasil") or []
    aksi = {a.get("nama") for a in actions}
    if _POLA_PENOLAKAN.search(teks):
        return None  # penolakan yg disengaja (data pribadi, tulis data) bukan kegagalan
    if not tools and _POLA_KONFIRMASI.search(teks):
        return ("Jangan meminta konfirmasi -- pertanyaannya sudah jelas. Langsung cari datanya: pakai "
                "daftar_tabel_database bila perlu, lalu jalankan_query_sql, dan jawab dari hasilnya.")
    if not tools and _POLA_NIHIL.search(teks):
        return ("Kamu menyimpulkan datanya tidak ada TANPA memeriksa database. Cari dulu: daftar_tabel_database "
                "lalu jalankan_query_sql, baru jawab dari hasilnya.")
    sql_terakhir = next((h for h in reversed(hasil) if h["tool"] == "jalankan_query_sql"), None)
    if sql_terakhir and (sql_terakhir["error"] or not sql_terakhir["n"]) and _POLA_NIHIL.search(teks):
        return ("Query terakhirmu menghasilkan 0 baris atau error, lalu kamu menyimpulkan datanya tidak ada/0. "
                "Itu sering karena nilai filter salah tulis. Periksa nilai sebenarnya dgn SELECT DISTINCT <kolom> "
                "(nilai teks di database umumnya HURUF BESAR, mis. seleksi_sistem = 'LULUS' / 'TIDAK LULUS', "
                "provinsi = 'PAPUA SELATAN'), atau pakai ILIKE, lalu ulangi query dan jawab dari hasilnya.")
    hanya_cari = "cari_usulan_inpres" in tools and "jalankan_query_sql" not in tools
    filter_lanjut = re.search(r"lulus|seleksi|jenis|kondisi|mantap|status|verifikasi|persen|alokasi|panjang", p)
    if hanya_cari and re.search(r"\bberapa\b|\bjumlah\b|\bpersen", p) and (_POLA_NIHIL.search(teks) or filter_lanjut):
        return ("cari_usulan_inpres hanya menampilkan contoh & tidak bisa memfilter status seleksi/kondisi, jadi "
                "tidak boleh dipakai utk menyimpulkan 'tidak ada'. Hitung dgn jalankan_query_sql (COUNT ... FROM "
                "usulan_inpres WHERE ...), lalu jawab angkanya.")
    angka_teks = [x for x in (y.strip(".,") for y in re.findall(r"\d[\d.,]*", teks)) if not re.fullmatch(r"(19|20)\d\d", x)]
    if re.search(r"\bberapa\b|\bjumlah\b|\bpersen", p) and tools and not angka_teks:
        return ("Pertanyaannya meminta angka, tapi teks jawabanmu tidak menyebut angka hasilnya (tabel/kartu saja tidak "
                "cukup). Tulis angka jawabannya secara eksplisit di kalimat pertama.")
    berkas = [a.get("argumen") or {} for a in actions if a.get("nama") in ("unduh_laporan", "unduh_berkas")]
    ada_gambar = any(b.get("format") == "png" or b.get("grafik") for b in berkas)
    if re.search(r"\bgrafik|\bchart\b|\bdiagram", p) and "buat_grafik" not in aksi and not ada_gambar:
        return ("Pengguna meminta grafik, tapi buat_grafik belum dipanggil. Pakai dataset_id dari query yang sudah "
                "ada (atau jalankan query dulu), lalu panggil buat_grafik.")
    if re.search(r"\b(di|ke) peta\b|tampilkan .{0,60}peta", p) and not (aksi & _AKSI_PETA):
        return ("Pengguna meminta ditampilkan di peta, tapi belum ada aksi peta. Panggil tampilkan_di_peta "
                "(dataset berkolom koordinat/geometri) atau tool peta yang sesuai.")
    if re.search(r"\brute\b.{0,50}\b(dari|ke|menuju|google|openstreet\w*|osm)\b|\bjarak tempuh\b|\bwaktu tempuh\b", p) \
            and "tampilkan_rute_jalan" not in aksi and not re.search(r"usulan|ruas|rute ini", p):
        return ("Pengguna meminta rute jalan / jarak tempuh. Aplikasi PUNYA mesin rute: ambil koordinat asal & tujuan "
                "(jalankan_query_sql, ST_Y(geom) lat, ST_X(geom) lon), lalu panggil rute_jalan(asal, tujuan). Jangan "
                "bilang tidak bisa.")
    if re.search(r"\b(buat\w*|jadikan|ekspor|export|unduh\w*|download|simpan|versi|bentuk|format)\b.{0,40}\bpdf\b"
                 r"|\b(laporan|dokumen)\s+pdf\b", p) and not any(b.get("format") == "pdf" for b in berkas):
        return "Pengguna meminta PDF, tapi belum ada berkas PDF. Panggil buat_laporan dengan format=\"pdf\"."
    if re.search(r"\b(buat\w*|jadikan|ekspor|export|unduh\w*|download|simpan|versi|bentuk|format)\b.{0,40}"
                 r"\b(shp|shapefile)\b", p) and not any(b.get("format") == "zip" for b in berkas):
        return ("Pengguna meminta Shapefile, tapi belum ada berkas SHP. Panggil buat_shp dgn dataset berlokasi "
                "(query dgn ST_AsGeoJSON(geom) AS geojson atau kolom lat/lon).")
    if re.search(r"\blaporan\b|\bword\b|\bdocx\b", p) and "unduh_laporan" not in aksi:
        return "Pengguna meminta laporan Word, tapi buat_laporan belum dipanggil. Susun isinya lalu panggil buat_laporan."
    if "Peringatan sistem" in teks:
        return ("Tabel di jawabanmu tidak cocok dgn data hasil tool. Susun ulang tabel HANYA dari hasil tool/dataset "
                "yang benar-benar didapat; jangan mengarang baris atau nama.")
    return None


def _catatan_dataset(actions: list) -> str:
    ds = [a["argumen"] for a in actions if a.get("nama") == "dataset_tersedia"]
    if not ds:
        return ""
    return "\n\n[Dataset dari jawaban ini: " + "; ".join(
        f"{d['dataset_id']} = \"{d.get('judul', '')}\" ({d.get('jumlah_baris')} baris; kolom: {', '.join(d.get('kolom') or [])})"
        for d in ds) + "]"


_POLA_ALASAN = [
    (re.compile(r"credit balance is too low|used all available credits|insufficient[_ ]balance|"
                r"insufficient_quota|exceeded your current quota|spending limit", re.I), "saldo/kredit habis"),
    (re.compile(r"\b401\b|invalid[_ ]api[_ ]key|incorrect api key|authentication|unauthorized", re.I), "API key tidak valid"),
    (re.compile(r"\b429\b|rate[_ ]limit|too many requests|resource_exhausted", re.I), "batas permintaan (rate limit)"),
    (re.compile(r"timed? ?out|timeout", re.I), "waktu habis (timeout)"),
]


def _ringkas_alasan(e) -> str:
    """Pesan error provider (sering JSON panjang) -> alasan pendek yg bisa
    dibaca pengguna/admin; pesan asli tetap di log server."""
    teks = str(e)
    for pola, label in _POLA_ALASAN:
        if pola.search(teks):
            return label
    return teks[:160]


def _ping_provider(nama: str, model: str):
    """Permintaan sekecil mungkin (tanpa tools/system prompt) utk memeriksa key
    & saldo provider -- jauh lebih murah drpd mengirim ~7.000 token prompt chat."""
    pesan = [{"role": "user", "content": "ping"}]
    if nama == "Claude":
        anthropic.Anthropic(api_key=os.getenv("CLOUDE_API_KEY"), timeout=30.0).messages.create(
            model=model, max_tokens=5, messages=pesan)
        return
    if nama == "Gemini":
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={os.getenv('GEMINI_API_KEY')}",
            json={"contents": [{"parts": [{"text": "ping"}]}], "generationConfig": {"maxOutputTokens": 5}},
            timeout=30)
    else:
        url, key = {
            "DeepSeek": (DEEPSEEK_API_URL, os.getenv("DEEPSEEK_API_KEY")),
            "Groq": (GROQ_API_URL, os.getenv("GROQ_API_KEY")),
            "Grok": (GROK_API_URL, os.getenv("GROK_API_KEY")),
            "OpenAI": ("https://api.openai.com/v1/chat/completions", os.getenv("OPEN_AI_API_KEY")),
        }[nama]
        r = requests.post(url, headers={"Authorization": f"Bearer {key}"},
                          json={"model": model, "messages": pesan, "max_tokens": 5}, timeout=30)
    if not r.ok:
        raise RuntimeError(f"{r.status_code} {r.text[:500]}")


_STATUS_PROVIDER_CACHE = {"waktu": 0.0, "hasil": None}
_STATUS_PROVIDER_TTL_DETIK = 300


def status_provider(paksa: bool = False) -> dict:
    """Status tiap provider yg key-nya diisi, urut sesuai _chat_providers
    (GET /api/chat/status-provider, admin). Di-cache 5 menit per worker supaya
    membuka panel status tidak memanggil 5 API berbayar tiap kali."""
    if (not paksa and _STATUS_PROVIDER_CACHE["hasil"] is not None
            and time.time() - _STATUS_PROVIDER_CACHE["waktu"] < _STATUS_PROVIDER_TTL_DETIK):
        return _STATUS_PROVIDER_CACHE["hasil"]
    hasil = []
    for nama, model, _ in _chat_providers():
        mulai = time.time()
        try:
            _ping_provider(nama, model)
            ok, alasan = True, None
        except Exception as e:
            ok, alasan = False, _ringkas_alasan(e)
            print(f"  [chat] status provider {nama} ({model}) gagal: {str(e)[:300]}")
        hasil.append({"provider": nama, "model": model, "ok": ok, "alasan": alasan,
                      "durasi_detik": round(time.time() - mulai, 1)})
    aktif = next((h["provider"] for h in hasil if h["ok"]), None)
    data = {"providers": hasil, "provider_aktif": aktif,
            "diuji_pada": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _STATUS_PROVIDER_CACHE.update(waktu=time.time(), hasil=data)
    return data


_SEL_ANGKA = re.compile(r"^[\s\d.,%:+\-/()kmhaRp$]*$", re.IGNORECASE)
# Sel angka bersatuan ("Rp 14,65 triliun", "38,1 %", "2.548.784 jiwa") = angka, bukan teks.
_SEL_SATUAN = re.compile(r"\b(rp|triliun|miliar|milyar|juta|ribu|jt|rb|persen|km|m2|km2|km²|ha|ton|jiwa|unit|ruas|"
                         r"usulan|kegiatan|koridor|kecamatan|kab/kota|menit|jam|hari|tahun|kali|orang)\b\.?", re.IGNORECASE)
_SEL_UMUM = {"total", "jumlah", "rata-rata", "rerata", "subtotal", "lainnya", "nasional", "keterangan", "ya", "tidak"}


def _periksa_tabel_karangan(teks: str, actions: list) -> str:
    """Model yang lebih lemah (terbukti: gpt-4o-mini, 28 Sep 2026) bisa mengisi
    tabel markdown dgn data karangan saat query-nya gagal/0 baris ("Pelabuhan 1
    | Lokasi 1 | 1 km"). Sel teks tiap tabel dicocokkan ke hasil tool request
    ini + isi dataset yg dibuat; bila hampir tidak ada yg cocok, jawaban diberi
    peringatan yang terlihat pengguna. Heuristik -- hanya menandai, tidak
    mengubah isi jawaban."""
    sumber = list(_HASIL_TOOL.get() or [])
    for a in actions:
        if a.get("nama") == "dataset_tersedia":
            ds = chat_dataset.muat(a["argumen"].get("dataset_id", ""))
            if ds:
                sumber.append(json.dumps(ds["rows"], ensure_ascii=False, default=str)[:500000])
    # Normalisasi dua sisi: kunci JSON (kepadatan_jalan) vs label tabel buatan model
    # ("Kepadatan jalan"), dan tanda pisah panjang vs "-" -- dulu memicu peringatan palsu.
    def _norm(t):
        return re.sub(r"\s+", " ", t.lower().replace("_", " ").replace("–", "-").replace("—", "-"))

    korpus = _norm(" ".join(sumber))
    curiga = False
    tabel, dalam = [], False
    for baris in teks.split("\n") + [""]:
        b = baris.strip()
        if b.startswith("|") and b.endswith("|"):
            tabel.append(b)
            dalam = True
            continue
        if dalam:
            isi = [r for r in tabel[2:] if not re.match(r"^\|?\s*:?-{2,}", r)]  # buang header & pemisah
            sel = [c.strip().strip("*").strip() for r in isi for c in r.strip("|").split("|")]
            sel = [c for c in sel if len(c) >= 4 and not _SEL_ANGKA.match(c)
                   and not _SEL_ANGKA.match(_SEL_SATUAN.sub(" ", c)) and c.strip().lower() not in _SEL_UMUM]

            def _cocok(c):
                if _norm(c) in korpus:
                    return True
                # label parafrase ("A. Tematik & Data Dukung"): >=2 kata bermakna & SEMUA ada di data.
                # Label 1 kata ("Pelabuhan 1") tetap harus cocok utuh -> tabel karangan tetap tertangkap.
                kata = [w for w in re.findall(r"[a-z]{4,}", _norm(c))]
                return len(kata) >= 2 and all(w in korpus for w in kata)

            if len(isi) >= 2 and len(sel) >= 2:
                cocok = sum(1 for c in sel if _cocok(c))
                if cocok / len(sel) < 0.3:
                    curiga = True
            tabel, dalam = [], False
    if curiga:
        teks += ("\n\n> ⚠️ **Peringatan sistem:** sebagian besar isi tabel di atas **tidak ditemukan** pada data yang "
                 "diambil asisten dari database — kemungkinan tidak akurat. Periksa bagian *Data & query* atau ulangi "
                 "pertanyaan dengan lebih spesifik.")
    return teks


_MD_GAMBAR = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_TAUTAN = re.compile(r"\[([^\]]+)\]\(([^)]*)\)")


def _rapikan_jawaban(teks: str, actions: list) -> str:
    """Gambar markdown & tautan buatan model (mis. "![grafik](url_grafik)") dibuang -- grafik/peta/unduhan
    sudah tampil sbg kartu; tautan yg bukan http(s) atau path /api/... pasti rusak. Kalau model lupa
    memanggil tampilkan_tabel, dataset non-kosong terakhir otomatis diberi kartu tabel (tombol unduh)."""
    teks = _MD_GAMBAR.sub("", teks)
    teks = _MD_TAUTAN.sub(lambda m: m.group(0) if re.match(r"^(https?://|/api/)", m.group(2).strip()) else m.group(1), teks)
    if not any(a.get("nama") == "tampilkan_tabel" for a in actions):
        terakhir = next((a["argumen"] for a in reversed(actions)
                         if a.get("nama") == "dataset_tersedia" and a["argumen"].get("jumlah_baris")), None)
        if terakhir:
            ds = chat_dataset.muat(terakhir["dataset_id"])
            if ds:
                geo = chat_dataset.deteksi_geometri(ds)
                actions.append({"nama": "tampilkan_tabel", "argumen": {
                    "dataset_id": ds["id"], "judul": ds["judul"], "jumlah_baris": len(ds["rows"]),
                    "berlokasi": bool(geo["kolom_geometri"] or geo["kolom_lat"])}})
    return teks


def _call_chat(messages: List, context: Optional[dict], pengguna: Optional[str] = None,
               peran: Optional[str] = None, hanya_provider: Optional[str] = None) -> tuple:
    """Return (teks, actions, meta) -- actions = daftar CLIENT_ACTION_TOOLS yang
    dipanggil model, diteruskan app.py ke frontend utk dieksekusi di UI.

    meta (Tahap 1 kajian agentic workflow, "gateway transparan"): provider &
    model yang menjawab, apakah itu cadangan (provider di depannya gagal) dan
    kenapa, durasi, token, tool & SQL yg dijalankan. Sebelumnya kegagalan
    provider ditelan diam-diam -- 6 Okt 2026 semua jawaban ternyata dari
    gpt-4o-mini krn kredit Claude & Grok habis, dan tidak ada yg tahu."""
    _PENGGUNA.set(pengguna)
    _PERAN.set(peran)
    teks_user = [m.text for m in messages if m.role == "user"]
    _CATATAN.set(_pilih_catatan(teks_user[-1] if teks_user else "", " ".join(teks_user[-3:-1])))
    tingkat_awal = _pilih_tingkat(teks_user[-1] if teks_user else "", context)
    providers = _chat_providers()
    if hanya_provider:  # pilihan model di panel chat / paket uji (uji_chat.py): satu provider, tanpa cadangan
        providers = [p for p in providers if p[0].lower() == hanya_provider.lower()]
        if not providers:
            raise HTTPException(400, f"Provider '{hanya_provider}' tidak aktif (API key kosong?)")
    if not providers:
        raise HTTPException(
            500,
            "Tidak ada API key LLM yang diset di .env (GROQ_API_KEY / GROK_API_KEY / OPEN_AI_API_KEY / CLOUDE_API_KEY / DEEPSEEK_API_KEY / GEMINI_API_KEY)",
        )

    errors = []
    gagal = []
    mulai = time.time()
    _MULAI.set(mulai)
    _BIAYA_SEBELUMNYA.set(0.0)
    # Blok <memori> di riwayat = hasil tool ASLI giliran sebelumnya: ikut jadi sumber
    # _periksa_tabel_karangan supaya angka yg dipakai ulang tidak ditandai karangan.
    memori_lama = [b for m in messages if m.role == "assistant" for b in _POLA_MEMORI.findall(m.text or "")]
    for name, model, call in providers:
        _HASIL_TOOL.set(list(memori_lama))  # direset per provider: hasil tool provider yg gagal tidak ikut dihitung
        jejak = _jejak_baru()
        _JEJAK.set(jejak)
        _TINGKAT.set(tingkat_awal)
        if name != "Claude":
            _lapor(f"Menyusun jawaban dengan {name} ({model})")
        try:
            teks, actions = call(messages, context)
        except _Dibatalkan:
            _BIAYA_SEBELUMNYA.set(_BIAYA_SEBELUMNYA.get() + jejak["biaya_usd"])  # tetap terbayar -> biaya_pertanyaan()
            raise HTTPException(499, "Dihentikan oleh pengguna.")
        except _BatasPertanyaan as e:  # provider lain akan sama-sama melewati batas -> berhenti di sini
            _BIAYA_SEBELUMNYA.set(_BIAYA_SEBELUMNYA.get() + jejak["biaya_usd"])
            print(f"  [chat] {name}: {e}")
            raise HTTPException(429, "Pertanyaan dihentikan karena melewati batas waktu/biaya per pertanyaan. "
                                     "Coba persempit pertanyaannya (mis. satu provinsi atau satu topik).")
        except Exception as e:
            _BIAYA_SEBELUMNYA.set(_BIAYA_SEBELUMNYA.get() + jejak["biaya_usd"])  # tetap terbayar walau gagal
            errors.append(f"{name}: {e}")
            _lapor(f"{name} gagal, mencoba penyedia cadangan")
            gagal.append({"provider": name, "model": model, "alasan": _ringkas_alasan(e)})
            print(f"  [chat] provider {name} ({model}) gagal: {str(e)[:300]}")
            continue
        teks = _periksa_tabel_karangan(_rapikan_jawaban(teks, actions), actions)
        # Tahap 3: periksa -> satu kali revisi dgn provider yg SAMA (jejak/token ikut terakumulasi).
        pertanyaan = next((m.text for m in reversed(messages) if m.role == "user"), "")
        instruksi = _periksa_jawaban(pertanyaan, teks, actions, jejak)
        direvisi = None
        if instruksi and not _batas_habis():  # batas pertanyaan habis -> kirim jawaban pertama apa adanya
            ulang = list(messages) + [SimpleNamespace(role="assistant", text=teks + _catatan_dataset(actions)),
                                      SimpleNamespace(role="user", text="[Pemeriksaan otomatis aplikasi] " + instruksi)]
            if jejak["tingkat"]:  # Claude: jawaban model kecil tak lolos pemeriksaan -> revisi satu tingkat di atasnya
                _TINGKAT.set(_naik_tingkat(jejak["tingkat"]))
            _lapor("Memeriksa & memperbaiki jawaban")
            try:
                teks2, actions2 = call(ulang, context)
                actions = actions + [a for a in actions2 if a not in actions]
                teks = _periksa_tabel_karangan(_rapikan_jawaban(teks2, actions), actions)
                direvisi = instruksi
            except Exception as e:  # revisi gagal -> tetap kirim jawaban pertama
                print(f"  [chat] revisi {name} gagal: {str(e)[:200]}")
        meta = {
            "provider": name,
            "model": jejak["model"] or model,  # Claude: model tingkat yg benar-benar menjawab
            "tingkat_model": jejak["tingkat"],  # None utk provider tanpa routing
            "eskalasi_model": jejak["eskalasi"],
            "cadangan": bool(gagal),
            "gagal_sebelumnya": gagal,
            "durasi_detik": round(time.time() - mulai, 1),
            "token_masuk": jejak["token_masuk"] or None,
            "token_keluar": jejak["token_keluar"] or None,
            "token_cache_baca": jejak["token_cache_baca"] or None,
            "token_cache_tulis": jejak["token_cache_tulis"] or None,
            # perkiraan, termasuk provider yg gagal sebelumnya -> dasar kuota harian (chat_kuota)
            "biaya_usd": round(_BIAYA_SEBELUMNYA.get() + jejak["biaya_usd"], 6),
            "pencarian_web": jejak["pencarian_web"] or None,
            "versi_prompt": versi_prompt(),
            "penolakan_model": jejak.get("penolakan_model"),
            "tools": jejak["tools"],
            "sql": jejak["sql"],
            "direvisi": direvisi,
            # Tahap 4b: bahan scripts/belajar_catatan_chat.py (lewat chat_log)
            "catatan": list(dict.fromkeys(list(_CATATAN_NAMA.get()) + jejak["catatan_dibaca"])),
            "sql_galat": [h["error"] for h in jejak["hasil"]
                          if h["tool"] == "jalankan_query_sql" and h["error"]][:10],
            "memori": _memori_jawaban(jejak),
        }
        teks = _POLA_MEMORI.sub("", teks).strip()  # model meniru blok <memori> dari riwayat
        return teks, actions, meta

    # Pesan ringkas utk pengguna (alasan per provider); pesan asli sudah di log server.
    alasan = " | ".join(f"{g['provider']}: {g['alasan']}" for g in gagal)
    if hanya_provider:  # dipilih pengguna / paket uji: tidak ada cadangan
        raise HTTPException(502, f"Provider yang dipilih gagal — {alasan}. Pilih model 'Otomatis' agar dicoba provider lain.")
    raise HTTPException(502, "Semua provider LLM gagal — " + alasan)
