"""Eksekusi tool paralel dlm satu putaran (chat_providers._jalankan_tool_berurutan_atau_paralel)."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

import chat_providers as cp


@pytest.fixture
def tool_palsu(monkeypatch):
    jalan = {"maks_bersamaan": 0, "sekarang": 0}
    kunci = threading.Lock()

    def palsu(name, args, actions):
        with kunci:
            jalan["sekarang"] += 1
            jalan["maks_bersamaan"] = max(jalan["maks_bersamaan"], jalan["sekarang"])
        time.sleep(args.get("tidur", 0.2))
        with kunci:
            jalan["sekarang"] -= 1
        if args.get("rusak"):
            raise RuntimeError("tool rusak")
        actions.append({"nama": f"aksi_{args['i']}", "argumen": {}})
        return {"i": args["i"], "peran": cp._PERAN.get(), "punya_jejak": cp._JEJAK.get() is not None}

    monkeypatch.setattr(cp, "_jalankan_tool", palsu)
    cp._JEJAK.set(cp._jejak_baru())
    cp._HASIL_TOOL.set([])
    cp._PERAN.set("umum")
    yield jalan
    cp._PERAN.set(None)


def test_paralel_urutan_dan_konteks(tool_palsu):
    actions = []
    mulai = time.time()
    # yg pertama paling lama: selesainya terbalik, urutan hasil & aksi harus tetap
    hasil = cp._jalankan_tool_berurutan_atau_paralel(
        [("q", {"i": 0, "tidur": 0.3}), ("q", {"i": 1, "tidur": 0.1}), ("q", {"i": 2, "tidur": 0.2})], actions)
    lama = time.time() - mulai
    assert [h["i"] for h in hasil] == [0, 1, 2]
    assert [a["nama"] for a in actions] == ["aksi_0", "aksi_1", "aksi_2"]
    assert tool_palsu["maks_bersamaan"] == 3 and lama < 0.55  # berurutan = 0,6 dtk
    assert all(h["peran"] == "umum" and h["punya_jejak"] for h in hasil)  # contextvars sampai ke thread
    assert len(cp._JEJAK.get()["tools"]) == 3  # jejak bersama tetap tercatat


def test_satu_tool_rusak_tidak_menjatuhkan_lainnya(tool_palsu):
    hasil = cp._jalankan_tool_berurutan_atau_paralel([("q", {"i": 0, "rusak": True}), ("q", {"i": 1})], [])
    assert "error" in hasil[0] and hasil[1]["i"] == 1


def test_batas_thread_dari_env(tool_palsu, monkeypatch):
    monkeypatch.setenv("CHAT_TOOL_PARALEL", "1")
    cp._jalankan_tool_berurutan_atau_paralel([("q", {"i": i, "tidur": 0.05}) for i in range(3)], [])
    assert tool_palsu["maks_bersamaan"] == 1


def test_satu_panggilan_tanpa_thread(tool_palsu, monkeypatch):
    def jangan(*a, **k):
        raise AssertionError("tidak boleh membuat pool thread utk 1 tool")
    monkeypatch.setattr(cp, "ThreadPoolExecutor", jangan)
    assert cp._jalankan_tool_berurutan_atau_paralel([("q", {"i": 7, "tidur": 0})], [])[0]["i"] == 7


def test_loop_claude_menjalankan_blok_tool_bersamaan(tool_palsu, monkeypatch):
    dikirim = []

    class _Klien:
        def __init__(self, **_):
            self.messages = self
            self.n = 0

        def create(self, **kw):
            dikirim.append(json.loads(json.dumps(kw["messages"], default=lambda o: o.__dict__)))
            self.n += 1
            u = SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0)
            if self.n == 1:
                blok = [SimpleNamespace(type="tool_use", name="q", id=f"t{i}", input={"i": i, "tidur": 0.2}) for i in range(3)]
                return SimpleNamespace(content=blok, usage=u, stop_reason="tool_use")
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="selesai")], usage=u, stop_reason="end_turn")

    monkeypatch.setattr(cp.anthropic, "Anthropic", _Klien)
    monkeypatch.setattr(cp, "_chat_system_text", lambda *a, **k: "S")
    cp._MULAI.set(None)
    mulai = time.time()
    teks, actions = cp._call_claude("k", "m", [SimpleNamespace(role="user", text="bandingkan 3 provinsi")], None)
    assert teks == "selesai" and time.time() - mulai < 0.5
    hasil = dikirim[1][-1]["content"]
    assert [r["tool_use_id"] for r in hasil] == ["t0", "t1", "t2"]  # tiap hasil di tool_use_id yg benar
    assert [json.loads(r["content"])["i"] for r in hasil] == [0, 1, 2]
