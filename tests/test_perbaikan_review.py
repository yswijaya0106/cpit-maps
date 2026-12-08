"""Perbaikan temuan review PR #1 (8 Des 2026): biaya pertanyaan gagal, argumen angka tak valid,
penagihan Places, detak & nomor langkah tugas latar, palet pie, kunci gambar, pool DB saat DB mati."""
import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import chat_dataset
import chat_keluaran as k
import chat_kuota
import chat_providers as cp
import chat_tugas
import places_google as pg


# ---------- biaya pertanyaan yg gagal tetap tercatat ----------

def test_biaya_pertanyaan_dihentikan_batas_ikut_tercatat(monkeypatch):
    def provider_mahal(msgs, ctx):
        cp._JEJAK.get()["biaya_usd"] += 1.75
        raise cp._BatasPertanyaan("batas biaya")

    monkeypatch.setattr(cp, "_chat_providers", lambda: [("A", "a", provider_mahal)])
    with pytest.raises(HTTPException) as e:
        cp._call_chat([SimpleNamespace(role="user", text="analisis semua provinsi")], None, "budi", "user")
    assert e.value.status_code == 429
    assert cp.biaya_pertanyaan_gagal() == pytest.approx(1.75)


def test_biaya_dihentikan_pengguna_dan_semua_gagal(monkeypatch):
    def a(msgs, ctx):
        cp._JEJAK.get()["biaya_usd"] += 0.5
        raise RuntimeError("kredit habis")

    def b(msgs, ctx):
        cp._JEJAK.get()["biaya_usd"] += 0.25
        raise cp._Dibatalkan("dihentikan")

    monkeypatch.setattr(cp, "_chat_providers", lambda: [("A", "a", a), ("B", "b", b)])
    with pytest.raises(HTTPException) as e:
        cp._call_chat([SimpleNamespace(role="user", text="x")], None, "budi", "user")
    assert e.value.status_code == 499 and cp.biaya_pertanyaan_gagal() == pytest.approx(0.75)

    monkeypatch.setattr(cp, "_chat_providers", lambda: [("A", "a", a)])
    with pytest.raises(HTTPException) as e:
        cp._call_chat([SimpleNamespace(role="user", text="x")], None, "budi", "user")
    assert e.value.status_code == 502 and cp.biaya_pertanyaan_gagal() == pytest.approx(0.5)


# ---------- argumen angka tak valid -> error tool, bukan provider gagal ----------

def test_argumen_angka_tak_valid_jadi_error_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_dataset, "DIR_DATASET", tmp_path)
    ds_id = chat_dataset.simpan(["a", "n"], [["x", 1]])
    h = cp._jalankan_tool("buat_grafik", {"dataset_id": ds_id, "jenis": "bar", "kolom_label": "a",
                                          "kolom_nilai": ["n"], "maks_kategori": "sepuluh"}, [])
    assert "tidak valid" in h["error"]


@pytest.fixture
def jejak_places(monkeypatch):
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "kunci-uji")
    j = cp._jejak_baru()
    cp._JEJAK.set(j)
    cp._PERAN.set("user")
    yield j
    cp._PERAN.set(None)


def test_places_radius_tak_valid_tidak_dikirim_tidak_ditagih(jejak_places, monkeypatch):
    dikirim = []
    monkeypatch.setattr(pg.requests, "post", lambda *a, **kw: dikirim.append(1))
    h = cp._tool_cari_tempat("SPBU", 0.8, 127.4, "5 km", actions=[])
    assert "radius_km" in h["error"] and dikirim == []
    assert jejak_places["pencarian_places"] == 0 and jejak_places["biaya_usd"] == 0


def test_places_koneksi_gagal_tidak_ditagih(jejak_places, monkeypatch):
    def putus(*a, **kw):
        raise pg.requests.ConnectionError("tidak ada jaringan")
    monkeypatch.setattr(pg.requests, "post", putus)
    h = cp._tool_cari_tempat("SPBU", actions=[])
    assert "tidak dapat dihubungi" in h["error"]
    assert jejak_places["pencarian_places"] == 0 and jejak_places["biaya_usd"] == 0


# ---------- tugas latar: detak & nomor langkah ----------

@pytest.fixture
def dir_tugas(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_tugas, "DIR_TUGAS", tmp_path / "tugas")


