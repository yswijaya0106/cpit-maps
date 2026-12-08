"""Keluaran berkas asisten chat (chat_keluaran.py + penyimpanan di chat_dataset +
tool buat_laporan/buat_gambar_grafik/buat_excel). Tanpa DB & tanpa API: dataset
disimpan di direktori sementara."""
import io

import pytest

import chat_dataset
import chat_keluaran as k
import chat_providers as cp


@pytest.fixture
def penyimpanan(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_dataset, "DIR_DATASET", tmp_path / "ds")
    monkeypatch.setattr(chat_dataset, "DIR_FILE", tmp_path / "file")
    cp._PENGGUNA.set("uji")
    return tmp_path


def _ds_provinsi():
    rows = [["Aceh", 120, 1500.5], ["Sumatera Utara", 310, 3875.0], ["Riau", 140, 1750.25],
            ["Jawa Barat", 420, 5250.0], ["Bali", 45, 562.5]]
    return chat_dataset.simpan(["provinsi", "jumlah", "nilai_miliar"], rows, judul="Usulan per provinsi",
                               sql="SELECT provinsi, count(*) AS jumlah ... GROUP BY 1")


def _id(hasil):
    return hasil["id"] if isinstance(hasil, dict) else hasil


# ---------- format & penyiapan seri ----------

def test_fmt_angka_indonesia():
    assert k.fmt_angka(1234567.891) == "1.234.567,89"  # tabel: tidak dibulatkan ke bilangan bulat
    assert k.fmt_angka(1234567.891, ringkas=True) == "1.234.568"  # label grafik
    assert k.fmt_angka(1500.5) == "1.500,5"
    assert k.fmt_angka(3.14159) == "3,14"
    assert k.fmt_angka(12) == "12"
    assert k.fmt_angka(None) == ""
    assert k.fmt_angka("Aceh") == "Aceh"


def test_siapkan_seri_urut_potong(penyimpanan):
    ds = chat_dataset.muat(_id(_ds_provinsi()))
    d = k.siapkan_seri(ds, "bar", "provinsi", ["jumlah"], "desc", 3)
    assert d["label"] == ["Jawa Barat", "Sumatera Utara", "Riau"]
    assert d["nilai"] == [[420, 310, 140]]
    assert d["terpotong"] == 2


def test_siapkan_seri_pie_dilipat_ke_lainnya(penyimpanan):
    ds = chat_dataset.muat(_id(_ds_provinsi()))
    d = k.siapkan_seri(ds, "pie", "provinsi", ["jumlah"], maks_kategori=2)
    assert d["label"] == ["Jawa Barat", "Sumatera Utara", "Lainnya (3)"]
    assert d["nilai"][0] == [420, 310, 120 + 140 + 45]  # total tetap utuh


def test_validasi_dan_peringatan_skala(penyimpanan):
    ds = chat_dataset.muat(_id(_ds_provinsi()))
    assert k.validasi_grafik(ds, "provinsi", ["jumlah"]) is None
    assert "tidak ada" in k.validasi_grafik(ds, "provinsi", ["xx"])
    assert "bukan angka" in k.validasi_grafik(ds, "jumlah", ["provinsi"])
    assert k.peringatan_skala(ds, "bar", ["jumlah"]) is None
    ds2 = chat_dataset.muat(_id(chat_dataset.simpan(["a", "kecil", "besar"], [["x", 1, 1000], ["y", 2, 900]])))
    assert "satu grafik per kolom" in k.peringatan_skala(ds2, "bar", ["kecil", "besar"])


@pytest.mark.parametrize("jenis,kolom_label,kolom_nilai", [
    ("bar", "provinsi", ["jumlah"]), ("bar", "provinsi", ["jumlah", "nilai_miliar"]),
    ("line", "provinsi", ["jumlah"]), ("pie", "provinsi", ["jumlah"]), ("scatter", "jumlah", ["nilai_miliar"]),
])
def test_gambar_grafik_png(penyimpanan, jenis, kolom_label, kolom_nilai):
    ds = chat_dataset.muat(_id(_ds_provinsi()))
    png = k.gambar_grafik(ds, jenis, kolom_label, kolom_nilai, "Uji")
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    from PIL import Image
    assert Image.open(io.BytesIO(png)).size == (1600, 900)


