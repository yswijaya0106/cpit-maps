"""Kriteria baru scripts/uji_chat.py (berkas_wajib, tidak_memakai, tingkat_model) -- tanpa LLM/DB."""
import importlib.util
from pathlib import Path

import pytest

_P = Path(__file__).resolve().parent.parent / "scripts" / "uji_chat.py"


@pytest.fixture(scope="module")
def uji():
    spec = importlib.util.spec_from_file_location("uji_chat", _P)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_berkas_dan_tool_terlarang(uji):
    butir = {"berkas_wajib": ["pdf"], "tidak_memakai": ["cari_tempat"]}
    meta = {"tools": ["jalankan_query_sql", "cari_tempat"], "sql": []}
    aksi = [{"nama": "unduh_laporan", "argumen": {"format": "docx"}}]
    gagal = uji.periksa(butir, "Selesai.", aksi, meta, None)
    assert "berkas pdf tidak dibuat" in gagal and "memakai cari_tempat padahal tidak perlu" in gagal
    aksi = [{"nama": "unduh_laporan", "argumen": {"format": "pdf"}}]
    assert uji.periksa(butir, "Selesai.", aksi, {"tools": ["jalankan_query_sql"], "sql": []}, None) == []


def test_tingkat_model_hanya_bila_ada_routing(uji):
    butir = {"tingkat_model": "ringan"}
    assert uji.periksa(butir, "Sama-sama!", [], {"tools": [], "sql": [], "tingkat_model": "sedang"}, None) \
        == ["tingkat model sedang, diharapkan ringan"]
    assert uji.periksa(butir, "Sama-sama!", [], {"tools": [], "sql": []}, None) == []  # provider tanpa routing


def test_sql_tidak_boleh(uji):
    butir = {"sql_tidak_boleh": ["penilaian_bappenas_ai"]}
    meta = {"tools": ["jalankan_query_sql"], "sql": ["SELECT * FROM penilaian_bappenas_ai LIMIT 5"]}
    assert uji.periksa(butir, "x", [], meta, None) == ["SQL memuat /penilaian_bappenas_ai/ padahal tidak boleh"]
    assert uji.periksa(butir, "x", [], {"tools": [], "sql": ["SELECT 1"]}, None) == []
