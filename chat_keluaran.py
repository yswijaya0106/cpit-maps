"""Keluaran asisten chat selain tabel/grafik interaktif/peta di chat: gambar grafik
(PNG, matplotlib), laporan PDF & Markdown (Word ada di chat_dataset), dan Excel
multi-lembar. Semua dibangun DI SERVER dari dataset hasil query (chat_dataset),
bukan dari angka yang ditulis model -> angka di berkas selalu bisa dilacak ke
SQL-nya (lembar Metode / lampiran Query).

Palet grafik: palet kategori referensi skill dataviz (urutan tetap, lolos uji
buta warna utk pasangan bersebelahan di latar putih). Empat warna kontrasnya
< 3:1 terhadap putih -> nilai ditulis langsung di batang/irisan, dan laporan
selalu melampirkan tabel datanya."""
import io
import math
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape

import chat_dataset

PALET = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
_LAINNYA = "#9c9c9c"  # irisan "Lainnya" = netral, bukan warna seri ke-9
_TEKS, _TEKS_2, _GRID = "#191919", "#666666", "#e6e6e6"
_NAVY_HEX = "#0F2A4A"
JENIS_GRAFIK = ("bar", "line", "pie", "scatter")
_MAKS_KATEGORI = {"bar": 30, "line": 120, "pie": 8, "scatter": 2000}