# ---------- penyimpanan berkas ----------

def test_simpan_muat_file_dan_kompat_docx_lama(penyimpanan):
    h = chat_dataset.simpan_file(b"%PDF-1.4 isi", "pdf", "Laporan Uji")
    assert h["format"] == "pdf" and h["nama_berkas"].endswith(".pdf")
    konten, nama, mime = chat_dataset.muat_file(h["file_id"])
    assert konten.startswith(b"%PDF") and mime == "application/pdf" and nama == h["nama_berkas"]
    # berkas lama (sebelum multi-format): meta tanpa 'ext' -> tetap docx
    lama = "0123456789abcdef"
    (chat_dataset.DIR_FILE / f"{lama}.docx").write_bytes(b"PK..")
    (chat_dataset.DIR_FILE / f"{lama}.json").write_text('{"nama": "lama.docx"}', encoding="utf-8")
    assert chat_dataset.muat_file(lama)[1:] == ("lama.docx", chat_dataset.MIME_BERKAS["docx"])
    assert chat_dataset.muat_file("../etc/passwd") is None
    with pytest.raises(ValueError):
        chat_dataset.simpan_file(b"x", "exe", "x")


# ---------- laporan & Excel ----------

_MD = """## Ringkasan
Total **1.035 usulan** di lima provinsi; lihat [sumber](https://contoh.go.id/a).

- Jawa Barat terbanyak
1. Langkah satu

| Provinsi | Jumlah |
|---|---|
| Jawa Barat | 420 |

> Catatan: draf <bukan final> & perlu verifikasi
"""


def test_laporan_pdf(penyimpanan):
    ds_id = _id(_ds_provinsi())
    ds = chat_dataset.muat(ds_id)
    png = k.gambar_grafik(ds, "bar", "provinsi", ["jumlah"], "Grafik uji")
    pdf = k.buat_laporan_pdf("Laporan & Uji <1>", _MD, [ds_id], "uji", [("Grafik uji", png)])
    assert pdf.startswith(b"%PDF")
    from pypdf import PdfReader
    teks = "\n".join(h.extract_text() for h in PdfReader(io.BytesIO(pdf)).pages)
    for potongan in ("Laporan & Uji <1>", "Ringkasan", "Draf analisis", "Gambar 1. Grafik uji",
                     "Lampiran 1. Usulan per provinsi", "Sumatera Utara", "Halaman 1"):
        assert potongan in teks, potongan


def test_laporan_md(penyimpanan):
    ds_id = _id(_ds_provinsi())
    md = k.buat_laporan_md("Laporan Uji", _MD, [ds_id], "uji", ["Grafik A"]).decode("utf-8")
    assert md.startswith("# Laporan Uji")
    assert "Draf analisis" in md and "## Lampiran 1. Usulan per provinsi" in md
    assert "| Sumatera Utara | 310 | 3.875 |" in md and "| Aceh | 120 | 1.500,5 |" in md
    assert "```sql" in md and "Grafik A" in md


def test_excel_multi_lembar(penyimpanan):
    a = chat_dataset.muat(_id(_ds_provinsi()))
    b = chat_dataset.muat(_id(chat_dataset.simpan(["x", "y"], [[1, 2]], judul="Kedua", sql="SELECT 1")))
    png = k.gambar_grafik(a, "pie", "provinsi", ["jumlah"])
    isi = k.buat_excel("Gabungan", [(a, "Per provinsi"), (b, "Per provinsi"), (b, "Metode")], [("Pie", png)], "uji")
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(isi))
    assert wb.sheetnames == ["Per provinsi", "Per provinsi (2)", "Metode (2)", "Grafik", "Metode"]
    assert wb["Per provinsi"]["A1"].value == "provinsi" and wb["Per provinsi"].max_row == 6
    metode = " ".join(str(c.value) for r in wb["Metode"].iter_rows() for c in r if c.value)
    assert "SELECT 1" in metode and "Draf analisis AI" in metode
    assert len(wb["Grafik"]._images) == 1


