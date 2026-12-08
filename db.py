"""Koneksi PostgreSQL -- satu-satunya titik akses DB, dipakai app.py dan
semua modul yang diekstrak darinya (lihat docs/ARCHITECTURE.md soal alasan
db_cursor() jadi contextmanager, bukan koneksi global).

Migrasi dari MySQL 24 Jul 2026 (lihat docs/migrasi_mysql_ke_postgresql.md)
-- placeholder %s TIDAK berubah (psycopg pakai gaya sama dgn PyMySQL), jadi
ribuan query parameterized di app.py/scripts/*.py tidak perlu diubah
placeholder-nya, cuma sintaks SQL spesifik-MySQL (ON DUPLICATE KEY UPDATE,
DIV, dst.) yang perlu ditulis ulang satu-satu di titik pemakaiannya."""
import atexit
import os
import threading
import time
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout
from dotenv import load_dotenv

load_dotenv()

PG_HOST = os.getenv("PG_HOST", "127.0.0.1")
PG_PORT = int(os.getenv("PG_PORT", "5432"))
PG_USER = os.getenv("PG_USER", "postgres")
PG_PASS = os.getenv("PG_PASS", "")
PG_DB = os.getenv("PG_DB", "route_gis")

# Pool koneksi per proses (Standar Pengembangan 1.2: satu pool per proses,
# bukan koneksi baru per panggilan). Dulu setiap db_cursor() membuka lalu
# menutup koneksi sendiri -- mahal, terutama lewat tunnel SSH ke staging.
#
# - PG_POOL_MAX: batas koneksi per proses. Staging = 2 worker uvicorn, jadi
#   total ~2 x PG_POOL_MAX (+ koneksi cadangan di bawah) harus jauh di bawah
#   max_connections PostgreSQL.
# - PG_POOL_TIMEOUT: lama menunggu koneksi kosong dari pool. Bila habis
#   (mis. db_cursor() bersarang di banyak thread sekaligus, atau pool penuh
#   oleh warm-up), db_cursor() TIDAK gagal: ia membuka koneksi langsung
#   seperti perilaku lama, supaya tidak ada deadlock / error baru.
# - Pool dibuat malas dan per PID: aman untuk worker uvicorn dan skrip yang
#   memakai ProcessPoolExecutor/fork (koneksi tidak boleh diwariskan).
# - Semua SET di kode memakai SET LOCAL / SET TRANSACTION (berlaku per
#   transaksi), jadi koneksi aman dipakai ulang. Jangan menambah SET sesi
#   biasa tanpa me-reset-nya.
PG_POOL_MIN = int(os.getenv("PG_POOL_MIN", "1"))
PG_POOL_MAX = int(os.getenv("PG_POOL_MAX", "10"))
PG_POOL_TIMEOUT = float(os.getenv("PG_POOL_TIMEOUT", "1"))

_CONN_KWARGS = dict(
    host=PG_HOST, port=PG_PORT, user=PG_USER, password=PG_PASS,
    dbname=PG_DB, row_factory=dict_row, connect_timeout=10,
)

_pool = None
_pool_pid = None
_pool_lock = threading.Lock()


def _get_pool():
    global _pool, _pool_pid
    pid = os.getpid()
    if _pool is not None and _pool_pid == pid:
        return _pool
    with _pool_lock:
        if _pool is None or _pool_pid != pid:
            _pool = ConnectionPool(
                kwargs=_CONN_KWARGS,
                min_size=PG_POOL_MIN, max_size=PG_POOL_MAX,
                # Koneksi putus (tunnel SSH mati, DB restart) dibuang
                # sebelum dipakai, bukan meledak di tengah query.
                check=ConnectionPool.check_connection,
                max_idle=300, max_lifetime=1800,
                name=f"pg-{pid}", open=True,
            )
            _pool_pid = pid
    return _pool


@atexit.register
def _tutup_pool():
    # Tanpa ini skrip CLI mencetak "Exception ignored ... ConnectionPool.__del__"
    # saat interpreter berhenti (thread worker pool tak bisa di-join lagi).
    if _pool is not None and _pool_pid == os.getpid():
        try:
            _pool.close(timeout=2)
        except Exception:
            pass


@contextmanager
def _koneksi_langsung():
    conn = psycopg.connect(**_CONN_KWARGS)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# Pool yg sama sekali tak punya koneksi (DB/tunnel mati) membuat SETIAP db_cursor() menunggu
# PG_POOL_TIMEOUT dulu sebelum mencoba langsung -- endpoint yg bisa jalan tanpa DB jadi lambat.
# Setelah satu timeout seperti itu, pool dilewati sementara (langsung = gagal cepat spt dulu).
_LEWATI_POOL_DETIK = 30
_lewati_pool_sampai = 0.0


@contextmanager
def db_cursor():
    """Cursor dict_row dalam satu transaksi: commit bila blok selesai normal,
    rollback bila exception. Koneksi diambil dari pool proses ini."""
    global _lewati_pool_sampai
    if time.monotonic() < _lewati_pool_sampai:
        ctx = _koneksi_langsung()
        conn = ctx.__enter__()
    else:
        try:
            pool = _get_pool()
            ctx = pool.connection(timeout=PG_POOL_TIMEOUT)
            conn = ctx.__enter__()
        except PoolTimeout:
            if pool.get_stats().get("pool_size", 0) == 0:  # bukan pool penuh: memang tak bisa konek
                _lewati_pool_sampai = time.monotonic() + _LEWATI_POOL_DETIK
            ctx = _koneksi_langsung()
            conn = ctx.__enter__()
    try:
        with conn.cursor() as cur:
            yield cur
    except BaseException as e:
        if not ctx.__exit__(type(e), e, e.__traceback__):
            raise
    else:
        ctx.__exit__(None, None, None)
