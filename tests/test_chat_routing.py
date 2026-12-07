"""Routing model Claude per pertanyaan, cache bertahap, dan pencatatan token cache
(chat_providers.py, standar pengembangan AI v1.21 §4.2/§4.3). Tanpa DB & tanpa API:
klien Anthropic dipalsukan."""
import json
from types import SimpleNamespace

import pytest

import chat_providers as cp


# ---------- _pilih_tingkat ----------

@pytest.mark.parametrize("pertanyaan", [
    "halo", "Terima kasih banyak ya!", "ok", "selamat pagi", "makasih kak 🙏",
    "apa itu NPR?", "apa kepanjangan IJD", "siapa kamu", "kamu bisa apa?",
])
def test_ringan(pertanyaan):
    assert cp._pilih_tingkat(pertanyaan) == "ringan"


@pytest.mark.parametrize("pertanyaan", [
    "ok, tampilkan usulan di Aceh",           # diawali sapaan tapi minta data
    "baik sekarang cari ruas di Sumut",
    "apa itu usulan dengan NPR tertinggi?",    # "apa itu" tapi minta data
    "yang nomor 3 tadi?",                      # lanjutan pendek: perlu memori, bukan ringan
    "tampilkan 10 usulan terbesar di Jawa Barat di peta",
    "berapa panjang jalan nasional di Bali",
])
def test_sedang(pertanyaan):
    assert cp._pilih_tingkat(pertanyaan) == "sedang"


@pytest.mark.parametrize("pertanyaan", [
    "analisis kemantapan jalan di Papua",
    "bandingkan usulan Aceh dan Sumut",
    "buat laporan prioritas usulan 2026",
    "kenapa skor usulan ini rendah?",
    "rekomendasi penanganan ruas rawan kecelakaan",
])
def test_berat(pertanyaan):
    assert cp._pilih_tingkat(pertanyaan) == "berat"


def test_berat_bila_panjang_atau_ada_lampiran():
    assert cp._pilih_tingkat("x " * 250) == "berat"
    assert cp._pilih_tingkat("halo", {"lampiran_pengguna": {"berkas": []}}) == "berat"


def test_routing_dimatikan(monkeypatch):
    monkeypatch.setattr(cp, "CHAT_ROUTING_MODEL", False)
    assert cp._pilih_tingkat("halo") == "berat"


def test_naik_tingkat():
    assert cp._naik_tingkat("ringan") == "sedang"
    assert cp._naik_tingkat("sedang") == "berat"
    assert cp._naik_tingkat("berat") == "berat"
    assert cp._naik_tingkat(None) == "berat"


# ---------- cache bertahap ----------

def test_cache_pesan_terakhir_teks():
    asli = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
            {"role": "user", "content": "c"}]
    hasil = cp._dengan_cache_pesan_terakhir(asli)
    assert hasil[-1]["content"] == [{"type": "text", "text": "c", "cache_control": {"type": "ephemeral"}}]
    assert asli[-1]["content"] == "c"  # riwayat asli tidak diubah
    assert hasil[:2] == asli[:2]