# ---------- tool chat ----------

def test_tool_laporan_pdf_dengan_grafik(penyimpanan):
    ds_id = _id(_ds_provinsi())
    actions = []
    h = cp._tool_buat_laporan("Lap", _MD, [ds_id], "pdf",
                              [{"dataset_id": ds_id, "jenis": "bar", "kolom_label": "provinsi",
                                "kolom_nilai": ["jumlah"]}], actions=actions)
    assert "error" not in h, h
    assert actions[0]["nama"] == "unduh_laporan"
    assert actions[0]["argumen"]["format"] == "pdf" and actions[0]["argumen"]["grafik"] == 1
    assert chat_dataset.muat_file(h["file_id"])[0].startswith(b"%PDF")


def test_tool_laporan_docx_tetap_bawaan(penyimpanan):
    actions = []
    h = cp._tool_buat_laporan("Lap", "isi", [], actions=actions)
    assert h["format"] == "docx" and chat_dataset.muat_file(h["file_id"])[0][:2] == b"PK"


def test_tool_grafik_salah_berkas_tidak_dibuat(penyimpanan):
    ds_id = _id(_ds_provinsi())
    actions = []
    h = cp._tool_buat_laporan("Lap", "isi", [], "pdf",
                              [{"dataset_id": ds_id, "jenis": "bar", "kolom_label": "provinsi",
                                "kolom_nilai": ["tidak_ada"]}], actions=actions)
    assert "grafik ke-1" in h["error"] and actions == []


def test_tool_gambar_grafik_dan_excel(penyimpanan):
    ds_id = _id(_ds_provinsi())
    actions = []
    h = cp._tool_buat_gambar_grafik(ds_id, "bar", "provinsi", ["jumlah"], "Top", "desc", 3, actions=actions)
    assert h["format"] == "png" and actions[-1]["nama"] == "unduh_berkas"
    h2 = cp._tool_buat_excel("Gab", [{"dataset_id": ds_id, "nama": "A"}, ds_id], actions=actions)
    assert h2["format"] == "xlsx" and h2["lembar"] == 2
    assert "error" in cp._tool_buat_excel("Gab", [], actions=actions)
    assert "error" in cp._tool_buat_excel("Gab", [{"dataset_id": "ffffffffffffffff"}], actions=actions)


def test_periksa_minta_pdf():
    jejak = {"tools": ["jalankan_query_sql"], "hasil": []}
    word = [{"nama": "unduh_laporan", "argumen": {"format": "docx"}}]
    assert "pdf" in cp._periksa_jawaban("buatkan laporan pdf usulan Aceh", "Berikut laporannya.", word, jejak)
    pdf = [{"nama": "unduh_laporan", "argumen": {"format": "pdf"}}]
    assert cp._periksa_jawaban("buatkan laporan pdf usulan Aceh", "Berikut laporannya.", pdf, jejak) is None
    # membaca PDF lampiran bukan permintaan membuat PDF
    assert cp._periksa_jawaban("ringkas isi pdf yang saya lampirkan", "Ringkasannya: ...", [], jejak) is None
    # gambar grafik PNG memenuhi permintaan grafik
    png = [{"nama": "unduh_berkas", "argumen": {"format": "png"}}]
    assert cp._periksa_jawaban("buat grafik usulan per provinsi", "Ini grafiknya.", png, jejak) is None


# ---------- Shapefile ----------

def _baca_zip(isi: bytes, tmp_path):
    import zipfile

    import geopandas as gpd
    d = tmp_path / "unzip"
    zipfile.ZipFile(io.BytesIO(isi)).extractall(d)
    return d, {p.stem: gpd.read_file(p) for p in d.glob("*.shp")}


