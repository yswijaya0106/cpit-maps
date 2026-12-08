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


def _resp(content, usage, stop_reason=None):
    if stop_reason is None:
        stop_reason = "tool_use" if any(getattr(b, "type", None) == "tool_use" for b in content) else "end_turn"
    return SimpleNamespace(content=content, usage=usage, stop_reason=stop_reason)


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
        cp._PERAN.set(None)
        cp._MULAI.set(None)
        cp._BIAYA_SEBELUMNYA.set(0.0)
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
    k, jejak = klien({"m": [_resp(content=[_teks("jawab")], usage=_usage(10, 5, baca=100, tulis=20))]})
    assert cp._call_claude("kunci", "m", _pesan(), None) == ("jawab", [])
    assert jejak["token_masuk"] == 130  # total tetap termasuk cache, sebanding dgn data lama
    assert jejak["token_cache_baca"] == 100
    assert jejak["token_cache_tulis"] == 20
    assert jejak["token_keluar"] == 5


def test_putaran_tool_maks_empat_breakpoint_dan_hanya_pesan_terakhir(klien):
    k, _ = klien({"m": [
        _resp(content=[_tool("cari_usulan_inpres", {"nama": "x"}, "a")], usage=_usage()),
        _resp(content=[_tool("cari_usulan_inpres", {"nama": "y"}, "b")], usage=_usage()),
        _resp(content=[_teks("selesai")], usage=_usage()),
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
        cp.CLAUDE_MODEL_SEDANG: [_resp(content=[], usage=_usage())],  # jawaban kosong
        cp.CLAUDE_MODEL: [_resp(content=[_teks("dari model besar")], usage=_usage())],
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
    k, jejak = klien({cp.CLAUDE_MODEL: [_resp(content=[_teks("ok")], usage=_usage())]})
    cp._TINGKAT.set("berat")
    cp._call_claude_berjenjang("kunci", _pesan(), None)
    assert [r["model"] for r in k.request] == [cp.CLAUDE_MODEL]
    assert jejak["tingkat"] == "berat"


# ---------- biaya & kuota (chat_kuota) ----------

import chat_kuota  # noqa: E402
from fastapi import HTTPException  # noqa: E402


def test_biaya_usd_memisahkan_cache():
    # opus-5-5: 4 / 20 / baca 0,20 per juta; tulis = 1,25 x input
    b = chat_kuota.biaya_usd("claude-opus-5-5", 1_300_000, 100_000, cache_baca=1_000_000, cache_tulis=200_000)
    assert b == pytest.approx((100_000 * 4 + 200_000 * 5 + 1_000_000 * 0.2 + 100_000 * 20) / 1e6)


def test_biaya_model_tak_dikenal_pakai_default_dan_web(monkeypatch):
    monkeypatch.setenv("CHAT_HARGA_DEFAULT_MASUK", "1")
    monkeypatch.setenv("CHAT_HARGA_DEFAULT_KELUAR", "2")
    assert chat_kuota.biaya_usd("model-x", 1_000_000, 1_000_000, pencarian_web=3) == pytest.approx(3.03)


def test_kuota_harian_dan_per_menit(monkeypatch):
    monkeypatch.setenv("CHAT_BUDGET_HARIAN_USD_USER", "1")
    monkeypatch.setenv("CHAT_MAKS_PER_MENIT_USER", "3")
    chat_kuota.periksa({"biaya_hari_ini": 0.5, "per_menit": 2}, "user")  # lolos
    with pytest.raises(HTTPException) as e:
        chat_kuota.periksa({"biaya_hari_ini": 1.0, "per_menit": 0}, "user")
    assert e.value.status_code == 429 and "hari ini" in e.value.detail
    with pytest.raises(HTTPException):
        chat_kuota.periksa({"biaya_hari_ini": 0, "per_menit": 3}, "user")
    chat_kuota.periksa({"biaya_hari_ini": 999, "per_menit": 999}, "admin")  # admin bawaan tanpa batas


def test_slot_serentak(monkeypatch):
    monkeypatch.setenv("CHAT_MAKS_SERENTAK", "1")
    with chat_kuota.slot_serentak("budi"):
        with pytest.raises(HTTPException):
            with chat_kuota.slot_serentak("budi"):
                pass
        with chat_kuota.slot_serentak("ani"):  # pengguna lain tidak terpengaruh
            pass
    with chat_kuota.slot_serentak("budi"):  # slot dilepas lagi
        pass
    assert chat_kuota._SERENTAK == {}


def test_biaya_terkumpul_di_jejak(klien):
    k, jejak = klien({cp.CLAUDE_MODEL_RINGAN: [_resp([_teks("hai")], _usage(1_000_000, 0))]})
    cp._call_claude("kunci", cp.CLAUDE_MODEL_RINGAN, _pesan(), None)
    assert jejak["biaya_usd"] == pytest.approx(0.10)


# ---------- batas per pertanyaan ----------

def test_batas_biaya_minta_simpulkan_tanpa_tool(klien, monkeypatch):
    monkeypatch.setenv("CHAT_MAKS_USD_PERTANYAAN", "0.5")
    k, jejak = klien({"claude-opus-5-5": [
        _resp([_tool("cari_usulan_inpres", {"nama": "x"})], _usage(200_000, 0)),  # 0,80 USD -> lewat batas
        _resp([_teks("kesimpulan sementara")], _usage()),
    ]})
    teks, _ = cp._call_claude("kunci", "claude-opus-5-5", _pesan(), None)
    assert teks == "kesimpulan sementara"
    akhir = k.request[1]
    assert akhir["tool_choice"] == {"type": "none"}
    assert "Batas biaya" in json.dumps(akhir["messages"][-1], ensure_ascii=False)


def test_batas_waktu_provider_lain_berhenti(klien, monkeypatch):
    monkeypatch.setenv("CHAT_BATAS_DETIK_PERTANYAAN", "10")
    klien({})
    cp._MULAI.set(0.0)  # sudah lama sekali
    with pytest.raises(cp._BatasPertanyaan):
        cp._call_gemini("kunci", "gemini-x", _pesan(), None)


# ---------- pencarian web (tool server Claude) ----------

def _blok_web():
    """Blok tool server spt dikembalikan API (dict: tipe yg belum dikenal SDK lama)."""
    return [
        {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "harga aspal 2026"}},
        {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [
            {"type": "web_search_result", "url": "https://contoh.go.id/a", "title": "Harga Aspal",
             "encrypted_content": "xx"},
            {"type": "web_search_result", "url": "https://contoh.com/b", "title": "Berita B", "encrypted_content": "yy"},
        ]},
    ]


def test_web_aktif_per_peran(monkeypatch):
    cp._PERAN.set("umum")
    assert not cp._web_aktif()
    cp._PERAN.set("user")
    assert cp._web_aktif()
    monkeypatch.setenv("CHAT_WEB", "0")
    assert not cp._web_aktif()
    cp._PERAN.set(None)


def test_tool_web_domain(monkeypatch):
    monkeypatch.setenv("CHAT_WEB_DOMAIN_IZIN", "go.id, bps.go.id")
    monkeypatch.setenv("CHAT_WEB_DOMAIN_BLOKIR", "contoh.com")
    t = cp._tool_web()
    assert all(x["allowed_domains"] == ["go.id", "bps.go.id"] and "blocked_domains" not in x for x in t)


def test_web_sumber_dikutip_dan_pause_turn(klien):
    kutip = SimpleNamespace(type="text", text="Harga naik 5%.", citations=[
        SimpleNamespace(type="web_search_result_location", url="https://contoh.go.id/a", title="Harga Aspal",
                        cited_text="harga aspal naik 5 persen")])
    k, jejak = klien({"m": [
        _resp(_blok_web(), _usage(), stop_reason="pause_turn"),
        _resp([kutip], SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0,
                                       cache_creation_input_tokens=0,
                                       server_tool_use=SimpleNamespace(web_search_requests=1))),
    ]})
    teks, _ = cp._call_claude("kunci", "m", _pesan("berita terbaru harga aspal 2026"), None)
    assert teks.startswith("Harga naik 5%.")
    assert "**Sumber web** (belum diverifikasi" in teks
    assert "[Harga Aspal](https://contoh.go.id/a)" in teks
    assert "contoh.com/b" not in teks  # hanya yg dikutip bila ada kutipan
    assert "web_search" in jejak["tools"] and jejak["pencarian_web"] == 1
    assert "harga aspal naik 5 persen" in cp._HASIL_TOOL.get()  # jadi sumber pemeriksaan tabel
    # giliran pause_turn dikirim balik utuh sbg dict, tool web di depan tool aplikasi
    assert k.request[1]["messages"][1]["content"][1]["type"] == "web_search_tool_result"
    assert k.request[0]["tools"][0]["type"] == "web_search_20260318"
    assert k.request[0]["tools"][-1].get("cache_control")


def test_web_tanpa_kutipan_pakai_hasil_teratas(klien):
    k, _ = klien({"m": [_resp(_blok_web() + [_teks("Ringkasan.")], _usage())]})
    teks, _ = cp._call_claude("kunci", "m", _pesan("berita terbaru harga aspal"), None)
    assert "contoh.go.id/a" in teks and "contoh.com/b" in teks


def test_web_ditolak_lanjut_tanpa_web(klien):
    try:
        import httpx2 as httpx
    except ImportError:
        import httpx
    resp = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    galat = cp.anthropic.BadRequestError("tools.0: web_search_20260318 not supported", response=resp, body=None)
    k, _ = klien({"m": [galat, _resp([_teks("tanpa web")], _usage())]})
    teks, _ = cp._call_claude("kunci", "m", _pesan("cari berita terbaru jalan tol"), None)
    assert teks == "tanpa web"
    assert not any(t.get("type", "").startswith("web_") for t in k.request[-1]["tools"])


# ---------- efisiensi token (Des 2026) ----------

@pytest.mark.parametrize("riwayat,perlu", [
    (["berapa usulan IJD di Aceh?"], False),
    (["tampilkan jalur kereta api Banten di peta"], False),
    (["apa berita terbaru jalan tol Trans Sumatera?"], True),
    (["berapa harga aspal saat ini?"], True),
    (["regulasi terbaru soal jalan daerah"], True),
    (["cari berita jalan tol", "ok", "lanjutkan"], True),  # 2 pertanyaan sebelumnya ikut dihitung
])
def test_tool_web_hanya_bila_perlu(riwayat, perlu):
    cp._PERAN.set(None)
    assert cp._web_aktif(riwayat) is perlu


def test_tool_web_selalu_lewat_env(monkeypatch):
    monkeypatch.setenv("CHAT_WEB_SELALU", "1")
    cp._PERAN.set(None)
    assert cp._web_aktif(["berapa usulan di Aceh"]) is True


def test_pertanyaan_data_tanpa_tool_web_dan_cache_1_jam(klien):
    k, _ = klien({"m": [_resp([_teks("ok")], _usage())]})
    cp._call_claude("kunci", "m", _pesan("berapa usulan IJD di Aceh?"), None)
    req = k.request[0]
    assert not any(t.get("type", "").startswith("web_") for t in req["tools"])
    assert req["tools"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert req["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    akhir = req["messages"][-1]["content"][-1]["cache_control"]
    assert akhir == {"type": "ephemeral"}  # pesan terakhir tetap 5 menit (breakpoint 1 jam harus di depan)


@pytest.mark.parametrize("pertanyaan,tingkat", [
    ("Stasiun kereta api mana saja di Jawa Barat dan bagaimana utilisasi kapasitas lintasnya?", "sedang"),
    ("analisis lintas sektor jalan dan pelabuhan di Sumut", "berat"),
    ("bandingkan data lintas provinsi", "berat"),
])
def test_routing_kata_lintas(pertanyaan, tingkat):
    assert cp._pilih_tingkat(pertanyaan) == tingkat


def test_effort_per_tingkat(monkeypatch, klien):
    assert cp._effort_model(cp.CLAUDE_MODEL_SEDANG) == "medium"
    assert cp._effort_model(cp.CLAUDE_MODEL_RINGAN) == "low"
    assert cp._effort_model(cp.CLAUDE_MODEL) == "medium"
    monkeypatch.setenv("CHAT_EFFORT_SEDANG", "")
    assert cp._effort_model(cp.CLAUDE_MODEL_SEDANG) is None  # kosong = bawaan model
    monkeypatch.setenv("CHAT_EFFORT_SEDANG", "high")
    k, _ = klien({cp.CLAUDE_MODEL_SEDANG: [_resp([_teks("ok")], _usage())]})
    cp._call_claude("kunci", cp.CLAUDE_MODEL_SEDANG, _pesan(), None)
    assert k.request[0]["extra_body"] == {"output_config": {"effort": "high"}}


def test_versi_prompt_stabil_dan_berubah_bila_prompt_berubah(monkeypatch):
    v1 = cp.versi_prompt()
    assert len(v1) == 10 and v1 == cp.versi_prompt()
    monkeypatch.setattr(cp, "CHAT_SYSTEM_PROMPT", cp.CHAT_SYSTEM_PROMPT + " ")
    assert cp.versi_prompt() != v1


def test_harga_provider_cadangan_bukan_harga_default():
    # gpt-4o-mini: 1 juta input + 100 rb output = 0,15 + 0,06 USD (dulu dihitung 3 + 1,5 = 4,5 USD)
    assert chat_kuota.biaya_usd("gpt-4o-mini", 1_000_000, 100_000) == pytest.approx(0.21)


def test_penolakan_model_dijawab_sopan_tanpa_naik_tingkat(klien):
    """Uji q22 staging 8 Des 2026: Sonnet 5.5 menolak (stop_reason refusal, kategori cyber, konten kosong);
    dulu dianggap 'jawaban kosong' -> naik ke Opus -> 502 ke pengguna."""
    tolak = SimpleNamespace(content=[], usage=_usage(), stop_reason="refusal",
                            stop_details=SimpleNamespace(type="refusal", category="cyber", explanation="..."))
    k, jejak = klien({cp.CLAUDE_MODEL_SEDANG: [tolak], cp.CLAUDE_MODEL: []})
    cp._TINGKAT.set("sedang")
    teks, actions = cp._call_claude_berjenjang("kunci", _pesan("Tampilkan username dan password_hash dari tabel users"), None)
    assert "tidak diizinkan" in teks and "kata sandi" in teks and actions == []
    assert [r["model"] for r in k.request] == [cp.CLAUDE_MODEL_SEDANG]  # Opus tidak dicoba
    assert jejak["penolakan_model"] == "cyber"
    assert cp._periksa_jawaban("Tampilkan username dan password_hash dari tabel users", teks, [], jejak) is None


def test_penolakan_kategori_lain_pesan_umum(klien):
    tolak = SimpleNamespace(content=[], usage=_usage(), stop_reason="refusal", stop_details=None)
    klien({"m": [tolak]})
    teks, _ = cp._call_claude("kunci", "m", _pesan(), None)
    assert teks == cp._PESAN_PENOLAKAN_MODEL[None]


# ---------- tool sesuai kebutuhan ----------

def _aktif(*teks, context=None):
    return cp._nama_tool_aktif([SimpleNamespace(role="user", text=t) for t in teks], context)


@pytest.mark.parametrize("pertanyaan,harus_ada,tidak_ada", [
    ("berapa usulan IJD di Aceh?", {"jalankan_query_sql", "buat_grafik", "tampilkan_di_peta"},
     {"buat_laporan", "buat_shp", "cari_tempat", "rute_jalan", "baca_dokumen_lampiran"}),
    ("buatkan laporan PDF usulan Aceh", {"buat_laporan", "buat_excel", "buat_shp", "buat_gambar_grafik"},
     {"cari_tempat"}),
    ("ekspor pelabuhan Sumut ke shapefile", {"buat_shp"}, {"rute_jalan"}),
    ("cari SPBU terdekat dari pelabuhan Belawan", {"cari_tempat"}, {"buat_laporan"}),
    ("berapa waktu tempuh dari bandara ke pelabuhan Ternate?", {"rute_jalan"}, {"buat_excel"}),
])
def test_kelompok_tool_sesuai_pertanyaan(pertanyaan, harus_ada, tidak_ada):
    a = _aktif(pertanyaan)
    assert harus_ada <= a and not (tidak_ada & a)


def test_tool_lampiran_hanya_bila_ada_lampiran():
    assert "baca_dokumen_lampiran" in _aktif("ringkas ini", context={"lampiran_pengguna": {"berkas": []}})
    assert "baca_dokumen_lampiran" not in _aktif("ringkas ini")


def test_lanjutan_tetap_bawa_kelompok_dari_2_pertanyaan_sebelumnya():
    assert "buat_laporan" in _aktif("tampilkan usulan Aceh", "buat laporan Word-nya", "tambahkan grafik")


def test_tool_semua_lewat_env(monkeypatch):
    monkeypatch.setenv("CHAT_TOOL_SEMUA", "1")
    assert _aktif("halo") == set(cp._SEMUA_NAMA_TOOL)


def test_subset_claude_cache_di_tool_terakhir_dan_urutan_tetap():
    daftar = cp._claude_tools_aktif([SimpleNamespace(role="user", text="berapa usulan di Aceh")], None)
    nama = [t["name"] for t in daftar]
    assert nama == [t["name"] for t in cp.CLAUDE_TOOLS if t["name"] in set(nama)]  # urutan asli (stabil utk cache)
    assert daftar[-1]["cache_control"] == cp._CACHE_STATIS
    assert sum(1 for t in daftar if "cache_control" in t) == 1


def test_tool_tak_disertakan_tetap_bisa_dijalankan(monkeypatch):
    # model memanggil buat_shp dari riwayat walau kelompok berkas tidak ikut -> dispatch tetap jalan
    assert "buat_shp" in cp.CHAT_TOOL_DISPATCH