def test_cache_pesan_terakhir_tool_result():
    tr = [{"type": "tool_result", "tool_use_id": "1", "content": "x"},
          {"type": "tool_result", "tool_use_id": "2", "content": "y"}]
    asli = [{"role": "user", "content": tr}]
    hasil = cp._dengan_cache_pesan_terakhir(asli)
    assert "cache_control" not in hasil[0]["content"][0]
    assert hasil[0]["content"][1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in tr[1]


def test_cache_pesan_kosong_dibiarkan():
    asli = [{"role": "user", "content": "  "}]
    assert cp._dengan_cache_pesan_terakhir(asli) is asli
    assert cp._dengan_cache_pesan_terakhir([]) == []


# ---------- klien Anthropic palsu ----------

def _usage(inp=10, out=5, baca=0, tulis=0):
    return SimpleNamespace(input_tokens=inp, output_tokens=out,
                           cache_read_input_tokens=baca, cache_creation_input_tokens=tulis)


def _teks(t):
    return SimpleNamespace(type="text", text=t)


def _tool(nama, args, id_="t1"):
    return SimpleNamespace(type="tool_use", name=nama, input=args, id=id_)


class _KlienPalsu:
    """Antrian jawaban per model; mencatat setiap request."""

    def __init__(self, jawaban_per_model):
        self.jawaban = {k: list(v) for k, v in jawaban_per_model.items()}
        self.request = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        # salinan dalam: _call_claude menambah riwayat setelah request, request lama tidak boleh ikut berubah
        self.request.append(json.loads(json.dumps(kw, default=lambda o: o.__dict__)))
        isi = self.jawaban[kw["model"]].pop(0)
        if isinstance(isi, Exception):
            raise isi
        return isi


@pytest.fixture
def klien(monkeypatch):
    def pasang(jawaban_per_model):
        k = _KlienPalsu(jawaban_per_model)
        monkeypatch.setattr(cp.anthropic, "Anthropic", lambda **_: k)
        monkeypatch.setattr(cp, "_chat_system_text", lambda *a, **kw: "SISTEM")
        monkeypatch.setattr(cp, "_run_tool_call", lambda name, args, actions: {"ok": True})
        cp._CATATAN.set("")
        cp._HASIL_TOOL.set([])
        jejak = cp._jejak_baru()
        cp._JEJAK.set(jejak)
        return k, jejak
    return pasang


def _pesan(teks="pertanyaan"):
    return [SimpleNamespace(role="user", text=teks)]


def _breakpoint(req):
    n = sum(1 for t in req["tools"] if t.get("cache_control"))
    n += sum(1 for b in req["system"] if b.get("cache_control"))
    for m in req["messages"]:
        if isinstance(m["content"], list):
            n += sum(1 for b in m["content"] if isinstance(b, dict) and b.get("cache_control"))
    return n


def test_token_cache_dicatat_terpisah(klien):
    k, jejak = klien({"m": [SimpleNamespace(content=[_teks("jawab")], usage=_usage(10, 5, baca=100, tulis=20))]})
    assert cp._call_claude("kunci", "m", _pesan(), None) == ("jawab", [])
    assert jejak["token_masuk"] == 130  # total tetap termasuk cache, sebanding dgn data lama
    assert jejak["token_cache_baca"] == 100
    assert jejak["token_cache_tulis"] == 20
    assert jejak["token_keluar"] == 5


def test_putaran_tool_maks_empat_breakpoint_dan_hanya_pesan_terakhir(klien):
    k, _ = klien({"m": [
        SimpleNamespace(content=[_tool("cari_usulan_inpres", {"nama": "x"}, "a")], usage=_usage()),
        SimpleNamespace(content=[_tool("cari_usulan_inpres", {"nama": "y"}, "b")], usage=_usage()),
        SimpleNamespace(content=[_teks("selesai")], usage=_usage()),
    ]})
    teks, _ = cp._call_claude("kunci", "m", _pesan(), None)
    assert teks == "selesai"
    assert len(k.request) == 3
    for req in k.request:
        assert _breakpoint(req) <= 4
        akhir = req["messages"][-1]["content"]
        assert isinstance(akhir, list) and akhir[-1].get("cache_control")
        for m in req["messages"][:-1]:  # breakpoint putaran lalu tidak menumpuk
            if isinstance(m["content"], list):
                assert not any(isinstance(b, dict) and b.get("cache_control") for b in m["content"])


def test_eskalasi_saat_model_kecil_gagal(klien):
    k, jejak = klien({
        cp.CLAUDE_MODEL_SEDANG: [SimpleNamespace(content=[], usage=_usage())],  # jawaban kosong
        cp.CLAUDE_MODEL: [SimpleNamespace(content=[_teks("dari model besar")], usage=_usage())],
    })
    cp._TINGKAT.set("sedang")
    teks, _ = cp._call_claude_berjenjang("kunci", _pesan(), None)
    assert teks == "dari model besar"
    assert jejak["model"] == cp.CLAUDE_MODEL and jejak["tingkat"] == "berat"
    assert [e["tingkat"] for e in jejak["eskalasi"]] == ["sedang"]
    assert [r["model"] for r in k.request] == [cp.CLAUDE_MODEL_SEDANG, cp.CLAUDE_MODEL]


def test_tanpa_eskalasi_bila_kredit_habis(klien):
    try:
        import httpx2 as httpx  # anthropic>=1.0
    except ImportError:
        import httpx  # anthropic 0.x (versi di requirements.txt)
    resp = httpx.Response(429, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    galat = cp.anthropic.RateLimitError("kuota habis", response=resp, body=None)
    k, jejak = klien({cp.CLAUDE_MODEL_RINGAN: [galat], cp.CLAUDE_MODEL_SEDANG: [], cp.CLAUDE_MODEL: []})
    cp._TINGKAT.set("ringan")
    with pytest.raises(cp._ClaudeGagal) as e:
        cp._call_claude_berjenjang("kunci", _pesan(), None)
    assert not e.value.eskalasi
    assert len(k.request) == 1  # model lain tidak dicoba sia-sia; _call_chat lanjut ke provider berikutnya


def test_tingkat_berat_langsung_model_besar(klien):
    k, jejak = klien({cp.CLAUDE_MODEL: [SimpleNamespace(content=[_teks("ok")], usage=_usage())]})
    cp._TINGKAT.set("berat")
    cp._call_claude_berjenjang("kunci", _pesan(), None)
    assert [r["model"] for r in k.request] == [cp.CLAUDE_MODEL]
    assert jejak["tingkat"] == "berat"
