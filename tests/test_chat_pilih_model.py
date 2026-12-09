"""Pilihan model di panel chat: Otomatis / Claude / DeepSeek (ChatRequest.provider)."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app
import chat_providers as cp


def _req():
    return SimpleNamespace(state=SimpleNamespace(role="user"), cookies={}, headers={})


@pytest.fixture(autouse=True)
def tanpa_identitas(monkeypatch):
    monkeypatch.setattr(app, "_resolve_identity", lambda request: {"username": "uji"})


@pytest.mark.parametrize("nilai,harap", [
    (None, None), ("", None), ("otomatis", None), ("Otomatis", None),
    ("claude", "Claude"), ("DeepSeek", "DeepSeek"),
])
def test_pilihan_dipetakan_ke_nama_provider(nilai, harap):
    payload = app.ChatRequest(messages=[app.ChatMessage(role="user", text="halo")], provider=nilai)
    assert app._siapkan_chat(payload, _req())["provider"] == harap


def test_pilihan_tak_dikenal_ditolak():
    payload = app.ChatRequest(messages=[app.ChatMessage(role="user", text="halo")], provider="groq")
    with pytest.raises(HTTPException) as e:
        app._siapkan_chat(payload, _req())
    assert e.value.status_code == 400


def test_pilihan_provider_mengikuti_api_key(monkeypatch):
    monkeypatch.setenv("CLOUDE_API_KEY", "x")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    hasil = {p["id"]: p["tersedia"] for p in cp.pilihan_provider()}
    assert hasil == {"claude": True, "deepseek": False}


def test_provider_dipilih_tanpa_cadangan(monkeypatch):
    dipanggil = []

    def palsu(nama):
        def call(msgs, ctx):
            dipanggil.append(nama)
            raise RuntimeError("kredit habis")
        return call

    monkeypatch.setattr(cp, "_chat_providers", lambda: [("Claude", "m1", palsu("Claude")),
                                                        ("DeepSeek", "m2", palsu("DeepSeek"))])
    with pytest.raises(HTTPException) as e:
        cp._call_chat([app.ChatMessage(role="user", text="halo")], None, hanya_provider="Claude")
    assert dipanggil == ["Claude"]
    assert e.value.status_code == 502 and "Otomatis" in e.value.detail