def _angka(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def fmt_angka(v, ringkas: bool = False) -> str:
    """Format Indonesia: ribuan '.', desimal ','. Tabel (bawaan): s.d. 2 desimal, tidak
    dibulatkan ke bilangan bulat. ringkas=True (label grafik): >= 100 tanpa desimal."""
    f = _angka(v)
    if f is None:
        return "" if v is None else str(v)
    if f == int(f) or (ringkas and abs(f) >= 100):
        teks = f"{f:,.0f}"
    else:
        teks = f"{f:,.2f}".rstrip("0").rstrip(".")
    return teks.replace(",", "_").replace(".", ",").replace("_", ".")


def validasi_grafik(ds: Dict[str, Any], kolom_label, kolom_nilai) -> Optional[str]:
    """Pesan galat utk model, atau None bila spesifikasi grafik bisa digambar."""
    kolom_nilai = [kolom_nilai] if isinstance(kolom_nilai, str) else list(kolom_nilai or [])
    hilang = [k for k in [kolom_label, *kolom_nilai] if k not in ds["columns"]]
    if hilang or not kolom_nilai:
        return f"Kolom tidak ada di dataset: {hilang or 'kolom_nilai kosong'}. Kolom tersedia: {ds['columns']}"
    for k in kolom_nilai:
        i = ds["columns"].index(k)
        if not any(_angka(r[i]) is not None for r in ds["rows"][:50]):
            return f"Kolom '{k}' bukan angka -- cast di SQL (mis. ::numeric) atau pilih kolom lain"
    return None


def peringatan_skala(ds, jenis, kolom_nilai) -> Optional[str]:
    """Beberapa seri dgn skala sangat berbeda di satu sumbu (mis. jumlah vs rupiah) -> seri
    kecil tampak nol. Sumbu ganda dilarang (dataviz) -> sarankan grafik terpisah."""
    kolom_nilai = [kolom_nilai] if isinstance(kolom_nilai, str) else list(kolom_nilai or [])
    if jenis not in ("bar", "line") or len(kolom_nilai) < 2:
        return None
    maks = []
    for k in kolom_nilai:
        i = ds["columns"].index(k)
        maks.append(max((abs(_angka(r[i]) or 0) for r in ds["rows"]), default=0))
    kecil, besar = min(maks), max(maks)
    if kecil > 0 and besar / kecil >= 20:
        return ("Skala kolom_nilai berbeda jauh (" + ", ".join(f"{k} maks {fmt_angka(m)}" for k, m in
                zip(kolom_nilai, maks)) + "): seri kecil hampir tak terlihat. Lebih baik satu grafik per kolom.")
    return None


def siapkan_seri(ds, jenis, kolom_label, kolom_nilai, urutan="asli", maks_kategori=None) -> Dict[str, Any]:
    """Urut & potong spt kartu grafik di chat (chat.js), lalu pie dilipat ke 'Lainnya'."""
    kolom_nilai = [kolom_nilai] if isinstance(kolom_nilai, str) else list(kolom_nilai)
    il = ds["columns"].index(kolom_label)
    iv = [ds["columns"].index(k) for k in kolom_nilai]
    rows = list(ds["rows"])
    if urutan in ("desc", "asc"):
        rows.sort(key=lambda r: _angka(r[iv[0]]) or 0, reverse=urutan == "desc")
    batas = int(maks_kategori) if maks_kategori else _MAKS_KATEGORI.get(jenis, 30)
    terpotong = 0
    if jenis == "pie":
        # tiap irisan butuh warna palet sendiri (urutan tetap, tidak diputar ulang) -> sisanya ke 'Lainnya'
        batas = max(1, min(batas, len(PALET)))
        rows = sorted(rows, key=lambda r: _angka(r[iv[0]]) or 0, reverse=True)
        sisa = rows[batas:]
        rows = rows[:batas]
        terpotong = len(sisa)
        label = [str(r[il]) for r in rows]
        nilai = [[_angka(r[iv[0]]) or 0 for r in rows]]
        if sisa:
            label.append(f"Lainnya ({len(sisa)})")
            nilai[0].append(sum(_angka(r[iv[0]]) or 0 for r in sisa))
        return {"label": label, "seri": kolom_nilai[:1], "nilai": nilai, "terpotong": terpotong, "lainnya": bool(sisa)}
    if len(rows) > batas:
        terpotong = len(rows) - batas
        rows = rows[:batas]
    if jenis == "scatter":
        return {"x": [_angka(r[il]) for r in rows], "nilai": [[_angka(r[iv[0]]) for r in rows]],
                "seri": kolom_nilai[:1], "terpotong": terpotong}
    return {"label": ["" if r[il] is None else str(r[il]) for r in rows], "seri": kolom_nilai,
            "nilai": [[_angka(r[i]) for r in rows] for i in iv], "terpotong": terpotong}


_KUNCI_GAMBAR = threading.Lock()


def gambar_grafik(ds, jenis="bar", kolom_label=None, kolom_nilai=None, judul=None, urutan="asli",
                  maks_kategori=None) -> bytes:
    """PNG 1600x900 (150 dpi) siap tempel ke laporan/slide. pyplot & rcParams bersifat global dan tidak
    aman antar-thread, sedangkan jawaban chat kini berjalan paralel (chat_tugas + threadpool) -> satu
    grafik digambar sekaligus (~0,2 dtk per grafik, tak terasa)."""
    with _KUNCI_GAMBAR:
        return _gambar_grafik(ds, jenis, kolom_label, kolom_nilai, judul, urutan, maks_kategori)


def _gambar_grafik(ds, jenis, kolom_label, kolom_nilai, judul, urutan, maks_kategori) -> bytes:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    jenis = jenis if jenis in JENIS_GRAFIK else "bar"
    d = siapkan_seri(ds, jenis, kolom_label, kolom_nilai, urutan, maks_kategori)
    fmt = FuncFormatter(lambda v, _: fmt_angka(v, ringkas=True))
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9, "text.color": _TEKS,
                         "axes.labelcolor": _TEKS_2, "xtick.color": _TEKS_2, "ytick.color": _TEKS_2})
    fig, ax = plt.subplots(figsize=(10.67, 6), dpi=150)
    try:
        for sisi in ("top", "right"):
            ax.spines[sisi].set_visible(False)
        for sisi in ("left", "bottom"):
            ax.spines[sisi].set_color(_GRID)
        n_seri = len(d["seri"])

        if jenis == "pie":
            warna = PALET[: len(d["label"]) - (1 if d["lainnya"] else 0)] + ([_LAINNYA] if d["lainnya"] else [])
            total = sum(d["nilai"][0]) or 1
            ax.pie(d["nilai"][0], colors=warna, startangle=90, counterclock=False,
                   wedgeprops={"linewidth": 2, "edgecolor": "white"},
                   labels=[f"{lb}\n{fmt_angka(v, ringkas=True)} ({f'{100 * v / total:.1f}'.replace('.', ',')}%)"
                           for lb, v in zip(d["label"], d["nilai"][0])],
                   textprops={"fontsize": 8.5, "color": _TEKS})
            ax.axis("equal")
        elif jenis == "scatter":
            ax.scatter(d["x"], d["nilai"][0], s=36, color=PALET[0], edgecolors="white", linewidths=1, zorder=3)
            ax.set_xlabel(kolom_label)
            ax.set_ylabel(d["seri"][0])
            ax.xaxis.set_major_formatter(fmt)
            ax.yaxis.set_major_formatter(fmt)
            ax.grid(True, color=_GRID, linewidth=0.6, zorder=0)
        elif jenis == "line":
            xs = range(len(d["label"]))
            for j, (nama, ys) in enumerate(zip(d["seri"], d["nilai"])):
                ax.plot(xs, [math.nan if y is None else y for y in ys], color=PALET[j % len(PALET)], linewidth=2,
                        marker="o" if len(xs) <= 30 else None, markersize=5, markeredgecolor="white", label=nama,
                        zorder=3)
            langkah = max(1, len(d["label"]) // 15)
            ax.set_xticks(list(xs)[::langkah])
            ax.set_xticklabels(d["label"][::langkah], rotation=45 if len(d["label"]) > 8 else 0, ha="right")
            ax.yaxis.set_major_formatter(fmt)
            ax.grid(True, axis="y", color=_GRID, linewidth=0.6, zorder=0)
            if n_seri == 1:
                ax.set_ylabel(d["seri"][0])
        else:  # bar: horizontal bila label panjang / kategori banyak (label tetap terbaca)
            n = len(d["label"])
            mendatar = n > 10 or max((len(x) for x in d["label"]), default=0) > 14
            lebar = 0.8 / n_seri
            for j, (nama, ys) in enumerate(zip(d["seri"], d["nilai"])):
                pos = [i - 0.4 + lebar * (j + 0.5) for i in range(n)]
                vals = [y or 0 for y in ys]
                kw = dict(color=PALET[j % len(PALET)], edgecolor="white", linewidth=1, label=nama, zorder=3)
                batang = ax.barh(pos, vals, height=lebar, **kw) if mendatar else ax.bar(pos, vals, width=lebar, **kw)
                if n_seri == 1 and n <= 30:  # label nilai langsung (warna palet kontrasnya rendah)
                    ax.bar_label(batang, labels=[fmt_angka(v, ringkas=True) for v in vals], padding=3, fontsize=7.5, color=_TEKS)
            if mendatar:
                ax.set_yticks(range(n))
                ax.set_yticklabels([lb[:45] for lb in d["label"]])
                ax.invert_yaxis()
                ax.xaxis.set_major_formatter(fmt)
                if n_seri == 1:
                    ax.set_xlabel(d["seri"][0])
                ax.grid(True, axis="x", color=_GRID, linewidth=0.6, zorder=0)
            else:
                ax.set_xticks(range(n))
                ax.set_xticklabels(d["label"], rotation=30 if n > 5 else 0, ha="right" if n > 5 else "center")
                ax.yaxis.set_major_formatter(fmt)
                ax.grid(True, axis="y", color=_GRID, linewidth=0.6, zorder=0)
                if n_seri == 1:
                    ax.set_ylabel(d["seri"][0])
        if n_seri > 1 and jenis in ("bar", "line"):  # >= 2 seri -> legenda wajib
            ax.legend(frameon=False, fontsize=8.5, loc="upper left", bbox_to_anchor=(1.0, 1.0))

        fig.suptitle(judul or ds["judul"], x=0.01, ha="left", fontsize=12, fontweight="bold", color=_TEKS)
        catatan = f"Sumber: database The Next - SiJalan · draf analisis AI · {datetime.now():%d-%m-%Y}"
        if d.get("terpotong"):
            catatan += f" · {d['terpotong']} baris lain tidak ditampilkan" + (" (dilipat ke 'Lainnya')"
                                                                               if d.get("lainnya") else "")
        fig.text(0.01, 0.01, catatan, fontsize=7, color=_TEKS_2)
        fig.tight_layout(rect=(0, 0.03, 1, 0.95))
        out = io.BytesIO()
        fig.savefig(out, format="png", facecolor="white")
        return out.getvalue()
    finally:
        plt.close(fig)


# ---------------------------------------------------------------------------
# Laporan Markdown
# ---------------------------------------------------------------------------

def _sel_md(v) -> str:
    return fmt_angka(v).replace("|", "\\|").replace("\n", " ") if _angka(v) is not None else \
        ("" if v is None else str(v)).replace("|", "\\|").replace("\n", " ")


def buat_laporan_md(judul: str, isi_markdown: str, dataset_ids: List[str], pengguna: Optional[str],
                    grafik_judul: Optional[List[str]] = None) -> bytes:
    sekarang = datetime.now()
    bagian = [f"# {judul or 'Laporan Analisis'}", "",
              f"*THE NEXT - SiJalan · {sekarang:%d-%m-%Y %H:%M}" + (f" · {pengguna}" if pengguna else "") + "*", "",
              "> Draf analisis yang disusun asisten AI dari database aplikasi — verifikasi angka sebelum "
              "dipakai resmi.", "", (isi_markdown or "").strip(), ""]
    if grafik_judul:
        bagian += ["## Grafik", "", "Grafik tidak bisa disematkan di Markdown; unduh versi Word/PDF atau gambar "
                   "PNG dari chat untuk: " + "; ".join(grafik_judul) + ".", ""]
    for n, ds in enumerate((d for d in (chat_dataset.muat(x) for x in dataset_ids or []) if d), start=1):
        keep = chat_dataset._kolom_tampil(ds)[:12]
        maks = 100
        bagian += [f"## Lampiran {n}. {ds['judul']}", "",
                   f"{len(ds['rows']):,} baris".replace(",", ".")
                   + (f" — ditampilkan {maks} pertama; data lengkap di unduhan Excel" if len(ds["rows"]) > maks else ""),
                   "", "| " + " | ".join(_sel_md(ds["columns"][i]) for i in keep) + " |",
                   "|" + "---|" * len(keep)]
        bagian += ["| " + " | ".join(_sel_md(r[i]) for i in keep) + " |" for r in ds["rows"][:maks]]
        if ds.get("sql"):
            bagian += ["", "```sql", ds["sql"].strip(), "```"]
        bagian.append("")
    return ("\n".join(bagian).rstrip() + "\n").encode("utf-8")


# ---------------------------------------------------------------------------
# Laporan PDF (reportlab, A4)
# ---------------------------------------------------------------------------

def _daftarkan_font() -> tuple:
    """Font TTF Unicode yg sama dgn cetak peta (map_print._font_path); cadangan Helvetica."""
    from reportlab.lib.fonts import addMapping
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    from map_print import _font_path

    try:
        pdfmetrics.getFont("LapSans")
        return "LapSans", "LapSans-Bold"
    except KeyError:
        pass
    biasa, tebal = _font_path(False), _font_path(True)
    if not biasa:
        return "Helvetica", "Helvetica-Bold"
    pdfmetrics.registerFont(TTFont("LapSans", biasa))
    pdfmetrics.registerFont(TTFont("LapSans-Bold", tebal or biasa))
    for b, i, nama in ((0, 0, "LapSans"), (1, 0, "LapSans-Bold"), (0, 1, "LapSans"), (1, 1, "LapSans-Bold")):
        addMapping("LapSans", b, i, nama)
    return "LapSans", "LapSans-Bold"


def _inline_pdf(teks: str) -> str:
    """Markdown inline -> markup Paragraph reportlab (teks di-escape dulu)."""
    t = escape(str(teks))
    t = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"`([^`]+)`", r'<font face="Courier">\1</font>', t)
    t = re.sub(r"(?<![*\w])\*([^*\s][^*]*)\*(?!\w)", r"<i>\1</i>", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<link href="\2" color="#257de0">\1</link>', t)
    return t


def buat_laporan_pdf(judul: str, isi_markdown: str, dataset_ids: List[str], pengguna: Optional[str],
                     grafik: Optional[List[tuple]] = None) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    from map_print import _tanggal_id

    f, fb = _daftarkan_font()
    navy = colors.HexColor(_NAVY_HEX)
    abu = colors.HexColor("#646e7d")
    gaya = {
        "p": ParagraphStyle("p", fontName=f, fontSize=9.5, leading=13.5, spaceAfter=4, alignment=TA_LEFT),
        "h1": ParagraphStyle("h1", fontName=fb, fontSize=14, leading=18, textColor=navy, spaceBefore=8, spaceAfter=4),
        "h2": ParagraphStyle("h2", fontName=fb, fontSize=12, leading=16, textColor=navy, spaceBefore=7, spaceAfter=3),
        "h3": ParagraphStyle("h3", fontName=fb, fontSize=10.5, leading=14, textColor=navy, spaceBefore=5, spaceAfter=2),
        "li": ParagraphStyle("li", fontName=f, fontSize=9.5, leading=13.5, leftIndent=12, bulletIndent=3, spaceAfter=2),
        "kutip": ParagraphStyle("kutip", fontName=f, fontSize=9.5, leading=13.5, leftIndent=12, textColor=abu),
        "kecil": ParagraphStyle("kecil", fontName=f, fontSize=8, leading=10.5, textColor=abu),
        "sel": ParagraphStyle("sel", fontName=f, fontSize=7.5, leading=9.5),
        "sel_kepala": ParagraphStyle("selk", fontName=fb, fontSize=7.5, leading=9.5, textColor=colors.white),
        "kode": ParagraphStyle("kode", fontName="Courier", fontSize=6.5, leading=8, textColor=abu),
        "judul": ParagraphStyle("judul", fontName=fb, fontSize=17, leading=21, textColor=colors.white),
        "sub": ParagraphStyle("sub", fontName=fb, fontSize=8.5, leading=11, textColor=colors.HexColor("#22d3a5")),
    }
    lebar_isi = A4[0] - 40 * mm

    def tabel(kepala, baris, ukuran=7.5):
        sk = ParagraphStyle("sk", parent=gaya["sel_kepala"], fontSize=ukuran, leading=ukuran + 2)
        si = ParagraphStyle("si", parent=gaya["sel"], fontSize=ukuran, leading=ukuran + 2)
        data = [[Paragraph(_inline_pdf(k), sk) for k in kepala]]
        data += [[Paragraph(_inline_pdf(fmt_angka(v) if _angka(v) is not None and not isinstance(v, str) else
                                        ("" if v is None else v)), si) for v in r[: len(kepala)]] for r in baris]
        t = Table(data, colWidths=[lebar_isi / max(1, len(kepala))] * len(kepala), repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), navy),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F3F6FB")]),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#c8cfda")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        return t

    isi: list = []
    sekarang = datetime.now()
    pita = Table([[Paragraph(escape(judul or "Laporan Analisis"), gaya["judul"])],
                  [Paragraph(escape(f"THE NEXT - SiJalan  ·  {_tanggal_id(sekarang)}"
                                    + (f"  ·  {pengguna}" if pengguna else "")), gaya["sub"])]],
                 colWidths=[lebar_isi])
    pita.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), navy), ("LEFTPADDING", (0, 0), (-1, -1), 8),
                              ("TOPPADDING", (0, 0), (0, 0), 8), ("BOTTOMPADDING", (0, -1), (-1, -1), 8)]))
    isi += [pita, Spacer(1, 5),
            Paragraph("Draf analisis yang disusun asisten AI dari database aplikasi — verifikasi angka sebelum "
                      "dipakai resmi.", gaya["kecil"]), Spacer(1, 6)]

    baris = (isi_markdown or "").replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(baris):
        s = baris[i].rstrip()
        if not s.strip():
            i += 1
            continue
        if s.lstrip().startswith("|") and i + 1 < len(baris) and re.match(r"^\s*\|?\s*:?-{2,}", baris[i + 1]):
            def sel(t):
                return [x.strip() for x in t.strip().strip("|").split("|")]
            kepala, isi_tb = sel(s), []
            i += 2
            while i < len(baris) and baris[i].lstrip().startswith("|"):
                isi_tb.append(sel(baris[i]))
                i += 1
            isi += [tabel(kepala, isi_tb, 8), Spacer(1, 6)]
            continue
        m = re.match(r"^(#{1,4})\s+(.*)", s)
        if m:
            isi.append(Paragraph(_inline_pdf(m.group(2).replace("**", "")), gaya[f"h{min(len(m.group(1)), 3)}"]))
        elif re.match(r"^\s*[-*]\s+", s):
            isi.append(Paragraph(_inline_pdf(re.sub(r"^\s*[-*]\s+", "", s)), gaya["li"], bulletText="•"))
        elif re.match(r"^\s*\d+[.)]\s+", s):
            nomor = re.match(r"^\s*(\d+)", s).group(1)
            isi.append(Paragraph(_inline_pdf(re.sub(r"^\s*\d+[.)]\s+", "", s)), gaya["li"], bulletText=f"{nomor}."))
        elif s.startswith(">"):
            isi.append(Paragraph(_inline_pdf(s.lstrip("> ")), gaya["kutip"]))
        else:
            isi.append(Paragraph(_inline_pdf(s), gaya["p"]))
        i += 1

    for n, (jg, png) in enumerate(grafik or [], start=1):
        img = Image(io.BytesIO(png))
        skala = lebar_isi / img.imageWidth
        img.drawWidth, img.drawHeight = lebar_isi, img.imageHeight * skala
        isi.append(KeepTogether([Spacer(1, 6), img, Paragraph(escape(f"Gambar {n}. {jg}"), gaya["kecil"])]))

    lampiran = [d for d in (chat_dataset.muat(x) for x in dataset_ids or []) if d]
    for n, ds in enumerate(lampiran, start=1):
        isi.append(PageBreak() if n == 1 else Spacer(1, 10))
        isi.append(Paragraph(escape(f"Lampiran {n}. {ds['judul']}"), gaya["h2"]))
        keep = chat_dataset._kolom_tampil(ds)[:10]
        maks = 300
        ket = (f"{len(ds['rows']):,} baris".replace(",", ".")
               + (f" — ditampilkan {maks} pertama; data lengkap tersedia di unduhan Excel" if len(ds["rows"]) > maks else "")
               + (f"; {len(ds['columns']) - len(keep)} kolom lain tidak ditampilkan"
                  if len(ds["columns"]) > len(keep) else ""))
        isi += [Paragraph(escape(ket), gaya["kecil"]), Spacer(1, 3),
                tabel([ds["columns"][j] for j in keep], [[r[j] for j in keep] for r in ds["rows"][:maks]], 6.5)]
        if ds.get("sql"):
            isi += [Spacer(1, 4), Paragraph(escape("Query: " + ds["sql"]), gaya["kode"])]

    def kaki(canvas, doc):
        canvas.saveState()
        canvas.setFont(f, 7.5)
        canvas.setFillColor(abu)
        canvas.drawString(20 * mm, 10 * mm, f"The Next - SiJalan · {_tanggal_id(sekarang)}    |    Halaman {doc.page}")
        canvas.restoreState()

    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm, topMargin=18 * mm,
                      bottomMargin=18 * mm, title=judul or "Laporan Analisis", author="The Next - SiJalan (draf AI)"
                      ).build(isi, onFirstPage=kaki, onLaterPages=kaki)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Excel multi-lembar
