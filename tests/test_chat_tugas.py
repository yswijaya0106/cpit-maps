"""Tugas latar chat (chat_tugas.py) + laporan langkah & tombol Hentikan di
chat_providers. Tanpa DB & tanpa API."""
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import chat_kuota
import chat_providers as cp
import chat_tugas


@pytest.fixture(autouse=True)
def dir_tugas(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_tugas, "DIR_TUGAS", tmp_path / "tugas")
    yield
    cp._PROGRES.set(None)
    cp._CEK_BATAL.set(None)


def _tunggu(th):
    th.join(timeout=10)
    assert not th.is_alive()


def test_langkah_dan_baca_sejak():
    t = chat_tugas.buat("budi", "berapa usulan di Aceh?")
    t.langkah("Menjalankan query database")
    t.langkah("Menjalankan query database")  # berturut-turut sama -> tidak diulang
    t.langkah("Membuat grafik")
    st = chat_tugas.baca(t.id, "budi")
    assert st["status"] == "berjalan" and st["jumlah_langkah"] == 2
    assert [x["teks"] for x in st["langkah"]] == ["Menjalankan query database", "Membuat grafik"]
    assert [x["teks"] for x in chat_tugas.baca(t.id, "budi", sejak=1)["langkah"]] == ["Membuat grafik"]


def test_hanya_pemilik_dan_id_valid():
    t = chat_tugas.buat("budi", "x")
    assert chat_tugas.baca(t.id, "ani") is None
    assert chat_tugas.baca("../../etc/passwd", "budi") is None
    assert chat_tugas.baca("ffffffffffffffff", "budi") is None
    assert chat_tugas.batalkan(t.id, "ani") is False


def test_tugas_macet_dianggap_putus(monkeypatch):
    t = chat_tugas.buat("budi", "x")
    data = json.loads(chat_tugas._p(t.id).read_text())
    data["diperbarui"] = time.time() - chat_tugas.batas_macet_detik() - 5
    chat_tugas._p(t.id).write_text(json.dumps(data))
    st = chat_tugas.baca(t.id, "budi")
    assert st["status"] == "galat" and "dimulai ulang" in st["galat"]["detail"]


def test_jalankan_selesai_dan_lepas_slot():
    t = chat_tugas.buat("budi", "x")
    dilepas = []

    def kerja(tg):
        tg.langkah("Memahami pertanyaan")
        return {"reply": "jawab"}

    _tunggu(chat_tugas.jalankan(t, kerja, saat_selesai=lambda: dilepas.append(1)))
    st = chat_tugas.baca(t.id, "budi")
    assert st["status"] == "selesai" and st["hasil"] == {"reply": "jawab"} and dilepas == [1]


@pytest.mark.parametrize("galat,status,kode,potongan", [
    (HTTPException(429, "Kuota asisten hari ini sudah habis"), "galat", 429, "Kuota"),
    (HTTPException(499, "Dihentikan oleh pengguna."), "dibatalkan", 499, "Dihentikan"),
    (RuntimeError("rahasia internal"), "galat", 500, "Terjadi kesalahan"),  # pesan internal tidak bocor
])
def test_jalankan_gagal(galat, status, kode, potongan):
    t = chat_tugas.buat("budi", "x")
    dilepas = []

    def kerja(_):
        raise galat

    _tunggu(chat_tugas.jalankan(t, kerja, saat_selesai=lambda: dilepas.append(1)))
    st = chat_tugas.baca(t.id, "budi")
    assert st["status"] == status and st["galat"]["kode"] == kode and potongan in st["galat"]["detail"]
    assert "rahasia" not in st["galat"]["detail"] and dilepas == [1]


def test_batalkan_menandai_tugas():
    t = chat_tugas.buat("budi", "x")
    assert not t.dibatalkan()
    assert chat_tugas.batalkan(t.id, "budi") is True
    assert t.dibatalkan()
    t.selesai({})
    assert chat_tugas.batalkan(t.id, "budi") is False  # sudah selesai


def test_slot_ambil_lepas(monkeypatch):
    monkeypatch.setenv("CHAT_MAKS_SERENTAK", "1")
    chat_kuota.ambil_slot("budi")
    with pytest.raises(HTTPException):
        chat_kuota.ambil_slot("budi")
    chat_kuota.lepas_slot("budi")
    chat_kuota.ambil_slot("budi")
    chat_kuota.lepas_slot("budi")
    assert "budi" not in chat_kuota._SERENTAK


# ---------- hook di chat_providers ----------

def test_batas_habis_melempar_dibatalkan():
    cp._JEJAK.set(cp._jejak_baru())
    cp._MULAI.set(None)
    cp._CEK_BATAL.set(lambda: True)
    with pytest.raises(cp._Dibatalkan):
        cp._batas_habis()
    cp._CEK_BATAL.set(lambda: False)
    assert cp._batas_habis() is None


def test_laporan_langkah_dari_tool(monkeypatch):
    langkah = []
    cp._PROGRES.set(langkah.append)
    cp._JEJAK.set(cp._jejak_baru())
    cp._HASIL_TOOL.set([])
    monkeypatch.setattr(cp, "_jalankan_tool", lambda name, args, actions: {"ok": True})
    cp._run_tool_call("jalankan_query_sql", {"sql": "SELECT 1"}, [])
    cp._run_tool_call("tool_baru_tanpa_label", {}, [])
    assert langkah == ["Menjalankan query database", "Menjalankan tool baru tanpa label"]


def test_laporan_gagal_tidak_menggagalkan_jawaban():
    def rusak(_):
        raise OSError("disk penuh")
    cp._PROGRES.set(rusak)
    cp._lapor("apa saja")  # tidak melempar


def test_call_chat_dibatalkan_jadi_499_tanpa_provider_lain(monkeypatch):
    dipanggil = []

    def provider_a(msgs, ctx):
        dipanggil.append("A")
        raise cp._Dibatalkan("dihentikan pengguna")

    def provider_b(msgs, ctx):
        dipanggil.append("B")
        return "jawaban", []

    monkeypatch.setattr(cp, "_chat_providers", lambda: [("A", "a", provider_a), ("B", "b", provider_b)])
    with pytest.raises(HTTPException) as e:
        cp._call_chat([SimpleNamespace(role="user", text="halo")], None, "budi", "user")
    assert e.value.status_code == 499 and dipanggil == ["A"]
