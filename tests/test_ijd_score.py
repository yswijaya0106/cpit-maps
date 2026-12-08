"""Test unit skor IJD kaidah 2026 (Standar Pengembangan 7.2, 11.2 tahap A).

Mengunci aturan yang SUDAH dikonfirmasi pemilik kaidah (lihat CLAUDE.md):
B v2 (penyebut panjang_ruas_km, ambang 60%, clamp 100%), D v2 (urutan
bappenas_koridor -> radius 50m -> Balai -> proksi), E (flag kompetensi di
atas pencocokan DPP), dan normalisasi _compute_ijd_score terhadap
bobot_tersedia. Nilai kaidah dibaca dari seed resmi
scripts/schema_ijd_scoring_2026.sql, tanpa DB.

Jalankan: python -m pytest tests -q
"""
import re
from pathlib import Path

import pytest

import app

SEED = Path(__file__).resolve().parent.parent / "scripts" / "schema_ijd_scoring_2026.sql"
_BARIS = re.compile(
    r"\((\d{4}),\s*'(\w+)',\s*'((?:[^']|'')*)',\s*([\d.]+),\s*'(\w+)',\s*'((?:[^']|'')*)',\s*([\d.]+)\)"
)


def _rules_dari_seed(tahun=2026, kode=("B", "D", "E")):
    """Bentuk dict sama persis dgn app._load_ijd_rules()."""
    rules = {}
    for th, pk, plabel, bobot, sub, klabel, nilai in _BARIS.findall(SEED.read_text(encoding="utf-8")):
        if int(th) != tahun or pk not in kode:
            continue
        p = rules.setdefault(pk, {"label": plabel, "bobot_maks": float(bobot), "subs": {}})
        p["subs"][sub] = {"label": klabel, "nilai": float(nilai)}
    return rules


@pytest.fixture(scope="module")
def rules():
    r = _rules_dari_seed()
    assert set(r) == {"B", "D", "E"}, "seed 2026 tidak terbaca"
    return r


def test_seed_nilai_kaidah_2026(rules):
    """Nilai/bobot resmi; berubah hanya lewat keputusan pemilik kaidah."""
    sub = lambda p: {k: v["nilai"] for k, v in rules[p]["subs"].items()}  # noqa: E731
    assert (rules["B"]["bobot_maks"], rules["D"]["bobot_maks"], rules["E"]["bobot_maks"]) == (15, 20, 10)
    assert sub("B") == {"TIDAK_MANTAP": 100, "MANTAP": 60, "PEMBANGUNAN": 40}
    assert sub("D") == {"TERIDENTIFIKASI": 100, "TIDAK_LANGSUNG": 75, "LAINNYA_BALAI": 50, "LAINNYA": 0}
    assert sub("E") == {"LANJUTAN": 100, "BARU": 0}


# ---------- B: kemantapan v2 ----------

def _b(rules, **row):
    return app._ijd_score_kemantapan_v2(row, rules)


def test_b_registered():
    assert app._IJD_SCORERS["B"] is app._ijd_score_kemantapan_v2


@pytest.mark.parametrize("baik,sedang,panjang,nilai", [
    (2.0, 3.0, 10.0, 100),    # 50% -> tidak mantap
    (3.0, 2.99, 10.0, 100),   # 59.9% -> tidak mantap
    (3.0, 3.0, 10.0, 60),     # tepat 60% -> mantap
    (8.0, 0.0, 10.0, 60),     # sedang 0 (bukan NULL) tetap dihitung
])
def test_b_ambang_60(rules, baik, sedang, panjang, nilai):
    h = _b(rules, kondisi_baik_km=baik, kondisi_sedang_km=sedang, panjang_ruas_km=panjang)
    assert h["tersedia"] and h["nilai"] == nilai


def test_b_penyebut_panjang_ruas_bukan_jumlah_kondisi(rules):
    # Jumlah 4 kolom kondisi = 5 km (100% mantap versi lama), tapi panjang ruas 10 km -> 50%.
    h = _b(rules, kondisi_baik_km=3, kondisi_sedang_km=2, kondisi_ringan_km=0, kondisi_berat_km=0,
           panjang_ruas_km=10)
    assert h["nilai"] == 100 and "50.0%" in h["keterangan"]