def test_shp_titik_dari_lat_lon(penyimpanan, tmp_path):
    ds = chat_dataset.muat(_id(chat_dataset.simpan(
        ["nama_pelabuhan_lengkap", "lat", "lon", "kapasitas"],
        [["Belawan", 3.78, 98.69, 1200], ["Kuala Tanjung", 3.36, 99.46, None], ["Tanpa lokasi", None, None, 5]],
        judul="Pelabuhan Sumut", sql="SELECT ... FROM pelabuhan")))
    d, layer = _baca_zip(k.buat_shp_zip("Pelabuhan", [(ds, "pelabuhan sumut")]), tmp_path)
    assert set(layer) == {"pelabuhan_sumut"}
    gdf = layer["pelabuhan_sumut"]
    assert len(gdf) == 2 and gdf.crs.to_epsg() == 4326 and set(gdf.geom_type) == {"Point"}
    assert "NAMA_PELAB" in gdf.columns and list(gdf["KAPASITAS"].fillna(-1)) == [1200, -1]
    for ext in ("shx", "dbf", "prj", "cpg"):
        assert (d / f"pelabuhan_sumut.{ext}").exists()
    kamus = (d / "KAMUS_KOLOM.txt").read_text(encoding="utf-8")
    assert "NAMA_PELAB = nama_pelabuhan_lengkap" in kamus and "1 baris tanpa lokasi" in kamus
    assert "SELECT ... FROM pelabuhan" in kamus and "draf analisis AI" in kamus


def test_shp_geometri_campuran_dipecah(penyimpanan, tmp_path):
    rows = [["A", '{"type":"Point","coordinates":[98.6,3.5]}'],
            ["B", '{"type":"LineString","coordinates":[[98.6,3.5],[98.7,3.6]]}'],
            ["C", '{"type":"Polygon","coordinates":[[[98,3],[99,3],[99,4],[98,3]]]}'],
            ["D", '{"type":"GeometryCollection","geometries":[]}']]
    ds = chat_dataset.muat(_id(chat_dataset.simpan(["nama", "geojson"], rows, judul="Campuran")))
    d, layer = _baca_zip(k.buat_shp_zip("Campur", [(ds, "campur")]), tmp_path)
    assert set(layer) == {"campur_titik", "campur_garis", "campur_poligon"}
    assert all(len(g) == 1 and "GEOJSON" not in g.columns for g in layer.values())
    assert "1 fitur dilewati" in (d / "KAMUS_KOLOM.txt").read_text(encoding="utf-8")


def test_shp_tanpa_lokasi_ditolak(penyimpanan):
    ds = chat_dataset.muat(_id(_ds_provinsi()))
    with pytest.raises(ValueError):
        k.buat_shp_zip("x", [(ds, "x")])
    actions = []
    h = cp._tool_buat_shp("x", [{"dataset_id": ds["id"]}], actions=actions)
    assert "ST_AsGeoJSON" in h["error"] and actions == []


def test_tool_shp_multi_layer(penyimpanan, tmp_path):
    a = _id(chat_dataset.simpan(["n", "lat", "lon"], [["x", 3.5, 98.6]], judul="Layer A"))
    b = _id(chat_dataset.simpan(["n", "lat", "lon"], [["y", 2.5, 99.1]], judul="Layer A"))
    actions = []
    h = cp._tool_buat_shp("Dua layer", [{"dataset_id": a, "nama": "titik"}, {"dataset_id": b, "nama": "titik"}],
                          actions=actions)
    assert h["format"] == "zip" and h["layer"] == 2 and actions[-1]["nama"] == "unduh_berkas"
    konten, nama, mime = chat_dataset.muat_file(h["file_id"])
    assert mime == "application/zip" and nama.endswith(".zip")
    _, layer = _baca_zip(konten, tmp_path)
    assert set(layer) == {"titik", "titik_2"}  # nama layer kembar tidak saling menimpa


def test_periksa_minta_shp():
    jejak = {"tools": ["jalankan_query_sql"], "hasil": []}
    assert "buat_shp" in cp._periksa_jawaban("ekspor pelabuhan sumut ke shp", "Berikut datanya.", [], jejak)
    shp = [{"nama": "unduh_berkas", "argumen": {"format": "zip"}}]
    assert cp._periksa_jawaban("ekspor pelabuhan sumut ke shp", "Berikut datanya.", shp, jejak) is None
    assert cp._periksa_jawaban("analisis shp yang saya lampirkan", "Isinya 12 poligon.", [], jejak) is None
