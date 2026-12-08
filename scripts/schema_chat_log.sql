-- Log setiap pertanyaan ke asisten chat (/api/chat): siapa bertanya, provider
-- & model yang menjawab, apakah itu model cadangan (provider di depannya
-- gagal) dan kenapa, durasi, token, tool & SQL yang dijalankan. Bahan ukur
-- kualitas/biaya & log audit -- Tahap 1 kajian agentic workflow
-- (docs/kajian_agentic_workflow_fitur_ai.md §7). Dibuat otomatis oleh app.py
-- (_catat_chat_log) saat pertama dipakai; baris > 180 hari dihapus saat
-- server start. TIDAK menyimpan isi jawaban, hanya metadata + pertanyaan.

CREATE TABLE IF NOT EXISTS chat_log (
  id                BIGSERIAL PRIMARY KEY,
  waktu             TIMESTAMPTZ NOT NULL DEFAULT now(),
  pengguna          TEXT,
  peran             TEXT,
  pertanyaan        TEXT,
  provider          TEXT,          -- NULL bila semua provider gagal (lihat galat)
  model             TEXT,
  cadangan          BOOLEAN,       -- true = provider di depannya gagal
  gagal_sebelumnya  JSONB,         -- [{provider, model, alasan}]
  durasi_detik      REAL,
  token_masuk       INTEGER,
  token_keluar      INTEGER,
  tools             TEXT[],        -- nama tool yg dipanggil, berurutan
  sql_dijalankan    TEXT[],
  dataset_ids       TEXT[],
  galat             TEXT
);

CREATE INDEX IF NOT EXISTS idx_chat_log_waktu ON chat_log (waktu);

-- Tahap 4b (loop belajar chat_pengetahuan/): bahan scripts/belajar_catatan_chat.py.
-- Isi jawaban tetap TIDAK disimpan, kecuali yg dinilai 👎 pengguna
-- (jawaban_dinilai, dikirim frontend bersama umpan baliknya).
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS catatan         TEXT[];   -- catatan chat_pengetahuan yg disisipkan/dibaca
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS direvisi        TEXT;     -- instruksi revisi Tahap 3 (NULL = lolos)
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS sql_galat       TEXT[];   -- pesan error query SQL yg gagal
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS nilai           SMALLINT; -- umpan balik pengguna: 1 👍, -1 👎
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS komentar        TEXT;     -- alasan 👎 (opsional)
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS jawaban_dinilai TEXT;     -- jawaban yg dinilai 👎
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS dipelajari_pada TIMESTAMPTZ; -- sudah diolah belajar_catatan_chat.py

-- Routing model & rincian cache (standar pengembangan AI v1.21 §4.2/§4.3, Des 2026):
-- token_masuk tetap total input (termasuk cache); dua kolom ini rinciannya.
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS tingkat_model     TEXT;    -- ringan/sedang/berat (Claude), NULL = tanpa routing
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS token_cache_baca  INTEGER; -- token input dibaca dari cache (~0,1x harga)
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS token_cache_tulis INTEGER; -- token input ditulis ke cache (~1,25x harga)

-- Kuota multi-pengguna (chat_kuota.py, Des 2026): biaya perkiraan per pertanyaan
-- (dasar kuota harian) & jumlah pencarian web. Indeks utk cek kuota per pengguna.
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS biaya_usd     NUMERIC(10, 5); -- perkiraan, bukan tagihan resmi
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS pencarian_web INTEGER;
CREATE INDEX IF NOT EXISTS idx_chat_log_pengguna_waktu ON chat_log (pengguna, waktu);

-- Versi prompt inti + definisi tool (chat_providers.versi_prompt, standar AI A3/A7) utk membandingkan
-- mutu/biaya antar versi prompt.
ALTER TABLE chat_log ADD COLUMN IF NOT EXISTS versi_prompt TEXT;