def test_b_clamp_100(rules):
    h = _b(rules, kondisi_baik_km=9, kondisi_sedang_km=6, panjang_ruas_km=10)
    assert h["nilai"] == 60 and "100.0%" in h["keterangan"]


@pytest.mark.parametrize("row", [
    {"kondisi_baik_km": 1.0, "kondisi_sedang_km": None, "panjang_ruas_km": 10},
    {"kondisi_baik_km": None, "kondisi_sedang_km": 1.0, "panjang_ruas_km": 10},
    {"kondisi_baik_km": 1.0, "kondisi_sedang_km": 1.0, "panjang_ruas_km": 0},
    {"kondisi_baik_km": 1.0, "kondisi_sedang_km": 1.0, "panjang_ruas_km": None},
])
def test_b_tidak_tersedia(rules, row):
    assert _b(rules, **row)["tersedia"] is False


def test_b_pembangunan_tanpa_data_kondisi(rules):
    h = _b(rules, jenis_penanganan="Pembangunan Jalan Baru")
    assert h["tersedia"] and h["nilai"] == 40


# ---------- D: koridor v2 ----------

CTX_D = {"bappenas_koridor_no_koridor_set": {"11-KG-002"}}


def _d(rules, **row):
    return app._ijd_score_koridor_v2(row, rules, CTX_D)


def test_d_registered():
    assert app._IJD_SCORERS["D"] is app._ijd_score_koridor_v2


@pytest.mark.parametrize("row,nilai", [
    ({"kode_koridor": "11-KG-002", "status_koridor_balai": "TIDAK SESUAI"}, 100),  # bappenas menang atas Balai
    ({"kode_koridor": "99-XX-999", "koridor_radius_50m": "11-KG-002", "status_koridor_balai": "SESUAI"}, 75),
    ({"koridor_radius_50m": "11-KG-002"}, 75),
    ({"status_koridor_balai": "sesuai"}, 100),
    ({"status_koridor_balai": "TIDAK SESUAI"}, 50),
    ({"kode_koridor": "99-XX-999"}, 100),   # proksi lama: kode terisi
    ({}, 0),
    ({"kode_koridor": "  ", "koridor_radius_50m": " "}, 0),
])
def test_d_urutan_tingkat(rules, row, nilai):
    h = _d(rules, **row)
    assert h["tersedia"] and h["nilai"] == nilai


# ---------- E: penuntasan ----------

@pytest.mark.parametrize("row,tersedia,nilai", [
    ({"penuntasan_ijd_kompetensi": "Ya", "lanjutan_ijd_2025": None}, True, 100),
    ({"penuntasan_ijd_kompetensi": "Tidak", "lanjutan_ijd_2025": True}, True, 100),
    ({"lanjutan_ijd_2025": False}, True, 0),
    ({"lanjutan_ijd_2025": None}, False, None),
])
def test_e(rules, row, tersedia, nilai):
    h = app._ijd_score_penuntasan(row, rules)
    assert h["tersedia"] is tersedia and h.get("nilai") == nilai


# ---------- agregasi ----------

def test_compute_normalisasi_terhadap_bobot_tersedia(rules):
    row = {
        "kondisi_baik_km": 2, "kondisi_sedang_km": 3, "panjang_ruas_km": 10,  # B 100 -> 15
        "status_koridor_balai": "TIDAK SESUAI",                                 # D 50  -> 10
        "lanjutan_ijd_2025": None,                                              # E tidak tersedia
    }
    h = app._compute_ijd_score(row, tahun=2026, rules=rules, ctx=CTX_D)
    kode = [k["kode"] for k in h["komponen"]]
    assert kode == ["B", "C", "D", "E"]          # C pending, F tidak muncul di 2026
    assert h["skor_tertimbang"] == 25.0
    assert h["bobot_tersedia"] == 35.0           # B 15 + D 20; E tidak dihitung
    assert h["skor_ternormalisasi_100"] == round(25 / 35 * 100, 1)


def test_compute_tanpa_komponen_tersedia(rules):
    h = app._compute_ijd_score({"kode_koridor": None}, tahun=2026, rules={"E": rules["E"]})
    assert h["bobot_tersedia"] == 0 and h["skor_ternormalisasi_100"] is None