# ---------------------------------------------------------------------------

def _nama_lembar(nama: str, dipakai: set) -> str:
    dasar = re.sub(r"[\[\]:*?/\\]", " ", str(nama or "Data")).strip()[:28] or "Data"
    hasil, n = dasar, 2
    while hasil.lower() in dipakai or hasil.lower() == "metode":
        hasil, n = f"{dasar[:25]} ({n})", n + 1
    dipakai.add(hasil.lower())
    return hasil


def buat_excel(judul: str, lembar: List[tuple], grafik: Optional[List[tuple]] = None,
               catatan: Optional[str] = None) -> bytes:
    """lembar = [(dataset, nama_lembar)]; grafik = [(judul, png)] -> lembar 'Grafik'."""
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XlImage
    from openpyxl.styles import Font

    wb = Workbook()
    wb.remove(wb.active)
    dipakai: set = set()
    nama_dipakai = []
    for ds, nama in lembar:
        nama = _nama_lembar(nama or ds["judul"], dipakai)
        nama_dipakai.append(nama)
        chat_dataset.tulis_lembar_xlsx(wb.create_sheet(nama), ds)
    if grafik:
        wg = wb.create_sheet(_nama_lembar("Grafik", dipakai))
        baris = 1
        for jg, png in grafik:
            wg.cell(row=baris, column=1, value=jg).font = Font(bold=True)
            img = XlImage(io.BytesIO(png))
            img.width, img.height = 960, 540
            wg.add_image(img, f"A{baris + 1}")
            baris += 30
    wm = wb.create_sheet("Metode")
    wm.append(["Judul berkas", judul or "Hasil analisis"])
    if catatan:
        wm.append(["Catatan", catatan])
    wm.append([])
    chat_dataset.tulis_metode_xlsx(wm, [ds for ds, _ in lembar], nama_dipakai)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Shapefile (zip) dari dataset berlokasi