def test_detak_menjaga_tugas_lama_tetap_hidup(dir_tugas, monkeypatch):
    monkeypatch.setattr(chat_tugas, "DETAK_DETIK", 0.05)
    t = chat_tugas.buat("budi", "x")
    lepas = threading.Event()
    th = chat_tugas.jalankan(t, lambda tg: (lepas.wait(5), {"reply": "ok"})[1])
    data = json.loads(chat_tugas._p(t.id).read_text())
    awal = data["diperbarui"]
    time.sleep(0.3)  # tanpa langkah baru sama sekali
    assert json.loads(chat_tugas._p(t.id).read_text())["diperbarui"] > awal
    lepas.set()
    th.join(5)
    assert chat_tugas.baca(t.id, "budi")["status"] == "selesai"


def test_batas_macet_tak_bergantung_batas_pertanyaan(monkeypatch):
    monkeypatch.setenv("CHAT_BATAS_DETIK_PERTANYAAN", "0")
    assert chat_tugas.batas_macet_detik() == chat_tugas.DETAK_DETIK * 6


def test_langkah_tetap_mengalir_setelah_lewat_maks(dir_tugas):
    t = chat_tugas.buat("budi", "x")
    for i in range(chat_tugas.MAKS_LANGKAH + 15):
        t.langkah(f"langkah {i}")
    st = chat_tugas.baca(t.id, "budi", sejak=chat_tugas.MAKS_LANGKAH + 10)
    assert st["jumlah_langkah"] == chat_tugas.MAKS_LANGKAH + 15
    assert [x["teks"] for x in st["langkah"]] == [f"langkah {i}" for i in range(chat_tugas.MAKS_LANGKAH + 10,
                                                                               chat_tugas.MAKS_LANGKAH + 15)]


def test_berkas_tugas_dibersihkan_setelah_satu_jam():
    assert chat_tugas.MAKS_UMUR_DETIK <= 3600


# ---------- grafik ----------

def test_pie_tidak_lebih_dari_jumlah_warna(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_dataset, "DIR_DATASET", tmp_path)
    ds = chat_dataset.muat(chat_dataset.simpan(["n", "v"], [[f"k{i}", 100 - i] for i in range(15)]))
    d = k.siapkan_seri(ds, "pie", "n", ["v"], maks_kategori=10)
    assert len(d["label"]) == len(k.PALET) + 1 and d["label"][-1].startswith("Lainnya")


def test_gambar_grafik_paralel_aman(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_dataset, "DIR_DATASET", tmp_path)
    ds = chat_dataset.muat(chat_dataset.simpan(["n", "v"], [[f"k{i}", i + 1] for i in range(6)]))
    hasil, galat = [], []

    def gambar(jenis):
        try:
            hasil.append(k.gambar_grafik(ds, jenis, "n", ["v"]))
        except Exception as e:  # noqa: BLE001
            galat.append(e)
    th = [threading.Thread(target=gambar, args=(j,)) for j in ("bar", "pie", "line", "bar", "pie", "line")]
    [t.start() for t in th]
    [t.join(30) for t in th]
    assert not galat and len(hasil) == 6 and all(h[:4] == b"\x89PNG" for h in hasil)


# ---------- harga kuota tetap konsisten ----------

def test_harga_places_dari_env(monkeypatch):
    monkeypatch.setenv("CHAT_HARGA_PLACES_USD", "0.02")
    assert chat_kuota.harga_places() == pytest.approx(0.02)


# ---------- pool DB: DB mati -> tidak menunggu pool di tiap panggilan ----------

def test_pool_dilewati_sementara_saat_db_mati(monkeypatch):
    import db

    class _PoolMati:
        dipanggil = 0

        def connection(self, timeout):
            _PoolMati.dipanggil += 1
            raise db.PoolTimeout("tidak ada koneksi")

        def get_stats(self):
            return {"pool_size": 0}

    class _Langsung:
        def __enter__(self):
            raise db.psycopg.OperationalError("DB mati")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(db, "_get_pool", lambda: _PoolMati())
    monkeypatch.setattr(db, "_koneksi_langsung", lambda: _Langsung())
    monkeypatch.setattr(db, "_lewati_pool_sampai", 0.0)
    for _ in range(3):
        with pytest.raises(db.psycopg.OperationalError):
            with db.db_cursor():
                pass
    assert _PoolMati.dipanggil == 1  # hanya panggilan pertama yg menunggu pool