# ---------------------------------------------------------------------------

# SHP hanya boleh SATU jenis geometri per berkas -> dataset campuran dipecah per jenis
# (bukan dibuang), masing-masing jadi .shp sendiri di dalam zip yang sama.
_JENIS_SHP = {"Point": "titik", "MultiPoint": "titik", "LineString": "garis", "MultiLineString": "garis",
              "Polygon": "poligon", "MultiPolygon": "poligon"}


def _nilai_dbf(v):
    if v is None or isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    if isinstance(v, (dict, list)):
        import json
        v = json.dumps(v, ensure_ascii=False)
    return str(v)[:254]  # batas panjang teks DBF


def _nama_aman(teks: str, cadangan: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", str(teks or "")).strip("_")[:50] or cadangan


def buat_shp_zip(judul: str, layer: List[tuple]) -> bytes:
    """layer = [(dataset, nama_layer)] -> zip berisi .shp/.shx/.dbf/.prj/.cpg per layer (dan
    per jenis geometri bila campuran) + KAMUS_KOLOM.txt (nama kolom DBF -> nama asli, SQL).
    ValueError bila tidak ada satu pun fitur berlokasi."""
    import tempfile
    import zipfile
    from pathlib import Path

    import geopandas as gpd
    import shapely
    from shapely.geometry import shape

    from shp_kolom import shp_nama_kolom_aman

    kamus = [f"Berkas: {judul or 'Hasil analisis'}", f"Dibuat: {datetime.now():%d-%m-%Y %H:%M}",
             "Sumber: Asisten The Next - SiJalan — query read-only ke database aplikasi.",
             "Catatan: draf analisis AI — verifikasi sebelum dipakai resmi. Koordinat WGS84 (EPSG:4326).", ""]
    dipakai: set = set()
    total = 0
    with tempfile.TemporaryDirectory() as tmp:
        for ds, nama in layer:
            fc = chat_dataset.ke_geojson(ds)
            dasar = _nama_aman(nama or ds["judul"], "layer")
            while dasar.lower() in dipakai:
                dasar += "_2"
            dipakai.add(dasar.lower())
            kolom = [c for c in ds["columns"] if c != fc["kolom_geometri"]]
            peta = shp_nama_kolom_aman(kolom)
            numerik = {c: all(isinstance(f["properties"].get(c), (int, float)) and not isinstance(
                f["properties"].get(c), bool) for f in fc["features"] if f["properties"].get(c) is not None)
                for c in kolom}
            kelompok: Dict[str, list] = {}
            dilewati = 0
            for f in fc["features"]:
                jenis = _JENIS_SHP.get(f["geometry"].get("type"))
                if not jenis:
                    dilewati += 1  # GeometryCollection dsb. tidak didukung format SHP
                    continue
                rec = {peta[c]: (_nilai_dbf(f["properties"].get(c)) if numerik[c]
                                 else (None if f["properties"].get(c) is None else
                                       str(_nilai_dbf(f["properties"].get(c)))))
                       for c in kolom if c in f["properties"]}
                rec["geometry"] = shapely.force_2d(shape(f["geometry"]))
                kelompok.setdefault(jenis, []).append(rec)
            berkas = []
            for jenis, recs in kelompok.items():
                nama_berkas = dasar if len(kelompok) == 1 else f"{dasar}_{jenis}"
                gdf = gpd.GeoDataFrame(recs, geometry="geometry", crs="EPSG:4326")
                gdf.to_file(Path(tmp) / f"{nama_berkas}.shp", driver="ESRI Shapefile", engine="pyogrio",
                            encoding="utf-8")
                berkas.append(f"{nama_berkas}.shp ({len(recs)} fitur {jenis})")
                total += len(recs)
            kamus += [f"== {ds['judul']} ==", "Berkas: " + (", ".join(berkas) or "(tidak ada fitur berlokasi)")]
            if dilewati:
                kamus.append(f"{dilewati} fitur dilewati (jenis geometri tidak didukung SHP)")
            tanpa_lokasi = len(ds["rows"]) - len(fc["features"])
            if tanpa_lokasi:
                kamus.append(f"{tanpa_lokasi} baris tanpa lokasi tidak ikut")
            kamus += ["Kolom (nama SHP = nama asli):"] + [f"  {peta[c]} = {c}" for c in kolom]
            if ds.get("sql"):
                kamus += ["Query SQL:", ds["sql"].strip()]
            kamus.append("")
        if not total:
            raise ValueError("Tidak ada fitur berlokasi: dataset perlu kolom GeoJSON (ST_AsGeoJSON(geom)) atau lat/lon")
        (Path(tmp) / "KAMUS_KOLOM.txt").write_text("\n".join(kamus), encoding="utf-8")
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(Path(tmp).iterdir()):
                zf.write(f, arcname=f.name)
    return out.getvalue()
